"""Plugin inputs: what an entry binds to the data a stage needs from outside its
own bytes, and how the host resolves those bindings into values.

A stage plugin is handed one byte range plus a context. A scheme whose code
table is shared by forty streams and stored ahead of them, or a sprite mapping
kept as parallel arrays, needs bytes no slice can reach — so the plugin
**declares** what it needs (:class:`~celpix.plugins.base.InputSpec`), the entry
**binds** each one (:attr:`~celpix.project.workspace.Entry.inputs`), and this
module turns the bindings into the ``bytes``, ``int`` and ``str`` values the pipeline
hands over as :data:`~celpix.core.context.KEY_INPUTS`
(``docs/design/plugin-inputs.md``).

Three rules, each stated once here:

- **Where a region's bytes come from.** ``entry`` ``None`` on a binding is *the
  file this entry's bytes come from* — a slice's parent, or a file entry itself
  — read exactly as a raw slice at that offset would read it: the parent's own
  view buffer where it reorders or holds unsaved edits, the file otherwise
  (:func:`~celpix.project.workspace.entry_view_bytes`). A named entry supplies
  its **resolved** bytes, the composite piece's rule.
- **Depth is one hop.** A binding may name an entry that is compressed or
  reshaped, but not one whose own inputs resolve through another entry
  (:func:`can_supply_input`) — a gate read off the bindings before anything is
  loaded, so a cycle is refused rather than recursed into.
- **Every failure is a problem, not an exception.** The caller puts the stage on
  its fallback and the load says why; the file still opens.

Qt-free, like everything under ``project``.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from celpix.core.address import format_hex
from celpix.core.capabilities import ContentKind
from celpix.core.context import KEY_SOURCE_OFFSET
from celpix.core.errors import PipelineError, Stage
from celpix.pipeline import pipeline
from celpix.pipeline.pathway import PathwayConfig
from celpix.plugins.base import (
    DEFAULT_PIXEL_PRESET,
    INPUT_STAGES,
    NO_COMPRESSION,
    FileRef,
    InputKind,
    InputSpec,
)
from celpix.plugins.registry import Registry
from celpix.project.standins import is_stood_in

if TYPE_CHECKING:
    from celpix.project.workspace import Entry, Workspace

__all__ = [
    "INPUT_STAGES",
    "Bindings",
    "InputBinding",
    "InputProblem",
    "IntegerFromBytes",
    "RegionBinding",
    "ResolvedInputs",
    "StageInputs",
    "can_supply_input",
    "declared_inputs",
    "engine_id_of",
    "input_specs",
    "iter_bindings",
    "names_entry",
    "offered_specs",
    "plugin_id_at",
    "prune_bindings",
    "resolve_inputs",
    "with_bindings",
]


@dataclass(frozen=True)
class RegionBinding:
    """Where a plugin's **region** input gets its bytes: a byte range of the
    entry's own file, or of another entry.

    ``entry`` is ``None`` for **the file this entry's bytes come from** — a
    slice's parent, or a file entry itself — and then ``offset`` counts in that
    file's bytes as they stand **before its own decompressor**
    (:func:`_source_bytes`): absolute from byte 0 of the file where those are
    the file's bytes — past nothing, so a container appearing or disappearing
    does not move it, and counted through the join for a region spread over
    several chips — and in the reordered buffer under a reshape (from 0) or a
    permuting container (from the start it recorded), as a child's offset
    counts there (:func:`~celpix.project.configs.entry_view_bytes`). Before the
    decompressor
    because a scheme's table sits beside its stream in the packed bytes, which
    are the only bytes there are until the scheme has run. ``None``
    rather than the parent object so that a binding made on a file for its
    compression preview copies onto a slice of that file unchanged
    (:func:`~celpix.project.workspace.slice_of`) — the one shape means "this
    file" wherever it lands.

    With an ``entry`` it is the composite piece's shape and rules
    (:class:`~celpix.project.workspace.CompositePiece`): the range addresses
    that entry's **resolved** bytes — the decompressed stream where it is
    compressed — which is what lets a table that is itself compressed, or that
    lives in another file, be an input. Held as the object rather than a
    position for :class:`~celpix.project.workspace.TileSource`'s reason, and
    written as a position by :mod:`~celpix.project.projectfile` alone.

    ``length`` is in bytes and must be a whole number of the spec's ``stride``.
    """

    entry: Entry | None = None
    offset: int = 0
    length: int = 0


@dataclass(frozen=True)
class IntegerFromBytes:
    """An **integer** input read out of the file rather than typed.

    The other shape an integer binding takes, beside a bare ``int`` literal. A
    format that keeps a stream's output size in a length table is honestly
    described by *where that number is*, not by a copy of it: reading it from
    there is what keeps the decode right when the table is edited. Same source
    rule as :class:`RegionBinding` — ``entry`` None is the entry's own file —
    and ``width`` bytes at ``offset``, big-endian unless ``little_endian``.
    """

    entry: Entry | None = None
    offset: int = 0
    width: int = 2
    little_endian: bool = False


#: One bound input: a region, an integer read from bytes, a literal integer,
#: a flag's ``bool`` — told from an integer by its type, since ``bool`` is an
#: ``int`` subclass and a flag spec refuses a number — or a choice's option key.
InputBinding = RegionBinding | IntegerFromBytes | int | bool | str
#: One plugin's bindings, by the spec's key.
Bindings = dict[str, InputBinding]

# The widest integer a binding may read from bytes: a 64-bit word.
_MAX_INT_WIDTH = 8


@dataclass(frozen=True)
class StageInputs:
    """What one stage of an entry declares: the plugin, and its specs."""

    stage: Stage
    plugin_id: str
    specs: tuple[InputSpec, ...]


@dataclass(frozen=True)
class InputProblem:
    """Why one input could not be resolved, in the notice's two halves.

    ``summary`` is the single line a list shows; ``detail`` follows the tooltip
    rule — hard-wrapped with explicit newlines, since Qt never wraps one.
    """

    key: str
    label: str
    detail: str

    @property
    def summary(self) -> str:
        return f"Input not resolved: {self.label}"


@dataclass(frozen=True)
class ResolvedInputs:
    """One stage's bindings resolved: the values, and what could not be.

    ``values`` holds every input that resolved — an optional one nobody bound is
    **absent**, not None, unless its spec names a default. Any problem at all
    means the stage cannot honestly run, required or optional: an optional table
    bound to a range off the end of the file is a mistake to report, not a
    binding to quietly drop.
    """

    values: dict[str, bytes | int | str]
    problems: tuple[InputProblem, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.problems


# -- what a plugin declares -----------------------------------------------
def input_specs(
    registry: Registry, stage: Stage, plugin_id: str
) -> tuple[InputSpec, ...]:
    """The inputs ``plugin_id`` declares at ``stage``; empty for one this build
    has not got, which the caller reads as "nothing to bind" — the missing
    plugin is reported by the stage fallback, not here."""
    try:
        plugin = registry.plugin(stage, plugin_id)
    except KeyError:
        return ()
    return tuple(plugin.info.inputs)


def offered_specs(
    specs: tuple[InputSpec, ...], entry: Entry, registry: Registry
) -> tuple[InputSpec, ...]:
    """``specs`` narrowed to what ``entry``'s cell format offers.

    An engine's input naming a ``when_param`` is offered only where the entry's
    tilemap preset states that parameter (:class:`~celpix.plugins.base.InputSpec`),
    so the one question — does this entry have this input at all — is answered
    here for the Inputs window, the resolver and the save alike. A preset this
    build has not got states nothing.
    """
    if not any(spec.when_param for spec in specs):
        return specs
    try:
        params = registry.preset(entry.tilemap_preset_id or "").params
    except KeyError:
        params = {}
    return tuple(
        spec for spec in specs if not spec.when_param or spec.when_param in params
    )


def engine_id_of(registry: Registry, preset_id: str | None) -> str:
    """The code plugin behind an interpret preset, or ``""`` for none.

    An Interpret stage's inputs are declared by the **engine** — a preset is
    data — so a tilemap entry's bindings are keyed by the engine's id and this
    is the hop from the preset the entry names to that key.
    """
    if not preset_id:
        return ""
    try:
        return registry.preset(preset_id).engine_id
    except KeyError:
        return ""


def plugin_id_at(entry: Entry, stage: Stage, registry: Registry) -> str:
    """The plugin ``entry``'s bindings for ``stage`` are keyed by, or ``""``.

    A slice's compression scheme; a tilemap's cell engine; a file's own scheme
    where it decompresses whole. A **file** on the pass-through has no
    compression of its own — its bindings at that stage are the preview's,
    keyed by whatever codec the preview is set to, which the UI asks for
    directly rather than through here.
    """
    from celpix.project.workspace import EntryKind  # noqa: PLC0415 — circular by nature

    if stage is Stage.COMPRESSION:
        if entry.kind is EntryKind.SLICE:
            return entry.compression_id
        if entry.kind is EntryKind.FILE and entry.compression_id != NO_COMPRESSION:
            return entry.compression_id
        return ""
    if stage is Stage.INTERPRET_TILEMAP:
        if entry.content_kind is not ContentKind.TILEMAP:
            return ""
        return engine_id_of(registry, entry.tilemap_preset_id)
    return ""


def declared_inputs(entry: Entry, registry: Registry) -> list[StageInputs]:
    """Every stage of ``entry`` whose current plugin declares inputs, in
    pipeline order — what the Inputs window has sections for, and what decides
    whether the entry has any to show at all."""
    out: list[StageInputs] = []
    for stage in INPUT_STAGES:
        plugin_id = plugin_id_at(entry, stage, registry)
        specs = input_specs(registry, stage, plugin_id) if plugin_id else ()
        specs = offered_specs(specs, entry, registry)
        if specs:
            out.append(StageInputs(stage, plugin_id, specs))
    return out


# -- what an entry binds ----------------------------------------------------
def names_entry(binding: InputBinding) -> bool:
    """Whether ``binding`` reaches into another entry rather than its own file."""
    return (
        isinstance(binding, RegionBinding | IntegerFromBytes)
        and binding.entry is not None
    )


def can_supply_input(entry: Entry, candidate: Entry) -> bool:
    """Whether ``candidate`` may be named as the source of one of ``entry``'s
    region inputs — the one rule behind the picker and the resolver.

    Only **pixels**, for :func:`~celpix.project.workspace.can_compose`'s reason:
    a tilemap's buffer is a borrowed copy of somebody else's art, and a palette
    or bookmark has no bytes to contribute. Not itself. And **one hop**: a
    candidate whose own inputs name an entry is refused, so a chain has one
    link and a cycle has none — decided from the bindings alone, before anything
    is loaded.
    """
    return (
        candidate is not entry
        and candidate.kind.has_document
        and candidate.content_kind is ContentKind.PIXELS
        and not any(
            names_entry(binding)
            for bindings in candidate.inputs.values()
            for binding in bindings.values()
        )
    )


def with_bindings(
    entry: Entry, plugin_id: str, bindings: Bindings | None
) -> dict[str, Bindings]:
    """``entry.inputs`` with ``plugin_id``'s bindings replaced — a new mapping,
    never a mutation, so an undo command can hold the old one by reference.
    ``None`` or an empty mapping removes the plugin's key."""
    out = {key: dict(value) for key, value in entry.inputs.items()}
    if bindings:
        out[plugin_id] = dict(bindings)
    else:
        out.pop(plugin_id, None)
    return out


