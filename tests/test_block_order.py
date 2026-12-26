"""The block-order reshape: textures stored in blocks, rows or Morton inside."""

from __future__ import annotations

import pytest

from celpix.core.context import PipelineContext
from celpix.core.errors import Stage
from celpix.plugins.block_order import (
    BLOCK_ORDER_ENGINE,
    BlockOrderReshape,
    block_order_from_spec,
)
from celpix.plugins.registry import default_registry

# Stored index of each pixel of a 4x4 Morton block, x taking bit 0.
_MORTON_4X4 = [0, 1, 4, 5, 2, 3, 6, 7, 8, 9, 12, 13, 10, 11, 14, 15]
# An 8x8 one: what x adds and what y adds, as the 3DS's tables are published.
_X8 = [0x00, 0x01, 0x04, 0x05, 0x10, 0x11, 0x14, 0x15]
_Y8 = [0x00, 0x02, 0x08, 0x0A, 0x20, 0x22, 0x28, 0x2A]

# preset -> (pixel bits, block, Morton inside)
_SHIPPED = {
    "psp-swizzle-4bpp": (4, (32, 8), False),
    "psp-swizzle-8bpp": (8, (16, 8), False),
    "psp-swizzle-16bpp": (16, (8, 8), False),
    "psp-swizzle-32bpp": (32, (4, 8), False),
    "3ds-tiled-4bpp": (4, (8, 8), True),
    "3ds-tiled-8bpp": (8, (8, 8), True),
    "3ds-tiled-16bpp": (16, (8, 8), True),
    "3ds-tiled-24bpp": (24, (8, 8), True),
    "3ds-tiled-32bpp": (32, (8, 8), True),
    "gc-blocks-4bpp": (4, (8, 8), False),
    "gc-blocks-8bpp": (8, (8, 4), False),
    "gc-blocks-16bpp": (16, (4, 4), False),
    "morton-8bpp": (8, None, True),
    "morton-16bpp": (16, None, True),
    "morton-32bpp": (32, None, True),
}


def _plugin(**params) -> BlockOrderReshape:
    return block_order_from_spec(
        {
            "id": "reshape.test-blocks",
            "name": "Test",
            "engine_id": BLOCK_ORDER_ENGINE,
            "params": params,
        }
    )


def _reshape(plugin: BlockOrderReshape, data: bytes) -> bytes:
    return plugin.reshape(data, PipelineContext())


def _transposed(order: list[int], side: int) -> list[int]:
    return [order[x * side + y] for y in range(side) for x in range(side)]


def test_morton_order_and_which_axis_leads() -> None:
    """Storing 0, 1, 2, … makes the reshaped bytes the stored index of each pixel."""
    eight = [x + y for y in _Y8 for x in _X8]
    for side, order in ((4, _MORTON_4X4), (8, eight)):
        stored = bytes(range(side * side))
        x_first = _plugin(pixel_bits=8, inner="morton")
        y_first = _plugin(pixel_bits=8, inner="morton", morton_first="y")
        assert list(_reshape(x_first, stored)) == order
        assert list(_reshape(y_first, stored)) == _transposed(order, side)


def test_row_blocks_follow_each_other_across() -> None:
    """Two PSP blocks: 16 bytes by 8 rows each, the second to the right."""
    stored = bytes(range(256))
    rows = _reshape(
        _plugin(pixel_bits=8, width=32, block_width=16, block_height=8, inner="rows"),
        stored,
    )
    for y in range(8):
        left = stored[y * 16 : y * 16 + 16]
        assert rows[y * 32 : y * 32 + 32] == left + stored[128 + y * 16 :][:16]


@pytest.mark.parametrize(
    ("width", "expected"),
    [
        # 2x4 and 4x2: two 2x2 squares, along whichever side is longer.
        (2, [0, 1, 2, 3, 4, 5, 6, 7]),
        (4, [0, 1, 4, 5, 2, 3, 6, 7]),
    ],
)
def test_rectangular_morton_is_squares_along_the_long_side(width, expected) -> None:
    """The same order whether it is the whole texture or one non-square block."""
    stored = bytes(range(8))
    whole = _plugin(pixel_bits=8, width=width, inner="morton")
    block = _plugin(
        pixel_bits=8,
        width=width,
        block_width=width,
        block_height=8 // width,
        inner="morton",
    )
    assert list(_reshape(whole, stored)) == expected
    assert list(_reshape(block, stored)) == expected


