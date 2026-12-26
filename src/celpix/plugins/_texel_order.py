"""Where a block-stored texture keeps each pixel — rows of blocks, Morton or not.

A leaf module for the reason :mod:`celpix.plugins._byteops` is one: the
block-order reshape (:mod:`celpix.plugins.block_order`) and the PowerVR texture
plugin (:mod:`celpix.plugins.builtins.pvr`) both want this map, and the first
cannot import from ``builtins/`` without a cycle. Qt-free.
"""

from __future__ import annotations

from array import array


def _axis_offsets(size: int, side: int, shift: int) -> list[int]:
    """What each coordinate along one axis of a Morton block adds to the index.

    Bit *k* of the coordinate goes to bit ``2k + shift``, for as many bits as the
    block's shorter side ``side`` has. Bits above those, which only the longer
    axis has, count whole ``side`` x ``side`` squares.
    """
    bits = side.bit_length() - 1
    return [
        (at // side) * side * side
        + sum(((at >> bit) & 1) << (2 * bit + shift) for bit in range(bits))
        for at in range(size)
    ]


def block_order(
    width: int,
    height: int,
    block_width: int,
    block_height: int,
    *,
    morton: bool,
    x_first: bool = True,
) -> array[int]:
    """``order[y * width + x]``: the stored position of pixel (x, y).

    Blocks follow each other left to right, top to bottom. Inside one, pixels run
    row by row, or in Morton order with ``x_first`` giving x bit 0 of the index.
    The texture must be whole blocks, and a Morton block's sides powers of two:
    both are the caller's to check, since only it can say what the numbers were.
    """
    if morton:
        side = min(block_width, block_height)
        in_x = _axis_offsets(block_width, side, 0 if x_first else 1)
        in_y = _axis_offsets(block_height, side, 1 if x_first else 0)
    else:
        in_x = list(range(block_width))
        in_y = [y * block_width for y in range(block_height)]
    # Every layout here is separable: x and y each add their own share, so a map
    # of a million pixels costs one addition a pixel.
    block = block_width * block_height
    across = [x // block_width * block + in_x[x % block_width] for x in range(width)]
    order = array("I")
    for y in range(height):
        down = y // block_height * width * block_height + in_y[y % block_height]
        order.extend([down + x for x in across])
    return order
