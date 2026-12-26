"""Application bootstrap: the command line, the QApplication, the main window."""

from __future__ import annotations

import argparse
import ctypes
import io
import os
import sys
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QStandardPaths
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QMessageBox

from celpix import APP_NAME, APP_TAGLINE, __version__
from celpix.core.capabilities import ContentKind
from celpix.plugins.discovery import (
    FOLDER_STAGE,
    load_user_plugins,
    project_plugin_dir,
    seed_examples,
)
from celpix.plugins.registry import Registry, default_registry
from celpix.plugins.trust import PendingCodePlugin, TrustStore
from celpix.project.projectfile import PROJECT_EXTENSION
from celpix.ui.batch import BatchWindow, PluginGate, run_batch
from celpix.ui.icon_font import app_pixmap
from celpix.ui.main_window import MainWindow
from celpix.ui.main_window.palette_source import PALETTE_EXTENSIONS
from celpix.ui.settings import load_enum_setting
from celpix.ui.theme import THEME_KEY, Theme, apply_theme

# The application name is the *only* identity set on the QApplication (no
# organization name): QStandardPaths appends both organizationName and
# applicationName, so setting an org equal to the app would nest the data dir as
# celPix/celPix. celPix is a single app with no separate org — which is also why
# the preference store names its organization explicitly rather than relying on
# this (:func:`celpix.ui.widgets.settings`).


def _app_data_dir() -> Path:
    """The platform application-data location (e.g. ``~/.local/share/celPix`` on
    Linux, ``%APPDATA%\\celPix`` on Windows). Choosing paths is a Qt concern and
    lives here; the plugin scan itself is Qt-free (``celpix.plugins.discovery``)."""
    return Path(
        QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppDataLocation)
    )


def _confirm_plugin(pending: PendingCodePlugin, *, from_project: bool = False) -> bool:
    """Ask the user whether to run a not-yet-approved code plugin. Default: No.

    ``from_project`` marks a plugin that came with the opened project rather than
    from the user's own plugin folder - the same gate, but it says so, because a
    project is something you can be *sent* and its author is not necessarily the
    person answering this dialog.
    """
    box = QMessageBox()
    box.setIcon(QMessageBox.Icon.Warning)
    box.setWindowTitle("celPix - load code plugin?")
    box.setText(
        "A code plugin that came with this project wants to load and will run "
        "with celPix's privileges."
        if from_project
        else "A code plugin wants to load and will run with celPix's privileges."
    )
    box.setInformativeText(
        f"{pending.path}\n\nSHA-256: {pending.digest[:16]}…\n\n"
        "Only load plugins you trust. Load it?"
    )
    box.setStandardButtons(
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
    )
    box.setDefaultButton(QMessageBox.StandardButton.No)
    return box.exec() == QMessageBox.StandardButton.Yes


def _is_project(path: Path) -> bool:
    return path.suffix.lower() == PROJECT_EXTENSION