def prune_bindings(entry: Entry, registry: Registry) -> dict[str, Bindings]:
    """``entry.inputs`` as a save writes it: only what still means something.

    A **slice** or **tilemap** keeps bindings for the plugins it currently reads
    through and drops the rest — the picker has moved on, and what it left
    behind was kept only so that moving it back cost nothing. A **file** — or a
    registered **palette** file — keeps every codec's, since each is the
    preview binding for that codec and the preview may be set to any of them.
    Within a plugin this build has, keys it
    no longer declares go too; a plugin this build lacks keeps every key, because
    nothing here can say which of them it still wants. A tilemap whose cell format
    is stood in for keeps everything for the same reason: the stand-in's engine is
    not the one the bindings were made for, and the format that would name that
    engine is not here to ask.
    """
    # Most entries bind nothing, and neither the stage lookups nor the import
    # below are free (PySide hooks every import, local ones included): over a
    # project of thousands of slices, skipping both is a sixth of a save.
    if not entry.inputs:
        return {}
    from celpix.project.workspace import EntryKind  # noqa: PLC0415 — circular by nature

    if is_stood_in(entry, "tilemap_preset_id"):
        return {plugin_id: dict(b) for plugin_id, b in entry.inputs.items()}
    kept: dict[str, Bindings] = {}
    live = (
        set(entry.inputs)
        if entry.kind in (EntryKind.FILE, EntryKind.PALETTE)
        else {plugin_id_at(entry, stage, registry) for stage in INPUT_STAGES} - {""}
    )
    for plugin_id, bindings in entry.inputs.items():
        if plugin_id not in live:
            continue
        specs = _specs_any_stage(registry, plugin_id)
        if specs is not None:
            # A file keeps every codec's preview bindings, and has no one preset
            # to narrow them by; anything else keeps what its format offers.
            if entry.kind not in (EntryKind.FILE, EntryKind.PALETTE):
                specs = offered_specs(specs, entry, registry)
            keys = {spec.key for spec in specs}
            bindings = {k: v for k, v in bindings.items() if k in keys}
        if bindings:
            kept[plugin_id] = dict(bindings)
    return kept


