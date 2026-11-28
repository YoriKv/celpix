"""The strictly linear pipeline: run both pathways for load and for save.

Load runs each pathway forward — container.read -> reshape -> decompress ->
interpret — and converges the results into a :class:`Document`. Save mirrors
it — interpret.encode -> compress -> unshape -> container.write — per pathway,
with the palette's save optional. Any stage that cannot proceed raises
:class:`PipelineError`, which halts the pipeline and names the stage + direction
+ pathway + reason; nothing partial is written (``docs/design/overview.md`` §2).

Running the stages is all this module does. What is asked *around* a pipeline
run rather than by one lives in its neighbours, re-exported here so that a
caller keeps one import for the whole of it:

- :mod:`celpix.pipeline.render` — decoded data laid out as a picture: tile
  windows, tilemaps, tile source sheets and sprite objects.
- :mod:`celpix.pipeline.inspection` — what one container made of one file, read on
  its own and reported rather than raised.
- :mod:`celpix.pipeline.metrics` — scalar queries put to a resolved codec: entry
  sizes, capacities, bit depth, what a format can store.
- :mod:`celpix.pipeline.newfile` — creating a blank file and resizing an
  existing region, sized in tiles, cells or colors.
- :mod:`celpix.pipeline.scan` — the forward scan for the next compressed
  structure, and the smart scan's test that one holds graphics.

The fold-in of a fontmap's alphabet is :func:`celpix.core.font.font_alphabet`,
kept reachable here as ``load_font_alphabet``.

What they all share — executing one stage, acquiring a source, resolving tile
geometry — is :mod:`celpix.pipeline._stage`.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import NamedTuple

from celpix.core.address import format_hex
from celpix.core.context import (
    KEY_INPUTS,
    KEY_REGION_LENGTH,
    KEY_SOURCE_FILES,
    KEY_SOURCE_OFFSET,
    KEY_SOURCE_PATH,
    KEY_SURROUND,
    KEY_SURROUND_START,
    KEY_TILEMAP_FRAME_SIZES,
    KEY_TILEMAP_PALETTE_ROW_BASE,
    KEY_TILEMAP_SUBSPRITE_TILES,
    KEY_WRITE_PRESET,
    PipelineContext,
)
from celpix.core.document import Document
from celpix.core.errors import Pathway, PipelineError, Stage
from celpix.core.font import font_alphabet
from celpix.core.notices import KEY_NOTICES, notices, warn
from celpix.core.palette import Palette
from celpix.core.sprite import (
    DEFAULT_SUBSPRITE_TILES,
    Frame,
    SubspriteLimits,
    frame_bounds,
)
from celpix.core.tilemap import (
    LAYOUT_SPRITE,
    LAYOUT_TEXT,
    RECORD_KEYS,
    Cell,
    IndexAddressing,
    record_geometry,
)
from celpix.pipeline._stage import (
    acquire_source,
    bitmap_params,
    cell_settler,
    cell_widths,
    pixel_geometry,
    probe,
    run_stage,
    tile_params,
)
from celpix.pipeline.inspection import ContainerReport, inspect_container
from celpix.pipeline.metrics import (
    palette_entries_per_unit,
    palette_entry_capacity,
    palette_entry_size,
    palette_has_alpha,
    palette_read_bytes,
    palette_row_size,
    pixel_bpp,
    pixel_is_direct_color,
    pixel_tile_bytes,
    quantize_color,
    quantize_palette,
    shared_palette_entries,
    tilemap_cell_bytes,
)
from celpix.pipeline.newfile import (
    blank_file_bytes,
    blank_size,
    blank_units,
    create_file,
    frames_new_file,
    region_units,
    resize_file,
    resize_lengths,
    resized_slot_bytes,
)
from celpix.pipeline.pathway import PathwayConfig
from celpix.pipeline.render import (
    SPRITE_SHEET_PIXELS,
    SpriteHit,
    SpriteSheet,
    SubspriteSheet,
    TilemapImage,
    TileRegion,
    TileSheet,
    check_sprite_extent,
    compose_tiles,
    decode_and_compose,
    decode_tiles,
    decode_window,
    drawn_palette_row,
    encode_tiles,
    expand_cells,
    glyph_sheet,
    hidden_rects,
    patch_tile_bank,
    sprite_hit,
    sprite_hits,
    sprite_hoist,
    sprite_image,
    sprite_sheet,
    subsprite_at,
    subsprite_key,
    subsprite_sheet,
    subsprites_at,
    tile_bank,
    tile_region,
    tile_source_ids,
    tile_source_image,
    tile_source_span,
    tilemap_image,
    tilemap_tiles,
    tiles_per_stripe,
)
from celpix.pipeline.scan import (
    ScanResult,
    find_next_structure,
    looks_like_graphics,
    structure_at,
)
from celpix.pipeline.table_layout import publish_table_layout
from celpix.plugins._params import flag, one_of
from celpix.plugins.base import (
    NO_COMPRESSION,
    NO_RESHAPE,
    RAW_CONTAINER,
    ColorCodecPlugin,
    CompressionPlugin,
    ContainerPlugin,
    FileRef,
    ReadSource,
    ReshapePlugin,
    SourceFile,
    TilemapCodecPlugin,
    WriteTarget,
    self_delimiting,
)
from celpix.plugins.registry import Registry

# Mostly re-exports, in one list so the imports above read as deliberate: a
# caller imports this module and reaches the render, inspect and metrics entry
# points through it without having to know which one owns what. Not exhaustive
# — a public name defined in this module is reachable whether or not it is here.
__all__ = [
    "SPRITE_SHEET_PIXELS",
    "ContainerReport",
    "PaletteData",
    "PixelData",
    "SaveRecord",
    "ScanResult",
    "SpriteHit",
    "SpriteSheet",
    "SubspriteSheet",
    "TileRegion",
    "TileSheet",
    "TilemapData",
    "TilemapImage",
    "WrittenBytes",
    "absorb_written",
    "bitmap_params",
    "blank_file_bytes",
    "blank_size",
    "blank_units",
    "compose_tiles",
    "create_file",
    "decode_and_compose",
    "decode_cells",
    "decode_tiles",
    "decode_window",
    "drawn_palette_row",
    "encode_cells",
    "encode_tiles",
    "encoded_pixel_bytes",
    "expand_cells",
    "export_palette",
    "file_anchor",
    "find_next_structure",
    "frames_new_file",
    "glyph_sheet",
    "hidden_rects",
    "inspect_container",
    "load",
    "load_font_alphabet",
    "load_palette",
    "load_pixel_data",
    "load_tilemap_data",
    "looks_like_graphics",
    "palette_entries_per_unit",
    "palette_entry_capacity",
    "palette_entry_size",
    "palette_has_alpha",
    "palette_read_bytes",
    "palette_row_size",
    "patch_tile_bank",
    "pixel_bpp",
    "pixel_is_direct_color",
    "pixel_tile_bytes",
    "quantize_color",
    "shared_palette_entries",
    "quantize_palette",
    "read_region",
    "region_units",
    "replace_file",
    "reinterpret_pixel_data",
    "resize_file",
    "resize_lengths",
    "resized_slot_bytes",
    "save",
    "spliced_palette_bytes",
    "sprite_frames",
    "sprite_frames_of",
    "sprite_hit",
    "sprite_hits",
    "sprite_hoist",
    "sprite_image",
    "sprite_sheet",
    "structure_at",
    "subsprite_at",
    "subsprite_key",
    "subsprite_sheet",
    "subsprites_at",
    "tile_bank",
    "tile_params",
    "tile_region",
    "tile_source_ids",
    "tile_source_image",
    "tile_source_span",
    "tilemap_cell_bytes",
    "tilemap_image",
    "tilemap_tiles",
    "tiles_per_stripe",
]

# A fontmap's alphabet is read off the font entry's own data, not through any
# stage, so it lives in :mod:`celpix.core.font`; this name keeps it reachable
# beside the loads that use it, for the sample projects' verifiers and the
# callers that already reach it through the pipeline.
load_font_alphabet = font_alphabet


def seed_inputs(ctx: PipelineContext, cfg: PathwayConfig, stage: Stage) -> None:
    """Put ``stage``'s resolved inputs on ``ctx`` as :data:`KEY_INPUTS`.

    Called immediately before the stage runs, and from that stage's own dict
    only, so a compression input and an interpret input of the same key never
    meet. A stage the config resolved nothing for gets the key **cleared** rather
    than left holding the previous stage's dict — a plugin reading
    ``ctx.get(KEY_INPUTS) or {}`` then sees nothing, which is the contract.
    """
    ctx.set(KEY_INPUTS, cfg.inputs.get(stage) or {})


@contextmanager
def _seeded_inputs(
    ctx: PipelineContext, cfg: PathwayConfig, stage: Stage
) -> Iterator[None]:
    """:func:`seed_inputs` for the duration of one stage call, then put back.

    The **byte** stages are wrapped rather than seeded, because they run on a
    context that outlives them: a document's ``tilemap_ctx`` is seeded for its
    *interpret* stage and read by every later cell encode, and a save's compress
    running on that same context must not leave the compression dict behind
    where the next encode would read it as its own.
    """
    before = ctx.get(KEY_INPUTS)
    seed_inputs(ctx, cfg, stage)
    try:
        yield
    finally:
        ctx.set(KEY_INPUTS, {} if before is None else before)


@contextmanager
def _stage_surround(
    ctx: PipelineContext, buffer: bytes | None, start: int
) -> Iterator[None]:
    """Publish ``buffer`` as :data:`KEY_SURROUND` for one stage call, then remove it.

    ``None`` publishes nothing, so a caller states the condition once and the
    keys are absent rather than stale where it does not hold. Removed rather than
    restored because nothing legitimately holds these keys across calls: the
    point of the wrapper is that a document's context never keeps its file alive.
    """
    if buffer is None:
        yield
        return
    ctx.set(KEY_SURROUND, buffer)
    ctx.set(KEY_SURROUND_START, start)
    try:
        yield
    finally:
        ctx.discard(KEY_SURROUND)
        ctx.discard(KEY_SURROUND_START)


def _surround_of(
    cfg: PathwayConfig, reg: Registry, acquire: Callable[[], ReadSource | None]
) -> tuple[bytes | None, int]:
    """What :func:`_stage_surround` may publish for ``cfg``'s compression stage.

    A position in the compression stage's data names a position in the source
    buffer only when the container kept positions (``preserves_offsets``) and no
    reshape reordered the bytes between the two; otherwise the buffer is a
    different address space and publishing it would let a scheme resolve a copy
    from the wrong bytes rather than refuse. ``acquire`` is called only once
    those checks pass, since on the save side it is a read of the destination.
    """
    if cfg.reshape_id != NO_RESHAPE:
        return None, 0
    container = reg.plugin(Stage.CONTAINER, cfg.container_id, ContainerPlugin)
    if not container.info.preserves_offsets:
        return None, 0
    source = acquire()
    if source is None:
        return None, 0
    return source.data, source.start


class PixelData(NamedTuple):
    """The pixel pathway loaded up to (but not through) decode.

    The raw decompressed bytes plus the codec geometry needed to decode them a
    window at a time — see :func:`load_pixel_data`.
    """

    data: bytes
    bytes_per_tile: int
    tile_width: int
    tile_height: int
    ctx: PipelineContext


def load_pixel_data(
    cfg: PathwayConfig, reg: Registry, bitmap_width: int = 0
) -> PixelData:
    """Run the pixel pathway forward through Decompress, *without* decoding.

    Returns the raw decompressed bytes plus the codec's atomic geometry, so the view
    can decode only the visible window on demand (:func:`decode_window`) rather than
    the whole file. Data whose length isn't a whole number of tiles is fine — the
    trailing partial tile is zero-padded at decode time (``Document.window_bytes``).

    ``bitmap_width`` is the view's wide-bitmap width, which re-cuts the geometry
    (see :func:`bitmap_params`); 0 leaves the codec's own tiles alone.
    """
    ctx = PipelineContext()
    data = _read_reshape_decompress(cfg, ctx, reg, Pathway.PIXEL)
    return PixelData(data, *pixel_geometry(cfg, reg, bitmap_width), ctx)


def reinterpret_pixel_data(
    data: bytes,
    ctx: PipelineContext,
    cfg: PathwayConfig,
    reg: Registry,
    bitmap_width: int = 0,
) -> PixelData:
    """Already-loaded bytes under ``cfg``'s Interpret preset — nothing re-read.

    Only the codec's geometry depends on the interpret preset; which bytes there
    are comes out of Read + Decompress, which this leaves alone. That is what
    makes switching formats non-destructive: unsaved edits live *in* these bytes,
    and re-running the pathway would pull the file's own bytes back over them.
    Raises the same :class:`PipelineError` a load would for an unusable preset.
    """
    return PixelData(data, *pixel_geometry(cfg, reg, bitmap_width), ctx)


class PaletteData(NamedTuple):
    """A loaded palette plus the bytes it came from.

    ``data`` is kept so a later save can splice edited entries into it instead
    of re-encoding the whole palette, which would not round-trip
    (see :func:`_save_palette`).
    """

    palette: Palette
    ctx: PipelineContext
    data: bytes


def load_palette(cfg: PathwayConfig, reg: Registry) -> PaletteData:
    """Run the palette pathway forward: Read -> Decompress -> decode to a Palette."""
    ctx = PipelineContext()
    data = _read_reshape_decompress(cfg, ctx, reg, Pathway.PALETTE)
    engine, preset = reg.engine_for(cfg.interpret_preset_id, ColorCodecPlugin)
    colors = run_stage(
        Stage.INTERPRET_PALETTE,
        Pathway.PALETTE,
        lambda: engine.decode(data, preset.params, ctx),
        plugin=preset.id,
    )
    return PaletteData(colors, ctx, data)


class TilemapData(NamedTuple):
    """The tilemap pathway loaded up to (but not through) grid layout.

    ``cells`` are in the file's own order; ``data`` is kept for the same reason
    the palette keeps its bytes — an edit is spliced into the buffer that was
    read rather than re-encoded from a partial grid. ``cell_tiles`` is how many
    tiles one cell covers, which only the codec knows.

    ``frames`` is set only by a codec whose cells are **subsprites**, whose
    pixel offsets no grid can express (:mod:`celpix.core.sprite`). None for every
    ordinary tilemap, which is drawn as the grid its cells already are.

    ``size_pair`` is the subsprite size pair those frames were **built at** — the
    caller's choice where it made one, else the format's own answer. One number
    rather than two, so the bar reads back the pair the picture is in and cannot
    show a setting the frames were not built with.

    ``index_mask`` is the ``index`` field's own width, so a multi-tile cell's
    neighbours wrap inside the field rather than running past the end
    (:attr:`~celpix.core.document.Document.index_mask`) — every bit up to the top
    one of the codec's
    :meth:`~celpix.plugins.base.TilemapCodecPlugin.index_limit`, the highest value
    the field holds. 0 for a format that does not say.

    ``palette_row_base`` is the palette row a cell's row 0 means — 8 for a sprite,
    whose 3-bit field counts from the upper half of CGRAM
    (:attr:`~celpix.core.document.Document.palette_row_base`).

    ``palette_rows`` is whether the *format* gives a cell a palette row to name —
    the format's word, not this file's, so a screen whose cells all happen to sit
    on row 0 still reports True. What it gates is whether the view's palette row
    applies at all (``docs/design/tilemap-entry.md`` §8).

    ``column_major`` is set by a format whose cells run **down each column**
    rather than across each row, the way a side-scrolling level is commonly kept
    so the strip the hardware needs next is contiguous. Display-only, like the
    page assembly it is permuted by (:func:`~celpix.core.tilemap.column_order`).

    ``row_granularity`` is how many cells share one *stored* row — ``(1, 1)``
    unless the format keeps its rows in a plane coarser than its cells, which
    an NES nametable does
    (:meth:`~celpix.plugins.base.TilemapCodecPlugin.palette_row_granularity`).

    ``settler`` is the codec's own cell settle bound with its params, or None for
    a format with nothing to derive from another field
    (:func:`~celpix.pipeline._stage.cell_settler`). A callable and not the engine,
    because what reads it is the Qt-free model
    (:attr:`~celpix.core.document.Document.cell_settler`).

    ``widths`` and ``line_bytes`` are the two answers a **mixed-width** format
    gives beside :attr:`cell_bytes` — each cell's byte width, as a callable like
    ``settler`` (:func:`~celpix.pipeline._stage.cell_widths`), and the fixed
    record a name table stores each line in. None and 0 for every format whose
    cells are all ``cell_bytes`` and whose lines are free, which is every format
    but lead-code text (``docs/design/fontmap-entry.md`` §5).

    ``disk`` is the region as the **file** holds it — ``data`` before ``live``
    was spliced over it, and the same bytes when nothing was. It is the
    baseline a reload measures unsaved cell edits against
    (:attr:`~celpix.core.document.Document.tilemap_base_bytes`), and has to come
    out of the read that saw the file, because ``data`` has already stopped
    describing it.

    ``limits`` is the codec's declaration of **editability**
    (:meth:`~celpix.plugins.base.TilemapCodecPlugin.subsprite_limits`): what its
    records can hold, and so whether a canvas gesture may write one at all. None
    for a view-only sprite map — a format that stayed quiet — and for every grid
    map, which has no subsprites to place.

    ``extent`` is how many bytes of ``data`` the decoded cells **cover**: the
    length of their own encoding, exact by the codec's round-trip guarantee, so
    everything past it is the tail a decode did not consume — a trailing partial
    cell, whatever a prefix-decoding codec never reached. The splice a cell edit
    and a save make keeps ``data[extent:]`` and nothing else
    (:attr:`~celpix.core.document.Document.tilemap_extent`). A format whose
    encode cannot take its own cells back falls back to ``len(cells) *
    cell_bytes``, the fixed-width reading; its save fails and says why anyway.
    """

    cells: list[Cell]
    cell_bytes: int
    cell_tiles: tuple[int, int]
    ctx: PipelineContext
    data: bytes
    frames: list[Frame] | None = None
    size_pair: tuple[int, int] = DEFAULT_SUBSPRITE_TILES
    palette_rows: bool = True
    index_mask: int = 0
    palette_row_base: int = 0
    row_granularity: tuple[int, int] = (1, 1)
    column_major: bool = False
    settler: Callable[[list[Cell]], list[Cell]] | None = None
    disk: bytes = b""
    widths: Callable[[list[Cell]], list[int] | None] | None = None
    line_bytes: int = 0
    limits: SubspriteLimits | None = None
    extent: int = 0


def load_tilemap_data(
    cfg: PathwayConfig,
    reg: Registry,
    live: bytes | None = None,
    *,
    size_pair: tuple[int, int] | None = None,
    frame_sizes: tuple[int, ...] | None = None,
) -> TilemapData:
    """Run the tilemap pathway forward: Read -> Decompress -> decode to cells.

    Stops at a flat list rather than a grid. A tilemap file rarely states its own
    width — a screen is four fixed 32x32 pages, a stamp layout's 128 columns had
    to be recovered from the data — so the layout is the view's to choose and
    change without re-reading anything
    (``docs/graphics-formats-reference/scgcad-formats.md`` §4).

    ``live`` decodes an **unsaved** payload in place of the one on disk, for a
    caller re-reading an entry it has edits for: the cells are the document, and
    a read that went to the file would take them back out again. The file is
    still read, because only the container can answer what its header states —
    the width, the cell and stamp sizes, the byte order — and an edit to the
    cells has not moved any of that. ``live`` is the document's **whole** buffer
    and is decoded as it stands, not laid over the file's bytes: it already
    carries its own tail, spliced at its extent by every edit
    (:meth:`~celpix.ui.main_window.tilemap_edit.TilemapEditMixin._reencode_cells`),
    and after an edit that dropped a record the file's bytes past ``len(live)``
    are that record again, not a tail.

    ``frame_sizes`` goes with ``live`` for a format that counts each frame's
    records (:data:`~celpix.core.context.KEY_TILEMAP_FRAME_SIZES`): the
    container re-publishes the counts **the file** holds, and a buffer whose
    records were added to or removed from a frame has to be framed by the counts
    the edit left instead. Set after the container's read and before the decode,
    so the file's answer is the one replaced.

    ``size_pair`` is the **entry's** subsprite size pair, the one thing about a
    sprite object that neither its file nor its format knows
    (``Entry.sprite_size_pair``). It arrives here rather than being applied to the
    document afterwards because it is decoded geometry: a record holds a size
    *bit*, and which two squares that bit picks between is settled while the
    frames are built. ``None`` — no choice made — leaves the format's own answer
    standing, and so does a pair with a non-positive side.
    """
    ctx = PipelineContext()
    data = _read_reshape_decompress(cfg, ctx, reg, Pathway.TILEMAP)
    disk = data
    if live is not None:
        data = live
    if frame_sizes is not None:
        ctx.set(KEY_TILEMAP_FRAME_SIZES, tuple(frame_sizes))
    engine, preset = reg.engine_for(cfg.interpret_preset_id, TilemapCodecPlugin)
    counts_records = probe(
        engine, "counts_records", preset.params, bool, False, ctx=ctx, plugin=preset.id
    )
    run_stage(
        Stage.INTERPRET_TILEMAP,
        Pathway.TILEMAP,
        lambda: _check_declarations(
            preset.params, ctx, counts_records=counts_records, source=preset.id
        ),
        plugin=preset.id,
    )
    # Seeded and **left** on the context, unlike the byte stages: this context
    # becomes the document's ``tilemap_ctx``, and every later cell encode — a
    # stamp, a save — reads its inputs from there (:func:`encode_cells`).
    seed_inputs(ctx, cfg, Stage.INTERPRET_TILEMAP)
    cells = run_stage(
        Stage.INTERPRET_TILEMAP,
        Pathway.TILEMAP,
        lambda: engine.decode(data, preset.params, ctx),
        plugin=preset.id,
    )
    # What the table offers a map drawn through it — its stamp, its records — is
    # the preset's statement, not the engine's, so it is read here for every
    # engine alike, after the decode so a code format's own answer stands. A
    # malformed number in it is a notice rather than a failed load: the table
    # is still a table, and what it cannot offer is only what a map above it
    # would have stamped by.
    run_stage(
        Stage.INTERPRET_TILEMAP,
        Pathway.TILEMAP,
        lambda: publish_table_layout(
            len(cells), preset.params, ctx, preset.id, counts_records=counts_records
        ),
        plugin=preset.id,
    )
    cell_bytes = run_stage(
        Stage.INTERPRET_TILEMAP,
        Pathway.TILEMAP,
        lambda: engine.bytes_per_cell(preset.params),
        plugin=preset.id,
    )
    if cell_bytes <= 0:
        raise PipelineError(
            Stage.INTERPRET_TILEMAP,
            Pathway.TILEMAP,
            f"bytes per cell ({cell_bytes}) is not positive",
        )
    tiles = run_stage(
        Stage.INTERPRET_TILEMAP,
        Pathway.TILEMAP,
        lambda: engine.cell_tiles(preset.params),
        plugin=preset.id,
    )
    widths = cell_widths(engine, preset.params, ctx=ctx, plugin=preset.id)
    extent = _decoded_extent(
        engine,
        preset.params,
        ctx,
        cells,
        cell_bytes,
        read=len(data),
        mixed_width=widths is not None,
    )
    # The optional half of the protocol, and the only one an engine may lack: a
    # format whose cells are subsprites groups them into frames itself, because
    # what they *mean* — which frame, at what offset, how big — is the same
    # knowledge that decoded them (:mod:`celpix.plugins.builtins.object_codec`).
    # It is handed ``ctx`` as well as the cells, because where the frames are cut
    # is not always in the preset: a format that counts each frame keeps those
    # counts between its records, so the container is the only thing that can have
    # read them (:data:`~celpix.core.context.KEY_TILEMAP_FRAME_SIZES`).
    frames = None
    limits = None
    pair = DEFAULT_SUBSPRITE_TILES
    if hasattr(engine, "frames"):
        # Settled **before** the frames are built, because that is what builds
        # them: a record holds a size bit and the codec resolves it into a
        # rectangle while framing, so a pair applied to the document afterwards
        # changes nothing (:data:`~celpix.core.context.KEY_TILEMAP_SUBSPRITE_TILES`).
        #
        # Asking `size_pair` at all is optional even among the sprite formats: it
        # is the setting a size *bit* is resolved against, and a format whose
        # record states its rectangle outright has nothing to resolve. Its
        # subsprites arrive already sized, so there is no pair to publish and the
        # bar hides the spins. A probe rather than part of the `frames` call
        # below, whose answer *is* the picture.
        if hasattr(engine, "size_pair"):
            pair = probe(
                engine,
                "size_pair",
                preset.params,
                lambda answer: (max(1, int(answer[0])), max(1, int(answer[1]))),
                DEFAULT_SUBSPRITE_TILES,
                ctx=ctx,
                plugin=preset.id,
            )
            if size_pair is not None and min(size_pair) >= 1:
                pair = (int(size_pair[0]), int(size_pair[1]))
            ctx.set(KEY_TILEMAP_SUBSPRITE_TILES, pair)
        frames = sprite_frames_of(cells, cfg.interpret_preset_id, reg, ctx)
        # The inverse is asked only of a codec that has one: absence is the
        # documented view-only answer, and a probe that faults reads the same
        # way, with a notice, rather than costing the picture. Asked through a
        # shim because ``probe`` hands over ``params`` alone and this answer is
        # partly the file's — a slot stride the container stated.
        if hasattr(engine, "subsprite_limits"):
            limits = probe(
                _AskedWith(engine, ctx),
                "subsprite_limits",
                preset.params,
                _subsprite_limits,
                None,
                ctx=ctx,
                plugin=preset.id,
            )
    # The optional metadata methods, all asked the same way and for one reason:
    # each has a documented answer for a format that does not implement it, so a
    # format that cannot answer is read as one that stayed quiet rather than
    # costing the entry its load (:func:`~celpix.pipeline._stage.probe`). The
    # fallback is a notice, not a silence.
    #
    # Whether the format has a palette row for a cell to name. **True when the
    # engine does not answer**, which is the safe direction — a format that does
    # carry rows and stayed quiet must not have a view-wide row added on top of
    # the ones its cells already state.
    rows = probe(
        engine, "has_palette_rows", preset.params, bool, True, ctx=ctx, plugin=preset.id
    )
    # The index field's own width, straight off the codec
    # (:meth:`~celpix.plugins.base.TilemapCodecPlugin.index_limit`) rather than a
    # second parameter that could disagree with the field table. The limit is the
    # highest value a cell can *hold*, which is not always all ones: an index that
    # counts in steps of four tops out at 252, and masking with that would clear
    # the very bits a metatile's walk adds to find its other three tiles. The field
    # is as wide as that value's bits, so the mask is every bit up to its top one.
    # A format that cannot say leaves its references unbounded.
    mask = probe(
        engine,
        "index_limit",
        preset.params,
        lambda top: (1 << max(0, int(top or 0)).bit_length()) - 1,
        0,
        ctx=ctx,
        plugin=preset.id,
    )
    # Where the format's rows count from. Usually a plain preset parameter — a
    # sprite's 3-bit field counts from CGRAM row 8 whatever file it came from,
    # which is a fact about the console rather than about this map.
    #
    # But a *file* can say otherwise, and two of this family do: a screen and a
    # panel each carry a colour-half and a colour-cell byte that move the base
    # per file (`scgcad-formats.md` §3.3). The container reads those and publishes
    # the answer, so it wins over the preset where it is present — 94% of panels
    # state base 1, and taking the preset's 0 draws every one of them through the
    # wrong sixteen colours.
    stated = ctx.get(KEY_TILEMAP_PALETTE_ROW_BASE)
    row_base = (
        int(stated)
        if stated is not None
        else int(preset.params.get("palette_row_base", 0) or 0)
    )
    # How many cells one *stored* row covers, and (1, 1) where the codec stays
    # quiet — a format keeping a row per cell is every format but one, and
    # inferring a coarser group for a codec that was never asked would recolour
    # cells nobody selected.
    grain = probe(
        engine,
        "palette_row_granularity",
        preset.params,
        lambda pair: (max(1, int(pair[0])), max(1, int(pair[1]))),
        (1, 1),
        ctx=ctx,
        plugin=preset.id,
    )
    return TilemapData(
        cells,
        cell_bytes,
        tiles,
        ctx,
        data,
        frames,
        pair,
        rows,
        mask,
        row_base,
        grain,
        bool(preset.params.get("column_major", False)),
        # Bound here beside the declarations because it is the same "what does
        # this format say about its cells" question, but it is a transform rather
        # than an answer, so it travels as a callable the model can apply per edit.
        cell_settler(engine, preset.params, ctx=ctx, plugin=preset.id),
        disk,
        widths,
        probe(
            engine,
            "line_bytes",
            preset.params,
            lambda size: max(0, int(size or 0)),
            0,
            ctx=ctx,
            plugin=preset.id,
        ),
        limits,
        extent,
    )


def sprite_frames_of(
    cells: list[Cell], preset_id: str, reg: Registry, ctx: PipelineContext
) -> list[Frame]:
    """``cells`` grouped into frames by their sprite codec, bounded; raises
    :class:`PipelineError` for frames past the sheet limit.

    The one place frames are built, for the load and for every cell edit alike:
    a sprite map's picture is a function of its cells, so an edit that changed
    them has to re-run exactly this, and running the same check is what refuses
    an offset the sheet cannot hold **where it is typed** rather than at the next
    load (``docs/design/sprite-map.md`` §8.2). ``ctx`` is the document's own,
    where the size pair and a counted format's frame sizes are already
    published — this reads them and settles neither.
    """
    engine, preset = reg.engine_for(preset_id, TilemapCodecPlugin)
    frames = run_stage(
        Stage.INTERPRET_TILEMAP,
        Pathway.TILEMAP,
        lambda: engine.frames(cells, preset.params, ctx),
        plugin=preset.id,
    )
    # Bounded here as well as at the allocation itself, because *this* is the
    # call the UI can take back: a read that fails leaves the binding on what
    # it was and says why, and an edit that fails is never pushed, where a render
    # that fails has already replaced the document it was drawing
    # (``docs/design/sprite-map.md`` §2). The box is measured over nominal 8px
    # tiles — the real ones come from whatever entry the map is bound to, and are
    # not known until the document exists — which is close enough for a limit
    # the offsets, not the tiles, blow past.
    box = frame_bounds(frames)
    check_sprite_extent(
        len(frames) * box[2] * box[3],
        f"{len(frames)} frames of subsprites, {box[2]}x{box[3]} pixels each",
    )
    return frames


def sprite_frames(doc: Document, reg: Registry) -> list[Frame]:
    """A sprite document's frames rebuilt from the cells it holds now
    (:func:`sprite_frames_of`); raises :class:`PipelineError`.

    A notice the codec leaves while framing is kept only when it is **new**:
    this runs on every committed edit, undo and redo, and a codec's standing
    observation about the data (md-sprite's mirror check) would otherwise be
    appended to the document's context once per step. A notice the edit has
    made true for the first time still lands.
    """
    assert doc.cells is not None and doc.tilemap_config is not None
    ctx = doc.tilemap_ctx
    said = notices(ctx)
    frames = sprite_frames_of(
        doc.cells, doc.tilemap_config.interpret_preset_id, reg, ctx
    )
    added = notices(ctx)[len(said) :]
    fresh = tuple(notice for notice in added if notice not in said)
    if len(fresh) != len(added):
        ctx.set(KEY_NOTICES, (*said, *fresh))
    return frames


class _AskedWith:
    """An engine's ``subsprite_limits`` with the context bound, for :func:`probe`.

    ``probe`` asks every optional method with ``params`` alone, which is the
    whole surface of every other one; this one is also answered from the file.
    """

    def __init__(self, engine: TilemapCodecPlugin, ctx: PipelineContext) -> None:
        self._engine, self._ctx = engine, ctx

    def subsprite_limits(self, params: dict) -> object:
        return self._engine.subsprite_limits(params, self._ctx)


def _subsprite_limits(answer: object) -> SubspriteLimits:
    """The answer itself, refused unless it is a :class:`SubspriteLimits` — a
    codec that returned anything else has declared nothing the host can read,
    and the record ops would fault on it at the first gesture instead."""
    if not isinstance(answer, SubspriteLimits):
        raise TypeError(f"expected SubspriteLimits, got {type(answer).__name__}")
    return answer


def _decoded_extent(
    engine: TilemapCodecPlugin,
    params: dict,
    ctx: PipelineContext,
    cells: list[Cell],
    cell_bytes: int,
    *,
    read: int,
    mixed_width: bool,
) -> int:
    """How many bytes ``cells`` were decoded from (:attr:`TilemapData.extent`).

    Counted as ``len(cells) * cell_bytes`` where that count is **the whole
    buffer** the decode was handed (``read`` bytes) and the format's widths
    cannot differ, which is the ordinary grid map over its own slice; the
    encode would be a whole second pass over the map on every load for a
    number the multiplication already gives.

    **Measured by encoding** everywhere else. An engine with ``frames`` (a
    sprite codec, whose encoding may carry a frame header or a count byte the
    cells hold beside their records) and a ``mixed_width`` one (an engine that
    answers ``cell_widths`` with a list — mixed-width text, whose letters
    ``cell_bytes`` does not size) always are. So is a grid whose count falls
    short of the buffer: either a tail the decode left unread, which the
    encode does not reach, or bytes the format stores outside its cells' stride
    — an NES nametable's attribute plane, 64 bytes after 960 one-byte cells —
    which a count would leave out of the extent, so a save would splice the
    page in over too short a span and grow the file by them.

    The encode runs over a copy of the context, so the measure publishes
    nothing the document then carries — a count format's encode states its
    sizes, a codec may leave a notice. A codec that cannot encode its own cells
    is read the fixed-width way instead; its save asks again and reports.
    """
    counted = len(cells) * cell_bytes
    if counted == read and not (mixed_width or hasattr(engine, "frames")):
        return counted
    try:
        return len(engine.encode(cells, params, ctx.copy()))
    except Exception:  # noqa: BLE001 — a measure must not fail the load
        return counted


def _check_declarations(
    params: dict, ctx: PipelineContext, *, counts_records: bool, source: str = ""
) -> None:
    """Refuse a closed-set declaration the host would otherwise misread, and
    say so of record keys it does not read.

    The host reads these off the preset by comparing against the one value it
    acts on, so a typo is not an error but the *other* reading: ``layout =
    "sprit"`` opens a sprite list as a plain grid, and ``stamp_dense = "false"``
    (a string, so truthy) is dense. Checked with the load, where the engine's own
    parameters are, so the preset is named in the report
    (:mod:`celpix.plugins._params`).

    The record keys are parameters of an engine whose index counts records
    (``counts_records``, the engine's answer), and over any other the host
    does not read them (``project/documents.py``, ``reads_record_keys``). They
    are not misread there but unread, so the entry opens as its format reads
    it and a warning naming the keys, attributed to ``source``, goes on
    ``ctx`` — the rule a layout number the host cannot take keeps
    (:mod:`celpix.pipeline.table_layout`). A refusal would close the entry over
    keys that change nothing in it.
    """
    if "layout" in params:
        one_of(params, "layout", (LAYOUT_TEXT, LAYOUT_SPRITE), None)
    if "subsprite_size" in params:
        one_of(params, "subsprite_size", ("stated",), None)
    if "index_addressing" in params:
        one_of(
            params,
            "index_addressing",
            tuple(word.value for word in IndexAddressing),
            None,
        )
    stated = [key for key in RECORD_KEYS if key in params]
    if counts_records:
        if stated:
            # Read by the host where it resolves an index, which has no preset
            # to name in a report — so a shape no table has is refused here.
            record_geometry(params)
        unread = []
    else:
        # Over any other engine `record_header` is still read — as the header
        # of the records this table offers a map above (`table_layout`).
        unread = [key for key in stated if key != "record_header"]
    if unread:
        if len(unread) == 1:
            named = f"{unread[0]} is"
        else:
            named = f"{', '.join(unread[:-1])} and {unread[-1]} are"
        warn(
            ctx,
            f"{named} not read by this format",
            "The record keys are read only for a format whose index\n"
            "is always a record number, and this one's is not,\n"
            "so its indices are read without them.\n"
            'To count records, state index_addressing = "ordinal":\n'
            "the table or bank it is bound to then gives their layout.",
            source,
        )
    for key in ("column_major", "indirect", "stamp_dense"):
        flag(params, key)


def encode_cells(
    cells: list[Cell],
    preset_id: str,
    reg: Registry,
    ctx: PipelineContext | None = None,
) -> bytes:
    """``cells`` back to bytes under ``preset_id`` — the save-side half.

    Separate from a whole-document save because a tilemap edit is local: the
    caller encodes the cells that changed and splices them into the buffer
    :func:`load_tilemap_data` returned, rather than re-encoding a grid whose
    trailing partial row was never part of the file.

    ``ctx`` should be the **document's own**, as :func:`_save_tilemap` passes it:
    a container may have stated something about this file that the preset cannot
    know, and the live case is byte order — 26 corpus sprite objects come from a
    build that stores the attribute word the other way round and say so in their
    header (:data:`~celpix.core.context.KEY_TILEMAP_ENDIAN`). Encoding those
    against a fresh context would write every word back swapped. A default one is
    kept for callers with no document behind them, where the preset is the whole
    of the answer.
    """
    engine, preset = reg.engine_for(preset_id, TilemapCodecPlugin)
    context = PipelineContext() if ctx is None else ctx
    return run_stage(
        Stage.INTERPRET_TILEMAP,
        Pathway.TILEMAP,
        lambda: engine.encode(cells, preset.params, context),
        "encode",
        plugin=preset.id,
    )


def decode_cells(
    data: bytes,
    preset_id: str,
    reg: Registry,
    ctx: PipelineContext,
) -> list[Cell]:
    """``data`` as cells under ``preset_id`` — :func:`encode_cells`' inverse.

    For a caller that has changed a map's **bytes** rather than its cells and
    has to bring the cells after them, since a save encodes the cells and not
    the buffer (:func:`_save_tilemap`): an Offset palette whose colours sit in
    the map's own buffer is the one. The round trip is exact, so what comes back
    encodes to ``data`` again. ``ctx`` is the document's own, for the reason
    :func:`encode_cells` takes it. The cells alone: a format whose cells are
    subsprites builds its frames from them at load, which this does not redo.
    """
    engine, preset = reg.engine_for(preset_id, TilemapCodecPlugin)
    return run_stage(
        Stage.INTERPRET_TILEMAP,
        Pathway.TILEMAP,
        lambda: engine.decode(data, preset.params, ctx),
        plugin=preset.id,
    )


def read_region(cfg: PathwayConfig, reg: Registry) -> tuple[bytes, PipelineContext]:
    """A pathway's Read alone: container -> reshape -> decompress, no decoding.

    The front half of a load without a codec, for a caller that needs an
    entry's **view buffer** rather than its picture and has no live document to
    borrow it from: a slice reading the parent it is carved out of, a composite
    reading its pieces, an input reading the array it is bound to, the size
    dialogs measuring what a region holds, and an Offset palette resolving its
    coordinates against the file entry that owns them
    (``docs/design/palette-editing.md`` §2). The context comes back because the
    buffer alone doesn't say where it starts: only the container knows that, and
    it reports it as ``KEY_SOURCE_OFFSET``.
    """
    ctx = PipelineContext()
    return _read_reshape_decompress(cfg, ctx, reg, Pathway.PIXEL), ctx


def load(pixel: PathwayConfig, palette: PathwayConfig, reg: Registry) -> Document:
    """Read + decompress both pathways into a Document (pixels decode on demand)."""
    px = load_pixel_data(pixel, reg)
    pal = load_palette(palette, reg)
    return Document(
        pixel_data=px.data,
        bytes_per_tile=px.bytes_per_tile,
        tile_width=px.tile_width,
        tile_height=px.tile_height,
        palette=pal.palette,
        pixel_config=pixel,
        palette_config=palette,
        pixel_ctx=px.ctx,
        palette_ctx=pal.ctx,
        palette_base_bytes=pal.data,
        pixel_base_bytes=px.data,
    )


class WrittenBytes(NamedTuple):
    """Bytes a save laid down at a plain position in ``paths`` — the joined
    files' coordinates, as :class:`~celpix.plugins.base.FileRef` counts them."""

    paths: tuple[str, ...]
    offset: int
    data: bytes


class SaveRecord(NamedTuple):
    """What :func:`save` actually put on disk, pathway by pathway.

    The caller's answer to "what is saved now", which it cannot work out from
    the request: a view-only pathway is skipped, and a palette with no edited
    entry writes nothing (:func:`_save_palette`). Marking an entry clean, or
    reporting a write, from anything but this claims bytes that never landed.

    ``palette_window`` is the palette's window as the file now holds it, when
    the palette was written at a plain file position — what a pixel buffer over
    the same bytes takes on (:func:`absorb_written`).
    """

    pixel: bool = False
    palette: bool = False
    palette_window: WrittenBytes | None = None


def save(
    doc: Document, reg: Registry, *, pixel: bool = True, palette: bool = True
) -> SaveRecord:
    """Encode + compress + write the requested pathways; say which were written.

    ``write_enabled=False`` on the pixel pathway marks a view-only document — e.g.
    a decompressed slice whose scheme has no compressor — and skips its write.
    The returned :class:`SaveRecord` says so, so a caller marks saved only what
    reached the disk.

    ``pixel``/``palette`` let a caller write one pathway alone. The two go to
    different files, so a palette-only edit has no business rewriting the graphic
    (which for a compressed slice could even re-encode to equivalent-but-different
    bytes — see :func:`_save_pixel`).

    A pathway marked ``writes_through_parent`` is refused rather than deposited:
    its target names a file position its bytes do not occupy, so writing it here
    would scatter them. Routing it is the host's job (it is the one that knows
    the parent) — see :func:`encoded_pixel_bytes`.

    **A palette written inside the document's own pixel buffer** — an Offset
    window into the graphic's file, routinely overlapping its tiles — is taken
    into that buffer and its baseline as it lands (:func:`absorb_written`).
    Otherwise the buffer keeps the colour bytes from before, and the next pixel
    write, which lays down the whole buffer, puts them back over the edit.
    """
    own = doc.data_config
    if pixel and own.write_enabled and own.writes_through_parent:
        raise PipelineError(
            Stage.CONTAINER,
            Pathway.TILEMAP if doc.is_tilemap else Pathway.PIXEL,
            "this region is a slice of a larger one, so its bytes are written "
            "through the entry that owns them; nothing was written here",
            "write",
        )
    if pixel and doc.is_tilemap:
        # ``pixel`` means "the entry's own data", and a tilemap entry's own data
        # is its cells. Its pixel pathway points at whatever tile source it is
        # bound to — a *different* entry's file — which must never be written as
        # a side effect of saving the map (``docs/design/tilemap-entry.md`` §3).
        wrote_pixel = _save_tilemap(doc, reg)
    elif pixel and doc.pixel_config.write_enabled:
        _save_pixel(doc, reg)
        wrote_pixel = True
    else:
        wrote_pixel = False
    written = (
        _save_palette(doc, reg)
        if palette and doc.palette_config.write_enabled
        else None
    )
    window = _plain_window(doc.palette_config, written)
    anchor = file_anchor(doc, reg)
    if window is not None and anchor is not None:
        absorb_written(doc, window, anchor)
    return SaveRecord(wrote_pixel, written is not None, window)


def _plain_window(cfg: PathwayConfig, data: bytes | None) -> WrittenBytes | None:
    """Where ``data`` — what ``cfg``'s write just laid down — sits in its files,
    when that is a plain position: the raw container, nothing reordered or
    packed, and a target on disk rather than in a buffer."""
    if data is None or not cfg.reads_raw_bytes or cfg.container_id != RAW_CONTAINER:
        return None
    target = cfg.write_target()
    if target.data is not None:
        return None
    return WrittenBytes(target.paths, target.offset, data)


def file_anchor(doc: Document, reg: Registry) -> int | None:
    """The file offset ``doc.pixel_data[0]`` holds, when the buffer is its
    file's bytes in place — or None.

    In place means read straight off disk (no unsaved parent's buffer, which may
    be a reordered one), through a container that keeps positions, with nothing
    reshaped or decompressed. A slice read out of a dirty parent's buffer can
    still be in place, but only the host knows whether that parent reorders, so
    it answers for that case itself. Never for a tilemap, whose ``pixel_data``
    is another entry's art.
    """
    cfg = doc.pixel_config
    if doc.is_tilemap or not cfg.reads_raw_bytes or cfg.source.data is not None:
        return None
    if cfg.write_target().data is not None:
        return None
    container = reg.plugin(Stage.CONTAINER, cfg.container_id, ContainerPlugin)
    if not container.info.preserves_offsets:
        return None
    return doc.anchor_base


def absorb_written(doc: Document, written: WrittenBytes, anchor: int) -> bool:
    """Take bytes just written to ``doc``'s files into its pixel buffer.

    ``anchor`` is the file offset of ``doc.pixel_data[0]`` (:func:`file_anchor`),
    and ``written.paths`` must be the files the buffer reads; the caller checks
    both. The baseline takes every written byte — it is what the file holds —
    and the buffer every one the user has not edited since that baseline, so an
    unsaved pixel edit in the overlap stays pending rather than being lost. The
    part of ``written`` outside the buffer is ignored. True when the buffer
    changed.
    """
    if tuple(doc.pixel_config.write_target().paths) != tuple(written.paths):
        return False
    start = written.offset - anchor
    data = written.data
    if start < 0:
        data = data[-start:]
        start = 0
    ours = doc.pixel_data
    end = min(len(ours), start + len(data))
    if end <= start:
        return False
    data = data[: end - start]
    landed = ours[:start] + data + ours[end:]
    base = doc.pixel_base_bytes
    if len(base) != len(ours):
        # No record of what was read, so nothing is known to be unsaved.
        doc.pixel_data = landed
        return ours[start:end] != data
    if ours is base:
        # Nothing unsaved: kept one object, as a load leaves them.
        doc.pixel_data = doc.pixel_base_bytes = landed
        return ours[start:end] != data
    merged = bytearray(ours[start:end])
    for i, read in enumerate(base[start:end]):
        if merged[i] == read:
            merged[i] = data[i]
    doc.pixel_base_bytes = base[:start] + data + base[end:]
    doc.pixel_data = ours[:start] + bytes(merged) + ours[end:]
    return ours[start:end] != merged


def export_palette(
    doc: Document, path: str, reg: Registry, preset_id: str | None = None
) -> None:
    """Write ``doc``'s palette to ``path`` as a standalone palette file.

    A **whole-palette** encode, unlike the splicing :func:`_save_palette` does:
    the destination is a new file with nothing in it to preserve, so every entry
    is written and the file holds exactly the colors the panel is showing.
    Uncompressed and at offset 0 — a ``.pal`` is the bytes themselves, whatever
    container the palette was read out of.

    ``preset_id`` names the color format to write in, defaulting to the one the
    palette was *read* with. Callers exporting for interchange pass an explicit
    format instead: a ``.pal`` records nothing about its own encoding, so the
    format a reader has to guess should be a deliberate choice, not a side
    effect of how these colors happened to arrive.
    """
    engine, preset = reg.engine_for(
        preset_id or doc.palette_config.interpret_preset_id, ColorCodecPlugin
    )
    data = run_stage(
        Stage.INTERPRET_PALETTE,
        Pathway.PALETTE,
        lambda: engine.encode(doc.palette, preset.params, doc.palette_ctx),
        plugin=preset.id,
    )

    def write() -> None:
        container = reg.plugin(Stage.CONTAINER, RAW_CONTAINER, ContainerPlugin)
        _deposit(FileRef(path), lambda t: container.write(data, t, doc.palette_ctx))

    run_stage(Stage.CONTAINER, Pathway.PALETTE, write, "write", plugin=RAW_CONTAINER)


def _existing(path: str) -> bytes:
    """A *destination's* current bytes, or ``b""`` when it isn't there yet.

    Write-side only. A missing source is a hard failure — reading one lets the
    OSError out so the load stops and says so, rather than opening an empty
    document that looks like a file full of zeroes.
    """
    target = Path(path)
    return target.read_bytes() if target.exists() else b""


def _deposit(ref: FileRef, produce: Callable[[WriteTarget], bytes]) -> None:
    """Hand ``ref``'s current bytes to ``produce`` and store what it returns.

    The mirror of :func:`acquire_source`, and the only place a pathway writes a file.
    The destination is read first because a container returns it *whole* — that is
    what lets it keep the framing and the surrounding bytes it never decoded — so
    it has to be shown what is there to keep.

    With several files the returned buffer is cut back apart at the boundaries the
    files on disk have *now*, and each piece written to its own file. So the
    result has to be the length it was handed: the boundaries are the only thing
    that says which bytes belong to which file, and a buffer that changed size has
    moved every boundary after the change by an unknown amount. Refusing is the
    only safe answer — the alternative is writing most of a sprite sheet into the
    wrong chip. A single file has no boundaries to keep and so is free to grow or
    shrink, which is what a fresh palette export relies on.

    Files whose bytes did not change are left alone rather than rewritten
    identically: editing one tile of a region spread over four ROM chips should
    not touch the timestamps of the three that did not change.
    """
    if len(ref.paths) == 1:
        existing = _existing(ref.path)
        result = produce(WriteTarget(existing, ref.path, ref.offset, ref.length))
        replace_file(ref.path, result)
        return
    blobs = [_existing(path) for path in ref.paths]
    existing = b"".join(blobs)
    result = produce(WriteTarget(existing, ref.path, ref.offset, ref.length))
    if len(result) != len(existing):
        raise ValueError(
            f"result is {len(result)} bytes but the {len(ref.paths)} files it has "
            f"to be split back into hold {len(existing)}; the file boundaries "
            "would move, so nothing was written"
        )
    at = 0
    for path, blob in zip(ref.paths, blobs, strict=True):
        chunk = result[at : at + len(blob)]
        at += len(blob)
        if chunk != blob:
            replace_file(path, chunk)


def replace_file(path: str, data: bytes) -> None:
    """Make ``path`` hold exactly ``data``, all at once or not at all.

    Written beside it under a temporary name and moved over it, so a crash, a
    full disk or a locked file part way through leaves the original whole
    rather than a truncated ROM with no copy anywhere. A symbolic link is
    followed, so the file it names is replaced rather than the link itself. An
    existing file keeps its permission bits; a new one gets the ones the umask
    allows, as any other file the user creates would.

    Windows refuses the move while another program holds the file open without
    delete sharing — an emulator running the ROM, a scanner, the indexer — and
    most do. The file is then overwritten in place instead: not atomic, but the
    write every program holding it open already allows, and the only one left.
    """
    target = Path(os.path.realpath(path))
    fd, temp = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
        if target.exists():
            shutil.copymode(target, temp)
        else:
            # mkstemp creates the file owner-only, which a ROM or palette the
            # user exports has no reason to be.
            os.chmod(temp, 0o666 & ~_umask())
        try:
            os.replace(temp, target)
        except PermissionError:
            if not target.exists():
                raise
            with contextlib.suppress(OSError):
                os.unlink(temp)
            with target.open("r+b") as out:
                out.write(data)
                out.truncate()
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise


def _umask() -> int:
    """The process umask. Reading it means setting it, so it is set straight
    back; there is no other portable way to ask."""
    mask = os.umask(0)
    os.umask(mask)
    return mask


def _offsets_survived(source: ReadSource, payload: bytes, recorded: int) -> bool:
    """Is ``payload`` the file's own bytes from ``recorded`` on — the claim a
    container makes when it says ``preserves_offsets``?

    That claim is what lets a slice of the entry seek straight to its offset in
    the file instead of reading through the parent's buffer, so a container that
    gets it wrong is not a cosmetic mistake: every slice of it decodes bytes from
    somewhere else entirely, and nothing else in the pipeline is in a position to
    notice. Here both buffers are already in hand, which makes the claim one
    comparison to check.

    Only the **overlap** is compared, so a container that pads its payload past
    the end of the file is not accused: a byte the file does not have cannot be at
    the wrong position in it. An empty overlap under a non-empty payload is still
    a miss — nothing in the file backs those bytes at all. Both buffers are viewed
    rather than sliced, since copying a multi-megabyte ROM to compare it would
    cost more than the comparison.
    """
    start = max(0, recorded - source.base)
    window = memoryview(source.data)[start : start + len(payload)]
    if payload and not window:
        return False
    return memoryview(payload)[: len(window)] == window


def _check_offsets_preserved(
    plugin: ContainerPlugin, source: ReadSource, payload: bytes, ctx: PipelineContext
) -> None:
    """Warn when a container's payload contradicts its ``preserves_offsets``.

    Aimed at whoever can act on it — the author of the container, who is often the
    same person building the project it is for — but written to be readable by the
    user who only sees the damage: slices that render as garbage while the file
    they came from renders fine.
    """
    if not plugin.info.preserves_offsets or plugin.info.id == RAW_CONTAINER:
        return
    if _offsets_survived(source, payload, int(ctx.get(KEY_SOURCE_OFFSET, 0) or 0)):
        return
    warn(
        ctx,
        f"{plugin.info.short_name or plugin.info.name} moves bytes it says it keeps",
        "This container's payload is not the file's own bytes from\n"
        "the payload offset on, but it declares that positions\n"
        "survive its read. Anything resolving an offset against\n"
        "this entry - a slice of it, an Offset palette - will go to\n"
        "the file and land on the wrong bytes, while this entry\n"
        "itself looks right.\n"
        "Drop the preserves_offsets=True from the plugin: the\n"
        "default reads through this container's own bytes.",
        plugin.info.id,
    )


def _check_window(
    cfg: PathwayConfig, source: ReadSource, ctx: PipelineContext, pathway: Pathway
) -> None:
    """Say so when a slice's window runs past the end of the bytes it is cut
    from, and refuse one that starts there.

    Cutting a buffer past its end is a short or an empty window rather than an
    error, so without this a slice of a file that shrank — or one given the
    wrong length — opens on fewer bytes than it asked for and nothing says so.
    A short window still opens, since what is there is the file's own bytes;
    one with nothing in it is refused, because an empty slice is not a picture
    to correct and a decompressor handed nothing fails with an error that names
    the stream rather than the slice.

    Only a **stated** length is checked: a window left open runs to the end of
    whatever is there by design. And only for the raw container, which cuts
    exactly this window — a framing container works out its own start and
    ignores the offset. A nested slice outside its parent is refused by the
    app's load funnel before it gets here (``workspace.outside_parent``), with
    the parent named.

    The refusal is only for a window cut straight from the files, where the
    buffer's end *is* the file's. One cut from a buffer the host was handed —
    a parent's live or reordered view, a parent slice's decode — is also read
    to build other entries' configs, where a raise would be new and the empty
    window is what those callers already take; it is warned about instead.
    """
    if source.length is None or source.length <= 0 or cfg.container_id != RAW_CONTAINER:
        return
    size = len(source.data)
    start = source.start
    if start >= size and cfg.source.data is None:
        raise PipelineError(
            Stage.CONTAINER,
            pathway,
            f"the slice starts at {format_hex(source.offset)}, but the file ends "
            f"at {format_hex(source.base + size)}, so there is nothing to read. "
            "Edit Slice to move it inside the file.",
            "read",
        )
    short = min(source.length, start + source.length - size)
    if short <= 0:
        return
    unit = "byte" if short == 1 else "bytes"
    warn(
        ctx,
        f"Slice runs {short:,} {unit} past the end of the file",
        "The file is shorter than this slice's window, so\n"
        f"its last {short:,} {unit} are missing from what is\n"
        "shown, and a save writes back only what is there.\n"
        "Edit Slice to fit it, or repick the file with\n"
        "Edit File Container if it is the wrong one.",
        "slice",
    )


def _read_reshape_decompress(
    cfg: PathwayConfig, ctx: PipelineContext, reg: Registry, pathway: Pathway
) -> bytes:
    # Said once per load, here rather than where the config was built, because a
    # notice needs the context a load creates. Without it the user meets a file
    # that opens looking wrong with Write greyed out and nothing saying why.
    for stage, wanted in cfg.missing_plugins:
        warn(
            ctx,
            f"Missing plugin: {wanted}",
            f"This entry reads through a {stage.value} plugin this build\n"
            "does not have, so its bytes are shown untransformed and\n"
            "cannot be saved. Install the plugin, or choose a different\n"
            f"{stage.value} to make the entry editable again.",
            stage.value,
        )
    # Same moment, same reason: an input the host could not resolve has already
    # put its stage on the fallback, and this is where the user learns why.
    for stage, summary, detail in cfg.input_problems:
        warn(ctx, summary, detail, stage.value)

    held: list[ReadSource] = []

    def read() -> bytes:
        source, files = acquire_source(cfg.source)
        _check_window(cfg, source, ctx, pathway)
        held.append(source)
        # Provenance the host owns, because it is the host that knows where the
        # bytes came from; the container publishes only KEY_SOURCE_OFFSET, which
        # is a fact about the format rather than about the source. Both keys are
        # set before the container runs, so one that wants to know how its buffer
        # was assembled can read KEY_SOURCE_FILES while assembling it.
        ctx.set(KEY_SOURCE_PATH, source.path)
        ctx.set(KEY_SOURCE_FILES, files)
        plugin = reg.plugin(Stage.CONTAINER, cfg.container_id, ContainerPlugin)
        payload = plugin.read(source, ctx)
        # After the read, because the offset the check is against is one the
        # container publishes while running.
        _check_offsets_preserved(plugin, source, payload, ctx)
        return payload

    raw = run_stage(Stage.CONTAINER, pathway, read, "read", plugin=cfg.container_id)
    # What a save of a whole file fills back up to (:func:`_fill_region`).
    ctx.set(KEY_REGION_LENGTH, len(raw))
    # The reshape sits between the container and the decompressor so that a
    # compressed structure inside an interleaved region is contiguous by the
    # time compression sees it. It is handed the container's whole payload —
    # a reshape is region-scoped, and the region is what Read produced.
    shaped = run_stage(
        Stage.RESHAPE,
        pathway,
        lambda: reg.plugin(Stage.RESHAPE, cfg.reshape_id, ReshapePlugin).reshape(
            raw, ctx
        ),
        "reshape",
        plugin=cfg.reshape_id,
    )
    surround, start = _surround_of(cfg, reg, lambda: held[0] if held else None)
    with (
        _seeded_inputs(ctx, cfg, Stage.COMPRESSION),
        _stage_surround(ctx, surround, start),
    ):
        return run_stage(
            Stage.COMPRESSION,
            pathway,
            lambda: reg.plugin(
                Stage.COMPRESSION, cfg.compression_id, CompressionPlugin
            ).decompress(shaped, ctx),
            "decompress",
            plugin=cfg.compression_id,
        )


def _save_pixel(doc: Document, reg: Registry) -> None:
    # The decompressed pixel bytes are the source of truth: edits are already
    # spliced into them (encode_tiles -> Document.replace_bytes), so saving is just
    # compress + write of the buffer as it stands. Writing the bytes is exactly
    # equivalent to encode(decode(bytes)) for these codecs, and avoids decoding the
    # whole file just to save it. Note that a real compressor may make different
    # encoding choices than the original stream, so writing a *compressed* pathway
    # can rewrite equivalent-but-different bytes inside the slot even where nothing
    # was edited — harmless, and rare: dirty tracking gates Write All.
    doc.pixel_ctx.set(KEY_WRITE_PRESET, doc.pixel_config.interpret_preset_id)
    _compress_unshape_write(
        doc.pixel_config, doc.pixel_data, doc.pixel_ctx, reg, Pathway.PIXEL
    )
    # The file now holds these bytes, so they are the baseline the next reload
    # measures unsaved edits against — the palette's rule (:func:`_save_palette`).
    doc.pixel_base_bytes = doc.pixel_data


def _save_tilemap(doc: Document, reg: Registry) -> bool:
    """Encode a tilemap's cells and write them back through its own container;
    False when the map is view-only and nothing was written.

    Re-encoded from the cells rather than written from the buffer they were read
    into, unlike :func:`_save_pixel`. A tilemap edit changes a *cell*, which is a
    model object and not a byte range, so the cells are the source of truth here
    and the buffer is only what they came from. The round trip is exact — every
    field a format has survives it (:mod:`celpix.plugins.builtins.tilemap_codec`)
    — so an unedited map still writes back the bytes it was read from.

    The container's write half is what preserves everything around the payload:
    a screen's trailing metadata block, a panel's flag table. Nothing here has to
    know those exist.

    What is encoded is :attr:`~celpix.core.document.Document.settled_cells` and
    not the cells as they stand: on a format storing one palette row for several
    cells the two differ, and a save that wrote the difference would store a
    picture the model never showed. Settling here rather than trusting the edit
    funnel is what makes that structural — this is where a headless save, and any
    write that never went through the UI, both arrive.
    """
    cfg = doc.tilemap_config
    if cfg is None or not cfg.write_enabled:
        return False
    encoded = _encoded_cells(doc, cfg, reg)
    data = doc.spliced_cells(encoded)
    _compress_unshape_write(cfg, data, doc.tilemap_ctx, reg, Pathway.TILEMAP)
    # As :func:`_save_pixel`: the bytes just written are the file's — and the
    # cells now cover exactly what was just encoded of them.
    doc.tilemap_data = doc.tilemap_base_bytes = data
    doc.tilemap_extent = len(encoded)
    return True


def _tilemap_region(doc: Document, cfg: PathwayConfig, reg: Registry) -> bytes:
    """The map's region as a save writes it: the cells encoded, followed by the
    tail of the buffer that lies past the cells' **extent**.

    The tail is what a decode dropped — a trailing partial cell, whatever a
    prefix-decoding codec never reached — and the read handed it over as part of
    the region, so the write hands it back. Cut, a whole-file map loses its last
    bytes, a compressed one packs a shorter stream than it unpacked, and under a
    reshape the region is permuted at a different length, which moves every
    byte. It starts at the extent the cells were decoded from and every edit has
    moved since (:attr:`~celpix.core.document.Document.tilemap_extent`), not at
    the new encoding's length: once an edit removes a record the two differ, and
    the bytes between them are that record, which a save must not put back.
    The same splice an edit makes (``TilemapEditMixin._reencode_cells``).
    """
    return doc.spliced_cells(_encoded_cells(doc, cfg, reg))


def _encoded_cells(doc: Document, cfg: PathwayConfig, reg: Registry) -> bytes:
    """The cells a save writes, encoded: the settled list
    (:attr:`~celpix.core.document.Document.settled_cells`)."""
    return encode_cells(
        doc.settled_cells, cfg.interpret_preset_id, reg, doc.tilemap_ctx
    )


def encoded_tilemap_bytes(
    doc: Document, reg: Registry, *, within: tuple[bytes, int] | None = None
) -> bytes:
    """A tilemap's cells as a save would lay them down: encoded and compressed.

    :func:`encoded_pixel_bytes` for the other pathway, and needed for the same
    reason: a map carved as a **slice** is a window of its parent's buffer, and
    its cells are its edit — where ``pixel_data`` on a tilemap document is the
    art it borrows from another entry entirely, which the parent's region at
    this offset has nothing to do with (``docs/design/slices-and-parents.md``).
    ``within`` is as there.

    A map that cannot be written — no cell pathway, or one read view-only —
    raises rather than handing back bytes a fold would splice in regardless.
    """
    cfg = _read_within(doc.tilemap_config, within)
    if cfg is None or not cfg.write_enabled:
        raise PipelineError(
            Stage.INTERPRET_TILEMAP,
            Pathway.TILEMAP,
            "this map is view-only, so it has no bytes to write back",
            "encode",
        )
    data = _tilemap_region(doc, cfg, reg)
    return _compress_unshape(cfg, data, doc.tilemap_ctx, reg, Pathway.TILEMAP)


def encoded_pixel_bytes(
    doc: Document, reg: Registry, *, within: tuple[bytes, int] | None = None
) -> bytes:
    """The pixel buffer as a save would lay it down: compressed and un-reshaped.

    :func:`_save_pixel` without the deposit, for an entry that is not the
    owner of its bytes: **every slice** (``writes_through_parent``). Those bytes
    belong at an offset in the parent's buffer, and only the parent's own write —
    which carries the whole region through ``unshape`` and the container, and
    lets the container repair what the edit invalidated — knows where that lands
    in the files. The host splices this in and writes the parent
    (``docs/design/slices-and-parents.md`` §2 and §4), exactly as an Offset
    palette in the same position rides its owner (:func:`spliced_palette_bytes`).

    The slot checks still apply and are still made here, against the slice's own
    bounds: what is produced has to fit the window it came from wherever it is
    ultimately delivered.

    ``within`` is the buffer the slot sits in **now** and the file offset of
    its first byte — the parent's live bytes, for a fold. A compressor may
    build its stream out of the bytes around and under the slot (a scheme that
    rebuilds a whole shared texture to change one picture in it), and the
    slice's own config carries those bytes as they were when *it* was read.
    Two slices over one compressed window would then each re-pack the window
    from that old copy, and whichever folded second would silently put back
    everything the first changed. Without ``within`` the read side is used.
    """
    return _compress_unshape(
        _read_within(doc.pixel_config, within),
        doc.pixel_data,
        doc.pixel_ctx,
        reg,
        Pathway.PIXEL,
    )


def _read_within(
    cfg: PathwayConfig | None, within: tuple[bytes, int] | None
) -> PathwayConfig | None:
    """``cfg`` reading from ``within`` — ``(buffer, file offset of its first
    byte)`` — instead of whatever its source held; ``cfg`` itself without one."""
    if cfg is None or within is None:
        return cfg
    data, base = within
    return replace(cfg, source=replace(cfg.source, data=data, data_base=base))


def deposit_raw(
    paths: tuple[str, ...],
    offset: int,
    length: int,
    merge: Callable[[bytes], bytes],
    pathway: Pathway,
) -> None:
    """Write ``length`` bytes at ``offset`` of the joined ``paths``, straight —
    through no container — as ``merge`` makes them from what is there now.

    For a slice lying wholly **outside** the window its file's container reads,
    as `container.ines` reads only an NES cartridge's CHR ROM and every program
    slice sits before it: the file's own write never carries those bytes, and a
    container that only skips (never permutes) leaves them at their file
    positions, so they are written where the slice read them
    (``docs/design/slices-and-parents.md`` §4a). ``merge`` is handed the window
    as the file holds it at the moment of writing, so what it lays down can be
    the slice's changes alone. The files must already reach past the window;
    a write that would grow them is refused.
    """

    def produce(target: WriteTarget) -> bytes:
        existing = target.existing
        if offset < 0 or offset + length > len(existing):
            raise ValueError(
                f"{format_hex(offset)}+{format_hex(length)} runs past the "
                f"{format_hex(len(existing))} bytes the file holds"
            )
        window = merge(existing[offset : offset + length])
        assert len(window) == length
        return existing[:offset] + window + existing[offset + length :]

    try:
        _deposit(FileRef(paths), produce)
    except (OSError, ValueError) as exc:
        raise PipelineError(Stage.CONTAINER, pathway, str(exc), "write") from exc


def _save_palette(doc: Document, reg: Registry) -> bytes | None:
    """Encode + write the palette, **splicing** only the entries that changed;
    returns the window as written, or None when nothing was.

    A color codec round-trips ARGB faithfully but not *bytes*: anything outside
    its masks is dropped, and an indexed codec has no inverse at all. So writing
    a full re-encode would rewrite — and corrupt — entries the user never
    touched. Instead the freshly encoded bytes of edited entries are spliced
    into the window **as the target holds it now**, leaving every other byte
    exactly as it is found.

    Now, not as it was read (:attr:`Document.palette_base_bytes`): an Offset
    window sized to 256 entries routinely runs on into the graphic it colours,
    and that graphic's own write may have just changed those bytes. Splicing
    into the copy taken at load wrote the old tiles back over the new ones. For
    the same reason a palette with no edited entries is not written at all —
    there is nothing of its own to put down.

    Falls back to a whole-palette encode when there is nothing to splice into —
    no original bytes, or a palette whose length no longer matches them (a
    format switch changes the entry size, so the old buffer doesn't apply).
    """
    encoded, engine, preset = _encoded_palette(doc, reg)
    base = doc.palette_base_bytes
    if base and len(base) == len(encoded):
        if not doc.palette_edits:
            return None
        base = _palette_window_now(doc, reg, base)
    data = _splice_palette(doc, encoded, engine, preset, base)
    _compress_unshape_write(
        doc.palette_config, data, doc.palette_ctx, reg, Pathway.PALETTE
    )
    # The file now holds these bytes, so they become the baseline for the next
    # splice and no entry is outstanding. Skipping this would make a second save
    # splice against pre-save bytes and undo the first one's edits.
    doc.palette_base_bytes = data
    doc.palette_edits = set()
    return data


def spliced_palette_bytes(
    doc: Document, reg: Registry, base: bytes | None = None
) -> bytes:
    """The palette's byte image as a save would write it: the freshly encoded
    bytes of the *edited* entries spliced into ``base`` — by default the buffer
    it was read from.

    The encode half of :func:`_save_palette`, usable without a write target —
    an Offset palette living inside a reordered region persists an edit by
    splicing this into the owning entry's pixel buffer rather than through its
    own (write-disabled) pathway (``docs/design/palette-editing.md`` §2). That
    caller passes the window as the owner's buffer holds it **now**, for the
    reason :func:`_save_palette` re-reads its target: the window runs on into
    tiles, and splicing into the copy taken at load would put back the ones
    edited since. A ``base`` of the wrong length is not the window and is
    ignored.
    """
    encoded, engine, preset = _encoded_palette(doc, reg)
    original = doc.palette_base_bytes
    if base is not None and len(base) == len(original):
        original = base
    return _splice_palette(doc, encoded, engine, preset, original)


def _encoded_palette(doc: Document, reg: Registry):  # noqa: ANN202 - (bytes, codec, preset)
    """The whole palette encoded, with the codec and preset that encoded it."""
    cfg = doc.palette_config
    engine, preset = reg.engine_for(cfg.interpret_preset_id, ColorCodecPlugin)
    encoded = run_stage(
        Stage.INTERPRET_PALETTE,
        Pathway.PALETTE,
        lambda: engine.encode(doc.palette, preset.params, doc.palette_ctx),
        plugin=preset.id,
    )
    return encoded, engine, preset


def _palette_window_now(doc: Document, reg: Registry, fallback: bytes) -> bytes:
    """The palette's window as its target holds it at this moment.

    What :func:`_save_palette` splices into. ``fallback`` — the bytes as last
    read or written — stands in when the window can no longer be read at its old
    size, which leaves the write no worse than splicing into the load-time copy.
    """
    try:
        now = _read_reshape_decompress(
            doc.palette_config, PipelineContext(), reg, Pathway.PALETTE
        )
    except PipelineError:
        return fallback
    return now if len(now) == len(fallback) else fallback


def _splice_palette(
    doc: Document,
    encoded: bytes,
    engine,  # noqa: ANN001
    preset,  # noqa: ANN001
    original: bytes,
) -> bytes:
    if not original or len(original) != len(encoded):
        return encoded
    size = run_stage(
        Stage.INTERPRET_PALETTE,
        Pathway.PALETTE,
        lambda: engine.bytes_per_entry(preset.params),
        plugin=preset.id,
    )
    if size <= 0:
        return encoded
    per_unit = getattr(engine, "entries_per_unit", None)
    step = max(1, per_unit(preset.params)) if per_unit is not None else 1
    out = bytearray(original)
    for index in doc.palette_edits:
        # The unit the entry lives in, not the entry: a Game Boy shade shares its
        # byte with three others, so the byte is the smallest thing that can be
        # put back. Its neighbours re-encode to what they already were.
        start = (index // step) * size
        if 0 <= start and start + size <= len(out):
            out[start : start + size] = encoded[start : start + size]
    return bytes(out)


def _compress_unshape_write(
    cfg: PathwayConfig,
    data: bytes,
    ctx: PipelineContext,
    reg: Registry,
    pathway: Pathway,
) -> None:
    """Compress ``data``, undo any reshape, and write it to the config's target."""
    shaped = _compress_unshape(cfg, data, ctx, reg, pathway)
    target = cfg.write_target()

    def write() -> None:
        container = reg.plugin(Stage.CONTAINER, cfg.container_id, ContainerPlugin)
        _deposit(target, lambda dest: container.write(shaped, dest, ctx))

    run_stage(Stage.CONTAINER, pathway, write, "write", plugin=cfg.container_id)
    if target.length is None and ctx.get(KEY_REGION_LENGTH) is not None:
        # The file's region is now what was just written — longer, where a whole
        # file's stream outgrew it — and the next save fills back up to that.
        ctx.set(KEY_REGION_LENGTH, len(shaped))


def _compress_unshape(
    cfg: PathwayConfig,
    data: bytes,
    ctx: PipelineContext,
    reg: Registry,
    pathway: Pathway,
) -> bytes:
    """``data`` compressed and un-reshaped: the bytes that belong in the slot.

    The write minus the deposit, so the checks that make a slot safe are stated
    once and hold however the bytes are then delivered — through the container to
    a file, or spliced into a parent's buffer
    (:func:`encoded_pixel_bytes`).

    **The write is the read run backwards, in reshaped space.** The read handed
    the decompressor a whole region and it unpacked a prefix of it; the write
    packs a stream and fills it back up to that region *before* the unshape, so
    the permutation runs over the length the read's did and every byte goes back
    to the part it came from (:func:`_fill_region`). Which region:

    - A bounded target (``length`` set — a slice of a larger file) is a hard
      slot: a result that would overflow it raises before anything touches the
      file.
    - A whole file under a **self-delimiting** scheme has the length its read
      recorded (``KEY_REGION_LENGTH``) as its region, and keeps its tail. It may
      grow, reshaped or not: the region *is* the file, so a longer file is still
      one region, split by the same fractions on its next read.
    - Everything else unbounded is no region at all — the stream is the region:
      a scheme with **no end marker**, whose read decodes the whole region and
      would read a kept tail back as data; a slice with no stated length, which
      writes through its parent and is spliced in short, leaving the parent's
      bytes after it to the parent; and a new file packed from nothing, or a
      resize, which sets the region's size itself
      (:func:`~celpix.pipeline.newfile.resize_file`).

    Only a **compressed** pathway is filled. Everywhere else the result is the
    length of the buffer it was read from, so a short one means something the
    pathway didn't expect, and inventing bytes to cover it would bury that —
    under a reshape it is refused, since a shorter region is a different
    permutation.
    """

    surround, start = _surround_of(cfg, reg, lambda: _read_side_source(cfg))
    with (
        _seeded_inputs(ctx, cfg, Stage.COMPRESSION),
        _stage_surround(ctx, surround, start),
    ):
        packed = run_stage(
            Stage.COMPRESSION,
            pathway,
            lambda: reg.plugin(
                Stage.COMPRESSION, cfg.compression_id, CompressionPlugin
            ).compress(data, ctx),
            "compress",
            plugin=cfg.compression_id,
        )
    packed = _fill_region(cfg, packed, ctx, reg, pathway)
    return run_stage(
        Stage.RESHAPE,
        pathway,
        lambda: reg.plugin(Stage.RESHAPE, cfg.reshape_id, ReshapePlugin).unshape(
            packed, ctx
        ),
        "unshape",
        plugin=cfg.reshape_id,
    )


def _read_side_source(cfg: PathwayConfig) -> ReadSource | None:
    """The buffer ``cfg``'s read was cut from, as it stands now.

    What a save consults for the bytes around its region — a scheme packing
    against what precedes its stream, a kept tail — and it has to be the buffer
    the *read* used, or the two directions disagree about what surrounds the
    stream: a parent's live or reordered bytes when the config carries them, the
    destination on disk otherwise. ``None`` for a destination that does not
    exist yet.
    """
    side = _read_side(cfg)
    return side[0] if side else None


def _read_side(cfg: PathwayConfig) -> tuple[ReadSource, tuple[SourceFile, ...]] | None:
    """:func:`_read_side_source` with the files it was joined from, for a
    container run that publishes them as the read does."""
    ref = cfg.source if cfg.source.data is not None else cfg.write_target()
    try:
        return acquire_source(ref)
    except OSError:
        return None


def _fill_region(
    cfg: PathwayConfig,
    packed: bytes,
    ctx: PipelineContext,
    reg: Registry,
    pathway: Pathway,
) -> bytes:
    """``packed`` — a stream in reshaped space — brought to its region's length,
    or refused where it cannot be (:func:`_compress_unshape` says which region).

    A short compressed stream leaves room at the end, and what goes there is the
    pathway's :class:`~celpix.pipeline.pathway.SlotFill`: ``$FF`` or ``$00``, or
    the tail the region already holds. A self-delimiting stream's reader stops
    before those bytes, so there the choice is only about what someone reading
    the file finds. A **whole file** always keeps its tail: the fill is a slice
    setting, chosen by someone who measured the slot, and the bytes past a
    file's stream — padding, or data carved in with it — are no one's to
    overwrite. It has a tail only under a self-delimiting scheme, though:
    without an end marker the read decodes the whole file, so the stream alone
    is the file.
    """
    target = cfg.write_target()
    bounded = target.length is not None
    compressed = cfg.compression_id != NO_COMPRESSION
    reshaped = cfg.reshape_id != NO_RESHAPE
    if bounded:
        region = target.length
    elif (
        compressed
        and not cfg.writes_through_parent
        and self_delimiting(
            reg.plugin(Stage.COMPRESSION, cfg.compression_id),
            cfg.inputs.get(Stage.COMPRESSION),
        )
    ):
        region = ctx.get(KEY_REGION_LENGTH)
    else:
        region = None
    if region is None or len(packed) == region:
        return packed
    where = (
        f"{target.length}-byte slot at {format_hex(target.offset)} in {target.path}"
        if bounded
        else f"{region}-byte region of {target.path}"
    )
    if len(packed) > region:
        if bounded:
            raise PipelineError(
                Stage.CONTAINER,
                pathway,
                f"result ({len(packed)} bytes) exceeds the {where}",
                "write",
            )
        # A whole file grows, reshaped or not: its next read reshapes whatever
        # length the file has, so the region grows with it.
        return packed
    if not compressed:
        if reshaped:
            raise PipelineError(
                Stage.RESHAPE,
                pathway,
                f"result ({len(packed)} bytes) must fill the {where} exactly: a "
                "reshape's boundaries are fractions of the region, so a shorter "
                "region is a different reshape",
                "unshape",
            )
        return packed
    filler = cfg.slot_fill.filler if bounded else b""
    if filler:
        return packed + filler * (region - len(packed))
    if bounded and not reshaped:
        # Written short, the container's splice leaves the old tail standing.
        return packed
    tail = _region_now(cfg, reg, pathway)[len(packed) : region]
    return packed + tail + bytes(region - len(packed) - len(tail))


def _region_now(cfg: PathwayConfig, reg: Registry, pathway: Pathway) -> bytes:
    """``cfg``'s region as its read would see it now, in reshaped space: where a
    kept tail comes from. Empty when there is nothing there yet. A read that
    fails raises: the tail is bytes the user never asked to lose, so a save that
    cannot find them stops rather than zeroing them."""
    side = _read_side(cfg)
    if side is None:
        return b""
    source, files = side
    # The provenance the read publishes before its container runs, so a
    # container that assembles its region by KEY_SOURCE_FILES hands back the
    # same region here (:func:`_read_reshape_decompress`).
    ctx = PipelineContext()
    ctx.set(KEY_SOURCE_PATH, source.path)
    ctx.set(KEY_SOURCE_FILES, files)
    raw = run_stage(
        Stage.CONTAINER,
        pathway,
        lambda: reg.plugin(Stage.CONTAINER, cfg.container_id, ContainerPlugin).read(
            source, ctx
        ),
        "read",
        plugin=cfg.container_id,
    )
    return run_stage(
        Stage.RESHAPE,
        pathway,
        lambda: reg.plugin(Stage.RESHAPE, cfg.reshape_id, ReshapePlugin).reshape(
            raw, ctx
        ),
        "reshape",
        plugin=cfg.reshape_id,
    )
