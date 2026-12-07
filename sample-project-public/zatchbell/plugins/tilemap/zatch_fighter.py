"""Zatch Bell! Electric Arena's fighters: animation tables and the frames they step.

Every fighter is three parallel master-table rows (animation table, frame
table, palette pair; ``$0840CC44``, ``$0840CCAC``, ``$0840CD14``, 26 rows each)
pointing into one **bank** laid out as::

    art blocks      raw GBA 4bpp, one block per frame, back to back
    piece lists     8 bytes a piece, one list per frame
    frame table     80 bytes a frame
    palettes        2 x 16 BGR555 per fighter that uses the bank
    animations      12 bytes a step, zero-terminated
    pointer tables  117 animation pointers per fighter that uses the bank

**A frame record** (80 bytes, little-endian)::

    +0   pieces.l       how many OBJs the frame draws
    +4   list.l         ROM address of its piece list
    +8   art.l          ROM address of its art block
    +12  bytes.l        the block's size (tiles x 32)
    +16  32 x s16       boxes and anchor points; carried, not drawn

**A piece** is the console's own OBJ attribute pair plus a tile number::

    +0   attr0.w        Y in bits 0-7 (signed), shape in bits 14-15
    +2   attr1.w        X in bits 0-8 (signed), size in bits 14-15
    +4   tile.l         first tile, counted from the frame's own art block

Bits 8-13 of attr0 and 9-13 of attr1 are clear in all 26 fighters (no flips,
no affine, no mosaic), so a piece is a position, a shape and a tile. The art is
streamed: each frame's block is copied to the fighter's OBJ tiles when the
frame changes, which is why tile numbers restart at 0 in every frame. The art
blocks of a bank are contiguous and start the bank, so one raw slice holds
them all and a frame's tile base is ``(art - bank address) / 32``.

**An animation step** (12 bytes): ``frame.b duration.b`` then ten bytes the
drawing does not read (a per-step X nudge, flag bytes and a sound number).
``$0800581E`` copies byte 0 to the object's frame and byte 1 to its timer; a
record of twelve zero bytes ends the animation. What happens after the last
step is the fighter's state machine's business, not the data's, so sequences
here restart at step 0.

The entry is a fighter's **pointer table**: one cell per animation, so a save
writes 117 pointers back and nothing else. Frames, piece lists and steps are
read from the bank, bound as a region input with its ROM address. Every record
of the frame table is one frame of the entry, in table order, so a frame's
number here is the number the game's steps use.

celPix walks a multi-tile subsprite across a 16-tile-wide sheet; an OBJ in 1D
mapping takes consecutive tiles instead. Each OBJ is therefore read as one
subsprite per tile row (an ``across x 1`` strip, whose tiles are consecutive),
which draws the same pixels.
"""

from __future__ import annotations

from celpix.core.animation import Sequence, Step
from celpix.core.context import KEY_INPUTS, KEY_TILEMAP_ANIMATIONS, PipelineContext
from celpix.core.sprite import Frame, Subsprite
from celpix.core.tilemap import Cell
from celpix.plugins.base import InputKind, InputSpec
from celpix.plugins.formats import FormatInfo

FIGHTER_ID = "format.tilemap.zatch-fighter"
POINTER = 4
FRAME = 80
PIECE = 8
STEP = 12
TILE_BYTES = 32
MAX_STEPS = 256  # the longest real animation is far shorter; stops a bad pointer

# (attr0 shape, attr1 size) -> (tiles across, tiles down): the console's table.
OBJ_TILES = {
    (0, 0): (1, 1),
    (0, 1): (2, 2),
    (0, 2): (4, 4),
    (0, 3): (8, 8),
    (1, 0): (2, 1),
    (1, 1): (4, 1),
    (1, 2): (4, 2),
    (1, 3): (8, 4),
    (2, 0): (1, 2),
    (2, 1): (1, 4),
    (2, 2): (2, 4),
    (2, 3): (4, 8),
}


def _u16(data: bytes, at: int) -> int:
    return int.from_bytes(data[at : at + 2], "little")


def _u32(data: bytes, at: int) -> int:
    return int.from_bytes(data[at : at + 4], "little")


def frame_record(bank: bytes, address: int, at: int) -> tuple[int, int, int, int]:
    """Frame record at bank offset ``at``: ``(pieces, list, art, bytes)``.

    ``list`` and ``art`` come back as bank offsets.
    """
    return (
        _u32(bank, at),
        _u32(bank, at + 4) - address,
        _u32(bank, at + 8) - address,
        _u32(bank, at + 12),
    )


def pieces(bank: bytes, at: int, count: int) -> list[tuple[int, int, int, int, int]]:
    """``(x, y, across, down, tile)`` for each of ``count`` pieces at ``at``."""
    out = []
    for p in range(at, at + count * PIECE, PIECE):
        attr0, attr1, tile = _u16(bank, p), _u16(bank, p + 2), _u32(bank, p + 4)
        across, down = OBJ_TILES.get((attr0 >> 14, attr1 >> 14), (1, 1))
        y = attr0 & 0xFF
        x = attr1 & 0x1FF
        out.append(
            (x - 0x200 if x >= 0x100 else x, y - 0x100 if y >= 0x80 else y)
            + (across, down, tile)
        )
    return out