def _build_parser() -> argparse.ArgumentParser:
    """celPix's own command line, in the open gestures' vocabulary.

    Qt's options (``-platform``, ``-style``, …) are not in here and do not need
    to be: the QApplication is constructed first and removes the ones it knows,
    so what :meth:`QApplication.arguments` hands back is ours alone.
    """
    parser = argparse.ArgumentParser(
        prog="celpix",
        description=APP_TAGLINE,
        # No shortened options: --export and --import are looked for before the
        # parser runs (:func:`_is_batch`), and only their full names are.
        allow_abbrev=False,
    )
    parser.add_argument(
        "--version", action="version", version=f"{APP_NAME} {__version__}"
    )
    parser.add_argument(
        "files",
        nargs="*",
        type=Path,
        metavar="FILE",
        help=f"a {PROJECT_EXTENSION} project, or any number of data files "
        "(a ROM, a dump, a palette), opened as File > Open would",
    )
    parser.add_argument(
        "-t",
        "--type",
        dest="content_kind",
        choices=[kind.value for kind in ContentKind],
        help="content of every FILE, instead of detecting it from the file's "
        "signature (a raw ROM region cannot announce itself as a tilemap or "
        "a palette)",
    )
    batch = parser.add_argument_group(
        "without opening the window",
        f"Each takes one {PROJECT_EXTENSION} project, prints what it did, and "
        "exits with 0 only if nothing failed.",
    )
    direction = batch.add_mutually_exclusive_group()
    direction.add_argument(
        "--export",
        dest="export_dir",
        type=Path,
        metavar="DIR",
        help="write every graphic to DIR as a PNG, as File > Export > Export All "
        "as PNGs does; DIR is created if it is missing",
    )
    direction.add_argument(
        "--import",
        dest="import_dir",
        type=Path,
        metavar="DIR",
        help="put every PNG in DIR that differs from what --export would write "
        "back into its graphic and save the files they came from; tilemaps are "
        "skipped",
    )
    batch.add_argument(
        "--trust-plugins",
        action="store_true",
        help="approve any code plugin the project or your plugin folder carries, "
        "and remember it, as clicking Yes in the app does; without this an "
        "unapproved one is declined and named",
    )
    return parser


def _is_batch(argv: list[str]) -> bool:
    """Whether ``argv`` asks for a run without a window.

    Read off the raw arguments because the answer is needed before the
    QApplication exists, and Qt's own options are only taken out by building it.
    """
    ours = argv[: argv.index("--")] if "--" in argv else argv
    return any(arg.split("=", 1)[0] in ("--export", "--import") for arg in ours)


def _parse_args(parser: argparse.ArgumentParser, argv: list[str]) -> argparse.Namespace:
    """``argv`` as validated options — or exit 2, having said why on the terminal.

    Everything refusable is refused here, before a window exists: a launch that
    was never going to work should say so where it was typed, rather than come up
    as an empty editor with a dialog in front of it.
    """
    args = parser.parse_args(argv)
    projects = [p for p in args.files if _is_project(p)]
    if projects and len(projects) != len(args.files):
        # A project is a whole session and opening one *replaces* the workspace,
        # so it claims the command line exactly as it claims a drop: anything
        # named beside it would either be discarded by the replace or land in the
        # new project as an unsaved edit nobody asked for.
        parser.error(f"a {PROJECT_EXTENSION} project opens on its own")
    if len(projects) > 1:
        parser.error(f"only one {PROJECT_EXTENSION} project can be open at a time")
    if args.content_kind and projects:
        # A project states each of its entries' kinds itself.
        parser.error("--type applies to data files, not to a project")
    images = [str(p) for p in args.files if p.suffix.lower() == ".png"]
    if images:
        # A PNG is *imported into* an open graphic rather than read as bytes
        # (there is nothing to interpret it as), and a launch has nothing open
        # yet - so File ▸ Import is the only gesture for it.
        parser.error("a PNG is imported into an open graphic, not opened: " + images[0])
    missing = [str(p) for p in args.files if not p.is_file()]
    if missing:
        parser.error("no such file: " + ", ".join(missing))
    if args.export_dir is not None or args.import_dir is not None:
        if len(projects) != 1:
            parser.error(f"--export and --import take one {PROJECT_EXTENSION} project")
        if args.export_dir is not None and (
            args.export_dir.exists() and not args.export_dir.is_dir()
        ):
            parser.error(f"not a folder: {args.export_dir}")
        if args.import_dir is not None and not args.import_dir.is_dir():
            parser.error(f"no such folder: {args.import_dir}")
    elif args.trust_plugins:
        parser.error("--trust-plugins goes with --export or --import")
    return args