def _specs_any_stage(
    registry: Registry, plugin_id: str
) -> tuple[InputSpec, ...] | None:
    """The specs of ``plugin_id`` at whichever input stage has it; ``None`` when
    no stage does (a plugin this build lacks)."""
    for stage in INPUT_STAGES:
        try:
            return tuple(registry.plugin(stage, plugin_id).info.inputs)
        except KeyError:
            continue
    return None


# -- resolution --------------------------------------------------------------
def resolve_inputs(
    entry: Entry,
    stage: Stage,
    plugin_id: str,
    registry: Registry,
    workspace: Workspace | None = None,
) -> ResolvedInputs:
    """``entry``'s bindings for ``plugin_id`` at ``stage``, as values.

    Walks the plugin's specs in declaration order, reading each bound source
    once however many inputs share it. A spec nothing binds is a problem when
    required and a default (or an absence) when not; a binding of the wrong
    shape for its spec, a range past its source, a length off the stride, an
    integer outside the spec's range, and a source that is closed, refused by
    the one-hop rule, or unreadable are all problems naming the input.

    Pass ``workspace`` so a parent-file region sees the parent's unsaved edits
    and a named entry is checked for being open; without one the file is the
    source and every named entry is taken on trust.
    """
    specs = offered_specs(input_specs(registry, stage, plugin_id), entry, registry)
    bindings = entry.inputs.get(plugin_id, {})
    values: dict[str, bytes | int | str] = {}
    problems: list[InputProblem] = []
    sources: dict[int, tuple[bytes, int]] = {}

    def source_of(binding: RegionBinding | IntegerFromBytes) -> tuple[bytes, int]:
        key = id(binding.entry)
        if key not in sources:
            sources[key] = _source_bytes(entry, binding.entry, registry, workspace)
        return sources[key]

    for spec in specs:
        binding = bindings.get(spec.key)
        if binding is None:
            if spec.required:
                problems.append(
                    InputProblem(
                        spec.key,
                        spec.label,
                        f"Nothing is bound to {spec.label}, which this format\n"
                        "needs. Bind it from Inputs… and the entry will be\n"
                        "read again.",
                    )
                )
            elif spec.kind is InputKind.INTEGER and spec.default is not None:
                values[spec.key] = spec.default
            elif spec.kind is InputKind.FLAG:
                values[spec.key] = bool(spec.default)
            elif spec.kind is InputKind.CHOICE:
                values[spec.key] = spec.choice_default
            continue
        try:
            values[spec.key] = _resolve_one(spec, binding, source_of)
        except _Unresolved as exc:
            problems.append(InputProblem(spec.key, spec.label, str(exc)))
    return ResolvedInputs(values, tuple(problems))


