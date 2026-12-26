"""The import pathway: outside pixels → tiles in a document's own format.

Everything that brings graphics in from *outside* the pipeline enters here — a
paste from an external image editor, an imported PNG. The pipeline proper reads
bytes that are already in a retro format; import instead receives finished
pixels (full 32-bit color, arbitrary size) and has to answer two questions the
pipeline never asks:

1. **Which index is this color?** An indexed target can only reference the
   entries of its active palette row, so every incoming color is fitted to the
   nearest one (:mod:`celpix.core.quantize`). An image that is itself indexed
   keeps each index whose color the row holds at that same slot, so a color the
   row repeats stays on the slot it was drawn with
   (:func:`import_indexed_image`). A direct-color target skips all of this — it
   stores colors, and its codec's masks do the narrowing.
2. **Where do the tiles start and stop?** The image is one rectangle; the model
   is a linear stream of fixed-size tiles. It is cut on the tile grid in screen
   reading order (row-major), because an image is *pixels* — it says what the
   canvas should look like, not which storage slots to fill. The caller places
   each cut tile at its canvas slot and lets the view's arrangement decide
   which stored tile that slot is, exactly as if the user had painted the
   pixels by hand — so a blocked view (a 2×2 tile block, an 8×16 sprite) shows
   the image as pasted.

The result is a list of tiles, a report of how lossy the fit was, and how far
into each edge tile the image reached — the caller merges the uncovered
remainder with what the file already holds (:func:`merge_uncovered`), encodes
through the document's codec and splices the bytes. Qt-free: converting a
``QImage`` into the grid each entry point takes is the ``ui`` side's job, so
the same entry points serve a file importer that never touches Qt.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field

from celpix.core import ceil_div
from celpix.core.argb_grid import ArgbGrid
from celpix.core.arrangement import split_coverage, split_grid
from celpix.core.draw import copy_rect
from celpix.core.index_grid import IndexGrid
from celpix.core.quantize import ColorMatcher, QuantizeReport


@dataclass(frozen=True)
class ImportTarget:
    """The shape incoming pixels must be fitted into: one document's format.

    ``colors`` is the candidate palette **window** — the active palette row, so a
    produced index is exactly what a tile stores. It is empty for a
    ``direct_color`` target, which keeps ARGB pixels and lets its codec's masks
    do the narrowing.
    """

    tile_width: int
    tile_height: int
    colors: tuple[int, ...] = ()
    direct_color: bool = False


@dataclass(frozen=True)
class ImportedTiles:
    """Tiles ready for the document's codec, plus how they were arrived at.

    ``coverage`` is parallel to ``tiles``: the ``(width, height)`` of each tile
    the source image actually reached. An image that doesn't end on a tile
    boundary leaves the rest of its edge tiles uncovered, and a write must fill
    that remainder from the file rather than from the padding
    (:func:`merge_uncovered`). Empty means "every tile fully covered" — what an
    internal clipboard payload, which carries whole tiles, hands over.
    """

    tiles: list = field(default_factory=list)
    columns: int = 0  # the image's width in tiles — its natural row length
    rows: int = 0
    report: QuantizeReport = QuantizeReport()
    coverage: tuple[tuple[int, int], ...] = ()

    def covered(self, index: int) -> tuple[int, int] | None:
        """Slot ``index``'s covered rectangle, or None when it is fully covered."""
        if index >= len(self.coverage):
            return None
        tile = self.tiles[index]
        width, height = self.coverage[index]
        if width >= tile.width and height >= tile.height:
            return None
        return width, height

    @property
    def partial(self) -> bool:
        """Whether any tile is only partly covered — i.e. whether a write has to
        read the file back to fill the rest in."""
        return any(self.covered(i) is not None for i in range(len(self.tiles)))