def _open_arguments(window: MainWindow, args: argparse.Namespace) -> None:
    """Open what the command line named, through the gestures the GUI uses.

    Nothing here decides anything a drop does not: the paths go to the same
    funnel, so the container detection, the palette suffixes, the "already open"
    shortcut and the single undo step are the ones the user already has.
    """
    for path in args.files:
        if _is_project(path):
            window.open_project(str(path))
            return
    forced = ContentKind(args.content_kind) if args.content_kind else None

    def kind(path: Path) -> ContentKind | None:
        if forced is not None:
            return forced
        if path.suffix.lower() in PALETTE_EXTENSIONS:
            # A palette suffix is palette data, as it is on a drop - it lands in
            # the Palettes section. --type says otherwise, in either direction.
            return ContentKind.PALETTE
        return None  # the container's own answer

    window.open_paths([(str(path), kind(path)) for path in args.files])


def _prepare_plugin_dir(data_dir: Path) -> Path:
    """The user's plugin folder, made ready to be looked in.

    The typed subfolders are pre-created so opening the folder shows where each
    kind of plugin goes, and the README and the inert ``_``-prefixed reference
    files are seeded — refreshed each launch so they match this build.
    """
    plugin_dir = data_dir / "plugins"
    plugin_dir.mkdir(parents=True, exist_ok=True)
    for sub in FOLDER_STAGE:
        (plugin_dir / sub).mkdir(exist_ok=True)
    seed_examples(str(plugin_dir))
    return plugin_dir


def _plugin_loader(
    plugin_dir: Path,
    trust: TrustStore,
    ask: Callable[..., bool] = _confirm_plugin,
) -> Callable[..., tuple[Registry, list]]:
    """What builds a fresh registry: built-ins plus the plugin folders.

    Reused for the initial load, for opening a project and for the window's
    Refresh action, so all three go through the same trust gate. ``ask`` is that
    gate's question, called as :func:`_confirm_plugin` is.
    """

    def reload_plugins(project_path: str | None = None) -> tuple[Registry, list]:
        """A fresh registry, and what failed to load into it.

        ``project_path`` is the open ``.celpix`` file, whose folder may carry a
        ``plugins/`` root of its own - scanned **after** the user's, so a project
        plugin colliding with one of theirs is reported rather than quietly
        taking its id.
        """
        reg = default_registry()
        dirs = [str(plugin_dir)]
        project_dir = project_plugin_dir(project_path)
        if project_dir is not None:
            dirs.append(project_dir)

        def confirm(pending: PendingCodePlugin) -> bool:
            return ask(
                pending,
                from_project=project_dir is not None
                and Path(pending.path).is_relative_to(project_dir),
            )

        load_issues = load_user_plugins(
            reg, dirs, project_dir=project_dir, trust=trust, confirm=confirm
        )
        return reg, load_issues

    return reload_plugins


def _open_console() -> None:
    """Give a windowed Windows build the terminal it was started from to print to.

    The packaged executable has no console of its own (``packaging/build.py``),
    so Python starts it with no stdout or stderr and every line would be lost.
    A stream that was redirected to a file or a pipe exists already and is left
    alone. Started from no terminal at all there is nothing to attach to, and
    the exit status is the whole answer.
    """
    if sys.platform != "win32" or (sys.stdout and sys.stderr):
        return
    attach_parent_process = -1
    if not ctypes.windll.kernel32.AttachConsole(attach_parent_process):
        return
    if sys.stdout is None:
        sys.stdout = open("CONOUT$", "w", encoding="utf-8", buffering=1)  # noqa: SIM115
    if sys.stderr is None:
        sys.stderr = open("CONOUT$", "w", encoding="utf-8", buffering=1)  # noqa: SIM115