def read_frames(bank: bytes, address: int, table: int, count: int) -> list[Frame]:
    """Every record of the frame table, in table order.

    A record that points outside the bank is an empty frame rather than a
    missing one, so the frames after it keep the numbers the steps use.
    """
    frames: list[Frame] = []
    for at in range(table - address, table - address + count * FRAME, FRAME):
        if not 0 <= at <= len(bank) - FRAME:
            frames.append(())
            continue
        n, plist, art, _size = frame_record(bank, address, at)
        if (
            n > 128
            or art < 0
            or art % TILE_BYTES
            or not 0 <= plist <= len(bank) - n * PIECE
        ):
            frames.append(())
            continue
        base = art // TILE_BYTES
        frames.append(
            tuple(
                Subsprite(
                    x=x, y=y + 8 * row, index=base + tile + row * across, across=across
                )
                for x, y, across, down, tile in pieces(bank, plist, n)
                for row in range(down)
            )
        )
    return frames


def read_steps(bank: bytes, at: int) -> list[tuple[int, int]]:
    """``(frame, duration)`` for the animation at bank offset ``at``."""
    steps = []
    while 0 <= at <= len(bank) - STEP and len(steps) < MAX_STEPS:
        frame, duration = bank[at], bank[at + 1]
        if not duration:
            break
        steps.append((frame, duration))
        at += STEP
    return steps


def read_sequences(data: bytes, bank: bytes, address: int) -> tuple[Sequence, ...]:
    """One sequence per pointer of the table, empty where a pointer is not one."""
    return tuple(
        Sequence(
            tuple(
                Step(duration=duration, frame=frame)
                for frame, duration in read_steps(bank, _u32(data, at) - address)
            )
        )
        for at in range(0, len(data) - POINTER + 1, POINTER)
    )


class ZatchFighter:
    """A fighter's animation pointer table; frames and steps from its bank."""

    info = FormatInfo(
        id=FIGHTER_ID,
        name="Zatch Bell fighter (animation table + sprite bank)",
        category="Nintendo",
        declares={
            "layout": "sprite",
            "palette_row_base": 0,
            "subsprite_size": "stated",
        },
        inputs=(
            InputSpec(
                "bank",
                "Sprite bank",
                InputKind.REGION,
                tooltip=(
                    "The ROM range holding this fighter's art blocks,\n"
                    "piece lists, frame table and animation steps."
                ),
            ),
            InputSpec(
                "address",
                "Bank address",
                InputKind.INTEGER,
                unit="byte",
                tooltip=(
                    "The ROM address of the bank's first byte: its\n"
                    "pointers are absolute, the region is not."
                ),
            ),
            InputSpec(
                "frames",
                "Frame table address",
                InputKind.INTEGER,
                unit="byte",
                tooltip="The ROM address of the 80-byte frame records.",
            ),
            InputSpec(
                "count",
                "Frame count",
                InputKind.INTEGER,
                unit="frame",
                maximum=256,
                tooltip=(
                    "How many records the frame table holds.\n"
                    "A step names a frame in one byte."
                ),
            ),
        ),
    )

    def bytes_per_cell(self) -> int:
        return POINTER

    def cell_tiles(self) -> tuple[int, int]:
        return (1, 1)

    @staticmethod
    def _bound(ctx: PipelineContext) -> tuple[bytes, int, int, int] | None:
        inputs = ctx.get(KEY_INPUTS) or {}
        if not all(k in inputs for k in ("bank", "address", "frames", "count")):
            return None
        return (
            inputs["bank"],
            int(inputs["address"]),
            int(inputs["frames"]),
            int(inputs["count"]),
        )

    def decode(self, data: bytes, ctx: PipelineContext) -> list[Cell]:
        bound = self._bound(ctx)
        if bound:
            ctx.set(KEY_TILEMAP_ANIMATIONS, read_sequences(data, bound[0], bound[1]))
        return [
            Cell(index=0, flags=_u32(data, at))
            for at in range(0, len(data) - POINTER + 1, POINTER)
        ]

    def encode(self, cells: list[Cell], ctx: PipelineContext) -> bytes:
        return b"".join(
            (c.flags & 0xFFFF_FFFF).to_bytes(POINTER, "little") for c in cells
        )

    def frames(self, cells: list[Cell], ctx: PipelineContext) -> list[Frame]:
        bound = self._bound(ctx)
        if not bound:
            return []
        bank, address, table, count = bound
        return read_frames(bank, address, table, count)


def register(registry):  # noqa: ANN001, ANN201 - the discovery registrar
    registry.register_format(ZatchFighter())
