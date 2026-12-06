"""Arrangement sub-step: block/row-interleave placement and the 2D byte walk.

These carry real regression risk — the slot↔cell mapping must reduce *exactly* to
row-major when blocks are off (or the ordinary view breaks), the interleave layout
must match how 8×16 sprite sheets are actually stored, and the 2D reflow is
bit-exact byte arithmetic. The trivial getters on ViewOptions are not tested.
"""

from __future__ import annotations

import random

from celpix.core.arrangement import (
    ARRANGEMENT_PRESETS,
    BLOCK_ORDERS,
    BlockLayout,
    arrangement_preset_for,
    bitmap_tile_sizes,
    compose_window,
    detect_row_stride,
    reflow_2d,
    slots_holding_data,
    split_coverage,
    split_grid,
)
from celpix.core.index_grid import IndexGrid
from uihelpers import picture_rows


def test_plain_layout_is_row_major_both_directions() -> None:
    # Blocks off must be identical to slot ↔ (slot % cols, slot // cols); the whole
    # existing view path relies on this reduction.
    layout = BlockLayout(columns=4)
    assert layout.is_plain
    for slot in range(12):
        assert layout.slot_to_pos(slot) == (slot % 4, slot // 4)
    for tx in range(4):
        for ty in range(3):
            assert layout.pos_to_slot(tx, ty) == ty * 4 + tx


def test_slot_and_cell_are_inverses_for_every_block_order() -> None:
    for order in BLOCK_ORDERS:
        layout = BlockLayout(
            columns=6, block_columns=2, block_rows=2, block_order=order
        )
        seen: set[tuple[int, int]] = set()
        for slot in range(24):  # 6 wide × 4 tall = 24 cells, one block-row is 12
            cell = layout.slot_to_pos(slot)
            assert cell not in seen  # the mapping is a bijection over the cells
            seen.add(cell)
            assert layout.pos_to_slot(*cell) == slot


def test_sequential_block_stacks_consecutive_tiles_vertically() -> None:
    # NES/GB 8×16: a 1×2 block, filled block-by-block, stacks tile i (top) over
    # tile i+1 (bottom); the next sprite lands in the next column.
    layout = BlockLayout(columns=4, block_rows=2)
    assert layout.slot_to_pos(0) == (0, 0)  # sprite 0 top
    assert layout.slot_to_pos(1) == (0, 1)  # sprite 0 bottom
    assert layout.slot_to_pos(2) == (1, 0)  # sprite 1 top
    assert layout.slot_to_pos(3) == (1, 1)  # sprite 1 bottom


def test_column_order_stacks_genesis_sprite_tiles() -> None:
    # Mega Drive / Neo Geo store a multi-tile sprite column-major ("first
    # vertically then horizontally"): a 2×2 sprite is tiles TL, BL, TR, BR — down
    # the first column, then the next — not the row-major TL, TR, BL, BR.
    layout = BlockLayout(columns=2, block_columns=2, block_rows=2, block_order="column")
    assert layout.slot_to_pos(0) == (0, 0)  # TL
    assert layout.slot_to_pos(1) == (0, 1)  # BL — down before across
    assert layout.slot_to_pos(2) == (1, 0)  # TR
    assert layout.slot_to_pos(3) == (1, 1)  # BR


def test_row_interleave_lays_all_tops_then_all_bottoms() -> None:
    # The other 8×16 storage: a whole row of sprite tops precedes the matching row
    # of bottoms. With a 1×2 block over 4 columns, tiles 0..3 are the top row and
    # tiles 4..7 the bottom row.
    layout = BlockLayout(columns=4, block_rows=2, block_order="row-interleave")
    assert [layout.slot_to_pos(s) for s in range(4)] == [
        (0, 0),
        (1, 0),
        (2, 0),
        (3, 0),
    ]
    assert [layout.slot_to_pos(s) for s in range(4, 8)] == [
        (0, 1),
        (1, 1),
        (2, 1),
        (3, 1),
    ]


def test_partial_width_block_column_has_no_slot() -> None:
    # 5 columns with 2-wide blocks: two whole blocks fill x0..3; the last column
    # (x=4) is past the last whole block, so no tile maps there.
    layout = BlockLayout(columns=5, block_columns=2)
    assert layout.pos_to_slot(4, 0) is None
    assert layout.pos_to_slot(3, 0) is not None


def test_compose_window_places_tiles_by_block_layout() -> None:
    # 1×1 tiles carrying their own index make placement directly assertable.
    tiles = [IndexGrid(1, 1, bytes([v])) for v in range(4)]
    layout = BlockLayout(columns=2, block_rows=2)  # one 1×2 block per column
    grid = compose_window(tiles, columns=2, first_tile=0, rows=2, layout=layout)
    assert (grid.get(0, 0), grid.get(0, 1)) == (0, 1)  # column 0 = tiles 0 (top), 1
    assert (grid.get(1, 0), grid.get(1, 1)) == (2, 3)  # column 1 = tiles 2, 3


def test_a_repeated_cell_row_composes_to_the_same_pixels_as_a_fresh_one() -> None:
    """A cell row identical to the one above it reuses that band of the image
    rather than composing it again, and the reuse is keyed on the tiles' object
    *identity*. So the two things worth pinning are that a genuine repeat comes
    out right, and that a row which merely looks similar is not treated as one:
    an equal-but-distinct tile has to compose on its own.
    """
    a = IndexGrid(1, 1, bytes([7]))
    b = IndexGrid(1, 1, bytes([9]))
    twin = IndexGrid(1, 1, bytes([7]))  # equal to `a`, a different object

    # Rows 0 and 1 are the same objects; row 2 differs; row 3 repeats row 2.
    tiles = [a, b, a, b, b, a, b, a]
    grid = compose_window(tiles, columns=2, first_tile=0, rows=4)
    assert [grid.get(x, y) for y in range(4) for x in range(2)] == [
        7, 9,
        7, 9,
        9, 7,
        9, 7,
    ]  # fmt: skip

    # The identity key must not be the only thing consulted for *correctness*:
    # a distinct object with the same pixels still composes to the same picture.
    same = compose_window([a, b, twin, b], columns=2, first_tile=0, rows=2)
    assert [same.get(x, y) for y in range(2) for x in range(2)] == [7, 9, 7, 9]


def test_split_grid_inverts_compose_under_every_block_order() -> None:
    # Copy composes a run into an image and paste cuts it back apart; the pair
    # must be exact, or a round trip through an image editor scrambles tiles.
    for order in BLOCK_ORDERS:
        tiles = [IndexGrid(2, 2, bytes([v] * 4)) for v in range(8)]
        layout = BlockLayout(
            columns=4, block_columns=2, block_rows=2, block_order=order
        )
        grid = compose_window(tiles, columns=4, first_tile=0, rows=2, layout=layout)
        assert split_grid(grid, 2, 2, layout) == tiles


def test_split_grid_pads_a_partial_edge_tile() -> None:
    # A 3×3 image on a 2×2 grid: four tiles, the right/bottom edges zero-filled
    # rather than shrunk, so a codec always gets whole tiles.
    grid = IndexGrid(3, 3, bytes([7] * 9))
    tiles = split_grid(grid, 2, 2)
    assert len(tiles) == 4
    assert bytes(tiles[1].data) == bytes([7, 0, 7, 0])
    assert bytes(tiles[3].data) == bytes([7, 0, 0, 0])


def test_split_coverage_marks_the_padding_split_grid_invented() -> None:
    # Parallel to the tiles above: the same 3×3 image says how far it actually
    # reached, so a write can leave the pad alone instead of stamping it.
    assert split_coverage(3, 3, 2, 2) == [(2, 2), (1, 2), (2, 1), (1, 1)]
    # A block layout can send a slot below a one-tile-tall image entirely —
    # nothing of it is data, so it must read as covering nothing at all.
    layout = BlockLayout(columns=2, block_rows=2)
    assert split_coverage(4, 2, 2, 2, layout) == [(2, 2), (0, 0)]


def test_reflow_2d_gathers_strided_rows_into_contiguous_tiles() -> None:
    # 8-byte tiles, 8 rows → 1 byte/row; a 2-tile-wide bitmap interleaves the two
    # tiles' rows: [t0r0, t1r0, t0r1, t1r1, …]. Reflow must ungather them into two
    # contiguous 8-byte tiles.
    t0 = list(range(0x00, 0x08))
    t1 = list(range(0x10, 0x18))
    stored = bytearray()
    for r in range(8):
        stored.append(t0[r])
        stored.append(t1[r])
    out = reflow_2d(bytes(stored), bytes_per_tile=8, tile_height=8, columns=2)
    assert list(out) == t0 + t1


def test_reflow_2d_pads_partial_bitmap_row() -> None:
    # A window short of a whole bitmap-row (2 tiles × 8 bytes = 16) is padded up, so
    # the output is a whole number of tiles the codec can consume.
    out = reflow_2d(bytes(range(8)), bytes_per_tile=8, tile_height=8, columns=2)
    assert len(out) == 16  # padded to one full 2-tile bitmap-row


def test_reflow_2d_leaves_indivisible_tiles_untouched() -> None:
    # bytes_per_tile not a whole number of per-row chunks has no wide-bitmap reading.
    data = bytes(range(9))
    assert reflow_2d(data, bytes_per_tile=9, tile_height=2, columns=2) == data


def test_slots_holding_data_counts_a_short_last_bitmap_row_full_width() -> None:
    # A 60x80 ARGB4444 bitmap at 6x6 tiles: 10 slots across, 13 whole
    # bitmap-rows, then 2 of 6 pixel rows. Those 2 rows span all 10 slots, so
    # 140 hold data; the 1D count, 9600 / 72 rounded up, is 134, and stopped the
    # last row 4 slots in.
    assert slots_holding_data(9600, 72, 6, 10) == 140
    # A last bitmap-row less than one pixel row deep reaches only the slots its
    # bytes start in: 30 bytes of 12-byte rows is 3 slots.
    assert slots_holding_data(9360 + 30, 72, 6, 10) == 133
    assert slots_holding_data(9360, 72, 6, 10) == 130  # whole bitmap-rows only
    # No wide-bitmap reading (72 bytes are not 7 equal rows): the 1D count.
    assert slots_holding_data(100, 72, 7, 10) == 2


def test_bitmap_tile_sizes_are_the_divisors_that_fit_largest_first() -> None:
    # The whole point is a bitmap whose width the natural tile can't span: 306 px
    # is 38.25 8-px tiles, and 6 is the largest tile that divides it exactly (2
    # would also divide it — taking the *largest* is what keeps tiles usable).
    assert bitmap_tile_sizes(306, 8) == [6, 3, 2, 1]
    assert bitmap_tile_sizes(320, 8)[0] == 8  # already a whole number of tiles
    assert bitmap_tile_sizes(307, 8) == [1]  # prime: only a per-pixel grid spans it
    assert bitmap_tile_sizes(4, 8)[0] == 4  # narrower than one tile: the width itself
    assert bitmap_tile_sizes(306, 256)[0] == 153  # a wide tile can take a big divisor
    # Off, and degenerate inputs, offer nothing: the codec keeps its own tile.
    assert bitmap_tile_sizes(0, 8) == []
    assert bitmap_tile_sizes(-5, 8) == []


def test_arrangement_presets_have_distinct_params() -> None:
    # The UI re-derives the Pattern selection from the four view values, so two
    # presets sharing a param tuple would make that lookup ambiguous (the first
    # would always shadow the second).
    seen = [p.params for p in ARRANGEMENT_PRESETS]
    assert len(seen) == len(set(seen))
    # Their block_order values must be real orders, or BlockLayout ignores them.
    for preset in ARRANGEMENT_PRESETS:
        assert preset.block_order in BLOCK_ORDERS


def test_arrangement_preset_lookup_round_trips_and_rejects_custom() -> None:
    # Every preset's own params resolve back to it (identity, since the lookup
    # returns the same frozen instance the UI stored in the combo)...
    for preset in ARRANGEMENT_PRESETS:
        assert arrangement_preset_for(*preset.params) is preset
    # ...and a combination no preset defines is a custom arrangement (None). 2×2
    # column *with* the 2D walk isn't the Mega Drive sprite preset (that's 1D).
    assert arrangement_preset_for(2, 2, "column", True) is None
    assert arrangement_preset_for(3, 1, "row", False) is None


def test_block_slots_reads_an_8x16_font_sheet_the_way_its_game_does() -> None:
    """The mapping a font of stacked glyphs needs, and where it comes from.

    A Link to the Past's dialogue font is 256 8x8 tiles 16 across, and a
    character is two of them: the text engine turns code ``c`` into
    ``top = ((c & $F0) << 1) | (c & $0F)`` and ``bottom = top + $10``. That is
    not affine in ``c``, so no base index expresses it — but it is exactly what
    "16 blocks per row, two tiles each, tops row before bottoms row" places, and
    a fontmap over such a font numbers **blocks** rather than tiles
    (``docs/design/fontmap-entry.md`` §4).

    Asserted against the game's own arithmetic rather than against a table, so
    what is being tested is the claim and not a transcription of the answer.
    """
    layout = BlockLayout(16, 1, 2, "row-interleave")
    for code in range(128):
        top = ((code & 0xF0) << 1) | (code & 0x0F)
        assert layout.block_slots(code) == [top, top + 16]
    # And the sheet holds 128 of them, not 256: half a glyph is not a glyph.
    assert layout.blocks(256) == 128
    # A short last block row still holds whole glyphs - all but the one whose
    # bottom tile is missing - and they count.
    assert layout.blocks(255) == 127
    assert BlockLayout(16, 1, 2, "row").blocks(34) == 17


def test_block_slots_follows_the_order_a_block_is_filled_in() -> None:
    """The same question of the other two orders, since it is the order that
    decides which tiles are in one block rather than where the block sits.

    Stacked (NES/GB 8x16) fills one block before starting the next, so a glyph
    is a tile and the one straight after it; row-major 2x2 takes the pair beside
    it and the pair below. Which is the whole reason the order has to be read
    rather than assumed: both store an 8x16 character as two tiles, and they
    disagree about which two.
    """
    assert BlockLayout(4, 1, 2, "row").block_slots(1) == [2, 3]
    assert BlockLayout(4, 2, 2, "row").block_slots(1) == [4, 5, 6, 7]
    assert BlockLayout(4, 2, 2, "column").block_slots(0) == [0, 2, 1, 3]
    # Plain 1x1 is one tile per block and the block number is the slot.
    assert BlockLayout(4).block_slots(3) == [3]


def test_a_code_below_a_glyph_fonts_base_names_no_tile() -> None:
    """A font holding ASCII from ``$20`` has a base of ``-$20``, so a control code
    in the stream lands before the first glyph. It has to draw blank and refuse a
    pen like any missing tile - not draw glyph 0, whose tiles an edit there
    would then overwrite - and keep a whole glyph's length, since the render
    lays each cell's run end to end."""
    from celpix.core.document import Document
    from celpix.core.tilemap import Cell
    from celpix.pipeline.pathway import PathwayConfig
    from celpix.plugins.base import FileRef

    cfg = PathwayConfig(source=FileRef(""), interpret_preset_id="", write_enabled=False)
    doc = Document(
        pixel_data=bytes(32 * 64),
        bytes_per_tile=32,
        tile_width=8,
        tile_height=8,
        palette=None,
        pixel_config=cfg,
        palette_config=cfg,
        cells=[Cell(index=0x0A)],
        glyph_layout=BlockLayout(16, 1, 2),
        tile_base_index=-0x20,
    )
    run = doc.cell_tile_indices(Cell(index=0x0A))
    assert len(run) == 2
    assert not any(0 <= index < doc.tile_count for index in run)
    assert doc.cell_tile_indices(Cell(index=0x20)) == [0, 1]  # the first glyph


def test_detect_row_stride_finds_the_width_and_not_a_multiple_of_it() -> None:
    # 52 is the case a power-of-two ladder never tries; 104 and 156 line the rows
    # up as well, two and three rows apart, and must not be taken for it.
    data = picture_rows(52, 60)
    assert detect_row_stride(data, list(range(8, 200))) == 52
    # Two bytes a pixel doubles the stride and nothing else.
    wide = bytes(b for px in data for b in (px, px ^ 0x5A))
    assert detect_row_stride(wide, list(range(16, 400, 2))) == 104
    # A sheet of identical frames repeats exactly a frame apart, which beats a
    # row apart; the row is still the answer.
    frames = picture_rows(52, 10) * 6
    assert detect_row_stride(frames, list(range(8, 1000))) == 52


def test_detect_row_stride_never_proposes_more_than_the_data_holds() -> None:
    # Three 52-byte rows: 104 would line up too, but two of its rows do not fit.
    data = picture_rows(52, 3)
    assert detect_row_stride(data, [52, 104, 156]) is None  # one candidate left
    assert detect_row_stride(data, [20, 52, 104, 156]) == 52


def test_detect_row_stride_declines_when_no_stride_stands_out() -> None:
    strides = list(range(8, 200))
    assert detect_row_stride(bytes(4096), strides) is None  # flat: all perfect
    noise = random.Random(0).randbytes(4096)
    assert detect_row_stride(noise, strides) is None