class _Unresolved(Exception):
    """One binding's failure, carrying the notice detail."""


def _shape(binding: InputBinding) -> str:
    """What a binding is, in the words a wrong-shape notice uses."""
    if isinstance(binding, RegionBinding):
        return "a byte range"
    if isinstance(binding, bool):
        return "yes or no"
    if isinstance(binding, str):
        return "a choice"
    return "a number"


def _resolve_one(
    spec: InputSpec,
    binding: InputBinding,
    source_of,  # noqa: ANN001 — Callable[[RegionBinding | IntegerFromBytes], tuple[bytes, int]]
) -> bytes | int | str:
    if spec.kind is InputKind.REGION:
        if not isinstance(binding, RegionBinding):
            raise _Unresolved(
                f"{spec.label} is bound as {_shape(binding)}, but this\n"
                "format needs a byte range here."
            )
        stride = max(1, spec.stride)
        if binding.length <= 0:
            raise _Unresolved(f"{spec.label} has no length.")
        if binding.length % stride:
            raise _Unresolved(
                f"{spec.label} is {binding.length} bytes, which is not a\n"
                f"whole number of {stride}-byte {spec.unit or 'element'}s\n"
                f"({binding.length % stride} left over)."
            )
        return _cut(spec, binding, binding.length, source_of)
    if spec.kind is InputKind.FLAG:
        if isinstance(binding, bool):
            return binding
        raise _Unresolved(
            f"{spec.label} is bound as {_shape(binding)},\n"
            "but this format wants yes or no here."
        )
    if spec.kind is InputKind.CHOICE:
        if not isinstance(binding, str):
            raise _Unresolved(
                f"{spec.label} is bound as {_shape(binding)},\n"
                "but this format wants one of its choices here."
            )
        if spec.option_label(binding) is None:
            # Refused rather than read as the default: a key this plugin does not
            # list is a typo or a newer plugin's option, and quietly decoding
            # something else is the one failure nobody would notice.
            raise _Unresolved(
                f"{spec.label} is {binding!r}, which is not one of\n"
                f"this format's choices: "
                f"{', '.join(key for key, _label in spec.options)}."
            )
        return binding
    if spec.kind is InputKind.INTEGER:
        if isinstance(binding, IntegerFromBytes):
            if not 1 <= binding.width <= _MAX_INT_WIDTH:
                raise _Unresolved(
                    f"{spec.label} reads a {binding.width}-byte number;\n"
                    f"only 1 to {_MAX_INT_WIDTH} bytes can be read."
                )
            raw = _cut(spec, binding, binding.width, source_of)
            value = int.from_bytes(raw, "little" if binding.little_endian else "big")
        elif isinstance(binding, int) and not isinstance(binding, bool):
            value = binding
        else:
            raise _Unresolved(
                f"{spec.label} is bound as {_shape(binding)}, but this\n"
                "format needs a number here."
            )
        if not spec.minimum <= value <= spec.maximum:
            raise _Unresolved(
                f"{spec.label} is {value}, outside the {spec.minimum}\n"
                f"to {spec.maximum} this format accepts."
            )
        return value
    raise _Unresolved(
        f"{spec.label} is a kind of input ({spec.kind}) this build\n"
        "does not know how to bind."
    )


