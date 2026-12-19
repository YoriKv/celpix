"""The palette model: a list of colors the pixel indices resolve through.

A :class:`Palette` is just an ordered list of 32-bit ``0xAARRGGBB`` values — the
color-codec output on the palette pathway, and what the render bridge reads to
turn indices into on-screen color. It is Qt-free; the ``ui`` side converts these
ints to ``QColor``/``QImage`` color tables.

Native palette encodings (BGR555, RGB888, …) live in the color codec; by the
time colors reach this class they are already normalised to ARGB.
"""

from __future__ import annotations

import colorsys
import re
from collections.abc import Sequence

from celpix.core import ceil_div

# Rendered for any index that falls outside the loaded palette, so a short or
# missing palette shows an obvious sentinel instead of crashing the canvas.
MISSING_COLOR = 0xFFFF00FF  # opaque magenta

# A full editable palette: 16 rows of the 16-wide swatch grid. Forking a Custom
# palette off the generated default expands to this, so the user gets every
# palette row to edit rather than only the current format's index space
# (docs/design/palette-editing.md).
FULL_PALETTE_COUNT = 256

# Head of the default palette: hand-picked so every prefix stays maximally
# distinguishable — 1bpp gets black/white, 2bpp adds red/green, and so on.
_DEFAULT_HEAD = (
    0xFF000000,  # black
    0xFFFFFFFF,  # white
    0xFFFF0000,  # red
    0xFF00FF00,  # green
    0xFF0000FF,  # blue
    0xFFFFFF00,  # yellow
    0xFFFF00FF,  # magenta
    0xFF00FFFF,  # cyan
    0xFFFF8000,  # orange
    0xFF8000FF,  # purple
    0xFF00FF80,  # spring green
    0xFF800000,  # maroon
    0xFF008080,  # teal
    0xFF804000,  # brown
    0xFF808080,  # mid gray
    0xFFFF80C0,  # pink
)


def _gray(level: int) -> int:
    return 0xFF000000 | (level << 16) | (level << 8) | level


# Row 1 of the default palette (indices 16..31): a grayscale ramp, so
# single-channel data (height maps, masks, Mode-7 index tables) reads as a ramp
# instead of the golden-ratio confetti the tail generator would give it. Black
# and white lead — the two most useful references — then 14 grays climb
# dark→light (0x11..0xEE, evenly spaced strictly between the two).
_GRAY_RAMP = (
    _gray(0x00),  # black
    _gray(0xFF),  # white
    *(_gray(round((i + 1) * 255 / 15)) for i in range(14)),
)

# Tail generation: neighbouring entries must differ in more than hue, so the
# golden-ratio hue walk cycles through saturation/value tiers as well.
_TAIL_TIERS = ((0.9, 1.0), (0.6, 1.0), (0.9, 0.55), (0.45, 0.8))


def _tail_color(i: int) -> int:
    h = (i * 0.61803398875) % 1.0
    s, v = _TAIL_TIERS[i % len(_TAIL_TIERS)]
    r, g, b = (round(c * 255) for c in colorsys.hsv_to_rgb(h, s, v))
    return 0xFF000000 | (r << 16) | (g << 8) | b


def _default_color(i: int) -> int:
    """The default palette's color at absolute index ``i``.

    The swatch grid is 16 wide, so each 16-entry span is one row: row 0 is the
    hand-picked contrasting head, row 1 the grayscale ramp, and row 2 onward the
    golden-ratio tail generator. Routing both :meth:`Palette.default` and
    :meth:`Palette.resized` through here keeps a grown palette identical to one
    generated at full size up front.
    """
    if i < len(_DEFAULT_HEAD):
        return _DEFAULT_HEAD[i]
    if i < len(_DEFAULT_HEAD) + len(_GRAY_RAMP):
        return _GRAY_RAMP[i - len(_DEFAULT_HEAD)]
    return _tail_color(i)


def palette_row_count(colors: int, index_space: int) -> int:
    """How many palette rows ``colors`` colours hold at ``index_space``.

    One number, asked by everything that counts rows: the Palette Row clamp, the
    highest row a region may pin to, and the modulus a palette row base wraps
    against (:func:`~celpix.pipeline.pipeline.drawn_palette_row`). A trailing
    partial row counts — half a row of colours is still somewhere to point.

    Capped at ``256 / index_space``, which is not the same bound: a row reaches
    the screen as a shift folded into the *indices*, so a row past that could not
    be expressed in an 8-bit index at all however long the palette is.

    No colours at all is not "one row": it is a document whose palette has not
    arrived, which is a state the render still has to place named rows in. The
    index space's own count answers there, so nothing collapses onto row 0 while
    waiting for colours that will make the rows real.
    """
    space = max(1, min(256, index_space))
    limit = 256 // space
    return limit if colors <= 0 else max(1, min(ceil_div(colors, space), limit))