def import_argb(source: ArgbGrid, target: ImportTarget) -> ImportedTiles:
    """Fit a full-color image into ``target``'s tiles.

    Quantizes the whole image once (so the matcher's per-color cache is shared
    across every tile) and then cuts it on the tile grid in **screen reading
    order** (row-major) — see the module docstring for why an image is always
    a picture, never a storage run. A direct-color target skips quantization
    entirely and carries the ARGB pixels through.
    """
    if target.direct_color:
        return _cut(source, QuantizeReport(), target)
    grid, report = quantize_grid(source, target)
    return _cut(grid, report, target)


def import_indexed_image(
    source: IndexGrid, table: Sequence[int], target: ImportTarget
) -> ImportedTiles:
    """Fit a palette image — its own indices and ARGB color ``table`` — into
    ``target``'s tiles, keeping its indices where they already mean the same.

    A palette row often holds one color in several slots, and a game addresses
    those slots separately. Matching by color alone would move every such pixel
    to the first of them, so an index stays put when the target holds its color
    at the same slot. Any other index goes where :func:`import_argb` would put
    its color. ``target`` must be an indexed one: a direct-color target has no
    slots to keep, so its caller hands the picture to :func:`import_argb`.
    """
    grid, report = _refit_indices(source, table, target)
    return _cut(grid, report, target)


def _refit_indices(
    source: IndexGrid, table: Sequence[int], target: ImportTarget
) -> tuple[IndexGrid, QuantizeReport]:
    """:func:`quantize_grid` for a palette image: decided once per index."""
    counts = Counter(source.data)
    # The same "no alpha anywhere means opaque" reading as quantize_grid, taken
    # from the entries the pixels use: an unused clear entry says nothing.
    ignore_alpha = not any(table[index] >> 24 for index in counts)
    matcher = ColorMatcher(target.colors, ignore_alpha=ignore_alpha)
    remap = bytearray(256)
    exact_pixels = 0
    # Per color rather than per index, since the report counts distinct colors.
    # Exact only if every index holding the color was.
    exact_by_color: dict[int, bool] = {}
    for index, pixels in counts.items():
        argb = table[index]
        if index < len(target.colors) and _same_color(argb, target.colors[index]):
            new_index, exact = index, True
        else:
            new_index, exact = matcher.match(argb)
        remap[index] = new_index
        exact_pixels += pixels if exact else 0
        exact_by_color[argb] = exact_by_color.get(argb, True) and exact
    grid = IndexGrid(source.width, source.height, source.data.translate(remap))
    return grid, QuantizeReport(
        pixels=len(source.data),
        exact_pixels=exact_pixels,
        source_colors=len(exact_by_color),
        exact_colors=sum(exact_by_color.values()),
    )


def _same_color(a: int, b: int) -> bool:
    """Whether two ARGB colors draw the same: equal RGB, and both clear or both
    drawn. Alpha is a category here, as it is in :mod:`celpix.core.quantize`."""
    return a & 0xFFFFFF == b & 0xFFFFFF and (a >> 24 == 0) == (b >> 24 == 0)


def _cut(
    grid: ArgbGrid | IndexGrid, report: QuantizeReport, target: ImportTarget
) -> ImportedTiles:
    """An already fitted image as tiles in screen reading order, with how much
    of each tile it covered."""
    if not grid.width or not grid.height:
        return ImportedTiles()
    tile_size = target.tile_width, target.tile_height
    return ImportedTiles(
        tiles=split_grid(grid, *tile_size),
        columns=ceil_div(grid.width, target.tile_width),
        rows=ceil_div(grid.height, target.tile_height),
        report=report,
        coverage=tuple(split_coverage(grid.width, grid.height, *tile_size)),
    )