def _cut(
    spec: InputSpec,
    binding: RegionBinding | IntegerFromBytes,
    length: int,
    source_of,  # noqa: ANN001
) -> bytes:
    """``length`` bytes at the binding's offset in its source, or a problem."""
    try:
        data, base = source_of(binding)
    except _Unresolved:
        raise
    except (KeyError, PipelineError, OSError, ValueError) as exc:
        raise _Unresolved(f"{spec.label} could not be read:\n{exc}") from exc
    # A named entry's offset is into its resolved bytes, 0-based; the file's is
    # absolute, and the buffer may start past a header the container skipped.
    start = binding.offset if binding.entry is not None else binding.offset - base
    if start < 0 or start + length > len(data):
        where = binding.entry.name if binding.entry is not None else "the file"
        raise _Unresolved(
            f"{spec.label} at {format_hex(binding.offset)} for {length} bytes\n"
            f"reaches past the end of {where} ({len(data)} bytes\n"
            f"from {format_hex(base)})."
        )
    return bytes(data[start : start + length])


def _source_bytes(
    entry: Entry,
    source: Entry | None,
    registry: Registry,
    workspace: Workspace | None,
) -> tuple[bytes, int]:
    """The buffer a binding's source supplies and the file offset it starts at.

    ``None`` is the entry's own file — the root file, for a nested slice — read
    as a raw slice of it would be. A
    named entry is read as it reads itself — container, reshape, decompressor —
    and its offsets are into that result, so the base comes back as 0.

    A file that **decompresses whole** is read *before* its decompressor as the
    entry's own file: the table its scheme needs sits beside the stream in the
    packed bytes — the only bytes there are until the scheme has run, and
    reading the decoded buffer for them would need the decode that needs them.
    The same rule a nested slice has (a code table lives in the ROM beside the
    stream, never inside it), and the one the window's *This file* bindings
    keep by refusing to offer view positions under a decompressor.
    """
    from celpix.project import workspace as ws  # noqa: PLC0415 — circular by nature

    if source is not None:
        if not can_supply_input(entry, source):
            raise _Unresolved(
                f"{source.name} cannot supply bytes to an input: only a\n"
                "pixel entry whose own inputs stay inside its file can."
            )
        if workspace is not None and not any(e is source for e in workspace.entries):
            raise _Unresolved(f"{source.name} is not open.")
        return _view_bytes(source, registry, workspace)[0], 0
    owner = entry if entry.kind in (ws.EntryKind.FILE, ws.EntryKind.PALETTE) else None
    if owner is None and workspace is not None:
        # The file the chain ends at, not a nested slice's parent slice: a code
        # table lives in the ROM beside the stream, never inside the stream.
        owner = workspace.root_of(entry)
    if owner is None:
        # No parent in hand — the files as plain bytes, which is what a slice's
        # parent is as far as anything here can know.
        data, ctx = pipeline.read_region(
            PathwayConfig(
                source=FileRef(entry.paths),
                interpret_preset_id=DEFAULT_PIXEL_PRESET,
            ),
            registry,
        )
        return data, ctx.get(KEY_SOURCE_OFFSET, 0)
    if owner.compression_id != NO_COMPRESSION:
        return _packed_region_bytes(owner, registry)
    return _view_bytes(owner, registry, workspace)