def _run_batch(args: argparse.Namespace) -> int:
    """Do what ``--export`` or ``--import`` asked, and return the exit status.

    The user's plugins and trust store are read as a normal launch reads them;
    their plugin folder is neither created nor refreshed.
    """
    data_dir = _app_data_dir()
    plugin_dir = data_dir / "plugins"
    reload_plugins = _plugin_loader(
        plugin_dir,
        TrustStore(str(data_dir / "trusted-plugins.json")),
        PluginGate(args.trust_plugins),
    )
    registry, issues = reload_plugins()

    def work(window: BatchWindow) -> bool:
        if args.export_dir is not None:
            return window.export_all(args.export_dir)
        return window.import_all(args.import_dir)

    return run_batch(
        args.files[0],
        work,
        registry=registry,
        plugin_dir=str(plugin_dir),
        plugin_issues=issues,
        reload_plugins=reload_plugins,
    )


def main(argv: list[str] | None = None) -> int:
    """Entry point for both ``celpix`` and ``python -m celpix``."""
    raw = list(argv if argv is not None else sys.argv)
    # First of all, and on every launch: --help, --version and a refused command
    # line print too, and each of them exits before anything else could attach.
    _open_console()
    parser = _build_parser()
    # --help and --version are answered before Qt starts, so asking what the
    # options are works on a machine with no display to open a window on.
    # parse_known_args, because a Qt option sitting next to --help is not an
    # error - it is simply not ours to report on.
    if any(arg in ("-h", "--help", "--version") for arg in raw[1:]):
        parser.parse_known_args(raw[1:])
    batch = _is_batch(raw[1:])
    if batch:
        # Before the QApplication, which picks its platform as it is built. Only a
        # default: QT_QPA_PLATFORM stands, and a -platform option outranks both.
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        for stream in (sys.stdout, sys.stderr):
            # An entry's name can hold a character the terminal's encoding has
            # not got, and that must not end the run half way.
            if isinstance(stream, io.TextIOWrapper):
                stream.reconfigure(errors="backslashreplace")
    # One may exist already where this is called from inside a Qt process; it has
    # taken nothing out of these arguments.
    app = QApplication.instance()
    if app is None:
        app = QApplication(raw)
        ours = app.arguments()[1:]
    else:
        ours = raw[1:]
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(__version__)
    # The Linux desktop file's id (packaging/linux/), so a desktop that installed
    # it - an AppImage integrated into the menu - matches the window to its
    # entry and icon. Unrelated to where data is stored, unlike the name above.
    app.setDesktopFileName("io.github.yorikv.celpix")
    # Qt has removed the options it recognized, so what is left over is ours.
    # Parsed here, at the top, so a command line that cannot work costs nothing:
    # no plugin scan, no window, and the reason on the terminal.
    args = _parse_args(parser, ours)
    if batch:
        return _run_batch(args)
    # Style and palette both come from the theme, before the window is built: a
    # widget that bakes a palette color into a pixmap should rasterize it once,
    # in the color it will be shown in (View ▸ Theme switches it live afterwards).
    apply_theme(load_enum_setting(THEME_KEY, Theme.LIGHT))
    # The window/taskbar/dock icon while running. The packaged executables also
    # embed platform icons at build time (see packaging/ and the release
    # workflow); this covers every platform's live window and Linux, which has
    # no build-time icon.
    app.setWindowIcon(QIcon(app_pixmap()))

    # Built-ins first, then whatever the user has dropped into the plugin folder
    # (plus any CELPIX_PLUGIN_PATH dirs). Code plugins are gated by a confirm
    # dialog and remembered in the trust store; load failures are reported, not
    # fatal.
    data_dir = _app_data_dir()
    plugin_dir = _prepare_plugin_dir(data_dir)
    reload_plugins = _plugin_loader(
        plugin_dir, TrustStore(str(data_dir / "trusted-plugins.json"))
    )
    registry, issues = reload_plugins()

    window = MainWindow(
        registry=registry,
        plugin_dir=str(plugin_dir),
        plugin_issues=issues,
        reload_plugins=reload_plugins,
    )
    window.show()
    # After show(), so anything the open asks about - a project's own code
    # plugins, a file that has moved since the project was saved - has a window
    # to sit in front of rather than a bare dialog.
    if args.files:
        _open_arguments(window, args)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