def test_4bpp_moves_nibbles_in_the_stated_order() -> None:
    """A 4x4 Morton texture whose stored pixels are 0..F, packed each way."""
    rows = [_MORTON_4X4[i : i + 2] for i in range(0, 16, 2)]
    low = _plugin(pixel_bits=4, inner="morton", first_nibble="low")
    stored = bytes(i | (i + 1) << 4 for i in range(0, 16, 2))
    assert _reshape(low, stored) == bytes(a | b << 4 for a, b in rows)
    high = _plugin(pixel_bits=4, inner="morton", first_nibble="high")
    stored = bytes(i << 4 | (i + 1) for i in range(0, 16, 2))
    assert _reshape(high, stored) == bytes(a << 4 | b for a, b in rows)


def test_a_wide_pixel_moves_whole() -> None:
    stored = b"".join(bytes([i, 0x40 + i, 0x80 + i]) for i in range(16))
    expected = b"".join(bytes([i, 0x40 + i, 0x80 + i]) for i in _MORTON_4X4)
    assert _reshape(_plugin(pixel_bits=24, inner="morton"), stored) == expected


def test_shipped_presets_build_their_layouts_and_round_trip() -> None:
    reg = default_registry()
    for name, (bits, block, morton) in _SHIPPED.items():
        plugin = reg.plugin(Stage.RESHAPE, f"reshape.{name}")
        assert isinstance(plugin, BlockOrderReshape)
        assert (plugin.pixel_bits, plugin.block, plugin.morton) == (bits, block, morton)
        assert plugin.width is None and plugin.x_first
        assert plugin.low_nibble_first == (name != "gc-blocks-4bpp")
        data = bytes((i * 13 + i // 256) & 0xFF for i in range(64 * 64 * bits // 8))
        shaped = _reshape(plugin, data)
        assert shaped != data
        assert plugin.unshape(shaped, PipelineContext()) == data
    built = {
        p.info.id.removeprefix("reshape.")
        for p in reg.plugins(Stage.RESHAPE)
        if isinstance(p, BlockOrderReshape)
    }
    assert built == set(_SHIPPED)


@pytest.mark.parametrize(
    ("params", "length", "message"),
    [
        # 32x64: whole blocks, but nothing says which way round it is.
        ({"block_width": 8, "block_height": 8}, 2048, "not a square.*params.width"),
        ({"block_width": 8, "block_height": 8}, 144, "12x12.*blocks of 8x8"),
        ({"width": 32, "block_width": 8, "block_height": 8}, 100, "32 pixels wide"),
        ({"pixel_bits": 24}, 100, "whole number of 24-bit"),
        ({}, 0, "0 bytes"),
        ({}, 144, "12x12.*power of two"),
        ({"width": 8}, 96, "8x12.*multiple"),
    ],
)
def test_a_region_that_is_not_the_texture_is_refused(params, length, message) -> None:
    plugin = _plugin(**{"pixel_bits": 8, "inner": "morton"} | params)
    with pytest.raises(ValueError, match=message):
        _reshape(plugin, bytes(length))


@pytest.mark.parametrize(
    ("params", "message"),
    [
        ({"inner": "morton"}, "pixel_bits"),
        ({"pixel_bits": 8}, "inner"),
        ({"pixel_bits": 12, "inner": "morton"}, "pixel_bits"),
        ({"pixel_bits": 8, "inner": "rows"}, "needs block_width"),
        ({"pixel_bits": 8, "inner": "rows", "block_width": 8}, "block_height is req"),
        (
            {"pixel_bits": 8, "inner": "morton", "block_width": 12, "block_height": 8},
            "powers of two",
        ),
        (
            {
                "pixel_bits": 8,
                "inner": "rows",
                "width": 100,
                "block_width": 16,
                "block_height": 8,
            },
            "not a multiple of block_width",
        ),
        ({"pixel_bits": 8, "inner": "morton", "height": 8}, "params.height"),
    ],
)
def test_a_preset_that_cannot_mean_anything_is_refused(params, message) -> None:
    with pytest.raises(ValueError, match=message):
        _plugin(**params)