def _packed_region_bytes(entry: Entry, registry: Registry) -> tuple[bytes, int]:
    """``entry``'s region as it stands before its own decompressor — through its
    container and reshape only — and the base its offsets count from: what Read
    recorded where the bytes are the file's, 0 under a reshape (the
    :func:`~celpix.project.configs.entry_view_bytes` rule, short of the
    decompressor)."""
    stages = replace(
        entry.file_stages.resolve(registry).stages, compression_id=NO_COMPRESSION
    )
    cfg = stages.config(FileRef(entry.paths), DEFAULT_PIXEL_PRESET)
    data, ctx = pipeline.read_region(cfg, registry)
    return data, ctx.get(KEY_SOURCE_OFFSET, 0) if cfg.reads_raw_bytes else 0


def _view_bytes(
    entry: Entry, registry: Registry, workspace: Workspace | None
) -> tuple[bytes, int]:
    """``entry``'s own bytes and their base, read as its view shows them
    (:func:`~celpix.project.configs.entry_view_bytes` — a tilemap's cells, not
    the art it borrows)."""
    from celpix.project import workspace as ws  # noqa: PLC0415 — circular by nature

    preset = (
        entry.session.pixel_preset_id
        if entry.session is not None
        else DEFAULT_PIXEL_PRESET
    )
    return ws.entry_view_bytes(entry, registry, preset, workspace)


def iter_bindings(entry: Entry) -> Iterator[tuple[str, str, InputBinding]]:
    """Every binding on ``entry`` as ``(plugin id, key, binding)``."""
    for plugin_id, bindings in entry.inputs.items():
        for key, binding in bindings.items():
            yield plugin_id, key, binding