def clear_zeros(table: Sequence[int], stride: int) -> list[int]:
    """``table`` with every palette row's index 0 made fully transparent.

    The console's rule for a tile's blank pixels: index 0 of a BG palette row
    paints nothing. Applied to the **color table** rather than to any grid, so
    the indices stay the numbers the file holds. Only the alpha is cleared: the
    entry keeps its stored RGB, so an exported PNG still names color 0 in its
    palette and marks it transparent. Two kinds of reader share it: the render
    (:mod:`celpix.ui.render_bridge`) and export, where it is what Transparent 0
    draws, and an import's candidate colors, where a transparent entry is one
    an opaque color cannot match (:class:`~celpix.core.quantize.ColorMatcher`
    decides by alpha alone).

    ``stride`` is the width of one palette row in colors (``2**bpp``), because
    which entries mean "index 0" depends on whether the row is folded into the
    indices: in a table that starts at one row's first entry and spans no more
    than it, only entry 0 is one (a ``stride`` of 256 says so), and in a table
    spanning several rows every ``stride``-th entry is.
    """
    out = list(table)
    for at in range(0, len(out), max(1, stride)):
        out[at] &= 0x00FFFFFF
    return out


# A 6- or 8-digit hex run, optionally ``#``-prefixed, not embedded in a longer
# hex string — how colours are recognised in text another program wrote.
_HEX_COLOR = re.compile(
    r"(?<![0-9A-Fa-f])#?([0-9A-Fa-f]{8}|[0-9A-Fa-f]{6})(?![0-9A-Fa-f])"
)


def format_argb(argb: int, *, alpha: bool | None = True) -> str:
    """One colour as ``#AARRGGBB``, or ``#RRGGBB`` with its alpha left out.

    ``alpha`` says when the alpha digits are written: always (True), never
    (False — for a reader that has no alpha to show), or only when the colour is
    not fully opaque (None — the shortest text :func:`parse_argb` reads back as
    the same colour, which is what text meant for other programs wants).
    """
    argb &= 0xFFFFFFFF
    if alpha is None:
        alpha = (argb >> 24) != 0xFF
    return f"#{argb:08X}" if alpha else f"#{argb & 0xFFFFFF:06X}"


def parse_argb(text: str) -> int | None:
    """``#AARRGGBB`` / ``#RRGGBB`` (``#`` optional) to an ARGB int, else None.

    A 6-digit value is taken as opaque — the common case when typing a colour
    copied from anywhere else — so alpha only has to be spelled when it matters.
    The whole of ``text`` (bar surrounding space) must be the colour; to pick
    colours out of a longer text, :func:`find_argb`.
    """
    cleaned = text.strip().lstrip("#")
    if len(cleaned) not in (6, 8):
        return None
    try:
        value = int(cleaned, 16)
    except ValueError:
        return None
    return value | 0xFF000000 if len(cleaned) == 6 else value


def find_argb(text: str) -> list[int]:
    """Every ``#RRGGBB``/``#AARRGGBB`` token in ``text`` as ARGB (6-digit → opaque).

    Tokens are hex runs of exactly 6 or 8 digits, ``#`` optional, standing apart
    from any longer hex run — so a colour list another program wrote, in any
    separator, reads as a run of colours, and a longer hex string reads as none.
    """
    colors = []
    for match in _HEX_COLOR.finditer(text):
        digits = match.group(1)
        value = int(digits, 16)
        if len(digits) == 6:
            value |= 0xFF000000  # no alpha field means fully opaque
        colors.append(value & 0xFFFFFFFF)
    return colors


class Palette:
    """An ordered list of ``0xAARRGGBB`` colors."""

    __slots__ = ("_colors",)

    def __init__(self, colors: list[int] | None = None) -> None:
        self._colors: list[int] = list(colors) if colors is not None else []

    @property
    def colors(self) -> list[int]:
        """The backing color list (mutable — palette editing lands here)."""
        return self._colors

    def __len__(self) -> int:
        return len(self._colors)

    def color(self, index: int) -> int:
        """ARGB for ``index``, or :data:`MISSING_COLOR` if out of range."""
        if 0 <= index < len(self._colors):
            return self._colors[index]
        return MISSING_COLOR

    def copy(self) -> Palette:
        """An independent copy — the basis of every palette edit.

        Undo snapshots hold a :class:`Palette` by reference, so an editing
        command must never mutate the one it captured; it copies, edits the
        copy, and swaps that in.
        """
        return Palette(self._colors)

    def with_color(self, index: int, argb: int) -> Palette:
        """A copy with entry ``index`` set to ``argb``.

        Out-of-range indices are ignored rather than extending the palette:
        the grid only ever offers entries that exist, and silently growing a
        palette would change its byte length under the codec that writes it.
        """
        result = self.copy()
        if 0 <= index < len(result._colors):
            result._colors[index] = argb & 0xFFFFFFFF
        return result

    def resized(self, count: int) -> Palette:
        """A copy padded to ``count`` entries with the generated default tail.

        Growing a palette (Custom-from-default expands to
        :data:`FULL_PALETTE_COUNT`) keeps the existing colors and fills the new
        entries from the same deterministic generator :meth:`default` uses, so
        the added rows are distinguishable rather than a run of black.
        """
        if count <= len(self._colors):
            return Palette(self._colors[:count])
        colors = list(self._colors)
        colors.extend(_default_color(i) for i in range(len(colors), count))
        return Palette(colors)

    @staticmethod
    def default(count: int) -> Palette:
        """The fallback for viewing pixels before a real palette is loaded:
        a contrasting first row, a grayscale ramp second, then generated colors.
        Deterministic in ``count``."""
        return Palette().resized(count)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Palette):
            return NotImplemented
        return self._colors == other._colors

    def __repr__(self) -> str:
        return f"Palette({len(self._colors)} colors)"