def merge_uncovered(tile, base, covered: tuple[int, int] | None):
    """``tile``, with everything outside its ``covered`` rectangle taken from
    ``base`` — the tile already in the file at that position.

    An imported or pasted image rarely ends on a tile boundary, and the pad
    :func:`~celpix.core.arrangement.split_grid` leaves is not data. Writing it
    would erase pixels the source never spoke for, so the destination's own
    pixels fill the remainder instead and only the covered rectangle changes.

    ``covered`` is ``None`` for a fully covered tile (``tile`` unchanged), and
    the whole tile is left alone when nothing at all was covered. A ``base`` of a
    different type or geometry can't be merged with, so ``tile`` wins there —
    the caller decoded it from the same document, so that only happens if the
    view's format moved underneath the paste.
    """
    if covered is None:
        return tile
    width, height = covered
    if (
        base is None
        or type(base) is not type(tile)
        or (base.width, base.height) != (tile.width, tile.height)
    ):
        return tile
    if width <= 0 or height <= 0:
        return base
    merged = type(tile)(tile.width, tile.height, bytes(base.data))
    copy_rect(merged, 0, 0, tile, 0, 0, width, height)
    return merged


def quantize_grid(
    source: ArgbGrid, target: ImportTarget
) -> tuple[IndexGrid, QuantizeReport]:
    """Map every pixel of ``source`` to its nearest entry in ``target.colors``.

    Returns the index grid plus a :class:`QuantizeReport` — pixel and distinct-
    color counts of what matched exactly, which is what tells the user whether a
    paste landed faithfully or was approximated.
    """
    src = source.data
    # If not a single pixel carries alpha, the source editor doesn't write the
    # channel — its zeros mean "opaque", not "transparent". Match by RGB so the
    # whole image doesn't collapse onto the hole. (Alpha byte is index 3 of each
    # little-endian ARGB pixel; the slice is C-level and short-circuits.)
    ignore_alpha = not any(src[3::4])
    matcher = ColorMatcher(target.colors, ignore_alpha=ignore_alpha)
    grid = IndexGrid(source.width, source.height)
    dst = grid.data
    exact_pixels = 0
    # Read whole pixels straight out of the buffer rather than slicing four
    # bytes and unpacking them per pixel — an import is sized by the *image*, so
    # this loop runs millions of times on a large PNG.
    for i, argb in enumerate(memoryview(src).cast("I")):
        index, exact = matcher.match(argb)
        dst[i] = index & 0xFF
        exact_pixels += exact
    return grid, matcher.report(len(dst), exact_pixels)


def import_indexed(
    tiles: list, source_palette: tuple[int, ...], target: ImportTarget
) -> tuple[list, QuantizeReport]:
    """Re-fit already-indexed tiles whose indices don't suit ``target``.

    The internal clipboard carries indices, and indices *are* the data — a
    same-format paste keeps them verbatim. This is the fallback for when it
    can't: the source's own palette turns each index back into a color, and that
    color is matched into the target's window. So copying a 4bpp sprite into a
    2bpp view (or into a document with a different palette) still lands as the
    closest picture rather than as scrambled indices.

    Takes and returns tiles in linear slot order — no layout is involved, since
    an internal copy already carries tiles rather than a composed image.
    """

    def color_of(index: int) -> int:
        return source_palette[index] if index < len(source_palette) else 0

    if target.direct_color:
        out = []
        for tile in tiles:
            mapped = ArgbGrid(tile.width, tile.height)
            buf = mapped.data
            for i, index in enumerate(tile.data):
                buf[i * 4 : i * 4 + 4] = (color_of(index) & 0xFFFFFFFF).to_bytes(
                    4, "little"
                )
            out.append(mapped)
        return out, QuantizeReport()

    matcher = ColorMatcher(target.colors)
    out = []
    exact_pixels = pixels = 0
    for tile in tiles:
        mapped = IndexGrid(tile.width, tile.height)
        buf = mapped.data
        for i, index in enumerate(tile.data):
            new_index, exact = matcher.match(color_of(index))
            buf[i] = new_index & 0xFF
            exact_pixels += exact
        pixels += tile.width * tile.height
        out.append(mapped)
    return out, matcher.report(pixels, exact_pixels)
