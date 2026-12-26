"""Textures stored block by block — ``reshape.block-order``.

GPUs from the PSP and GameCube on read textures in small blocks rather than in
rows, so that neighboring pixels sit close in memory, and games ship them that
way. Read as rows, such a texture draws as its blocks smeared into strips. This
engine puts the pixels back in rows, and ``unshape`` puts them back in blocks.

The region is one whole texture. In the file it is a sequence of blocks laid left
to right, top to bottom, and inside a block the pixels run row by row or in
**Morton order** (Z-order): the bits of x and y taken in turn, ``… y1 x1 y0 x0``.
A preset supplies the numbers:

```toml
id = "reshape.psp-swizzle-8bpp-w256"
name = "PSP swizzle (8bpp, 256 wide)"
engine_id = "reshape.block-order"

[params]
pixel_bits = 8
width = 256
block_width = 16
block_height = 8
inner = "rows"
```

**A non-square Morton block** interleaves as many bits as its shorter side has;
the longer side's remaining high bits follow above them. In other words it is
squares of the shorter side, one after another along the longer one.

**With no block size** the whole texture is Morton ordered on that same rule.

**The width may be left out**, which reads the region as a square texture. A
reshape has no per-entry inputs, and a region's length alone gives a square
texture its shape, so one preset per depth serves every square size. A length
that is not a square is refused: guessing a shape would draw a plausible scramble
and never say why.

A pixel of 8 bits or more moves whole, its byte order untouched; the pixel codec
reads that afterward. Two 4bpp pixels share a byte and may part company, so there
``first_nibble`` says which half is the earlier pixel, stored and in rows alike.

The layouts per console are in
``docs/graphics-formats-reference/texture-block-orders.md``. Qt-free.
"""

from __future__ import annotations

from array import array
from functools import lru_cache
from math import isqrt

from celpix.core.context import PipelineContext
from celpix.core.errors import Stage
from celpix.plugins._byteops import or_bytes
from celpix.plugins._params import adapter_spec, integer, one_of
from celpix.plugins._texel_order import block_order
from celpix.plugins.base import reshape_info

BLOCK_ORDER_ENGINE = "reshape.block-order"

# Wider than any texture the hardware here samples; it bounds a typo.
MAX_SIDE = 8192

_LOW_NIBBLE = bytes(b & 0xF for b in range(256))
_HIGH_NIBBLE = bytes(b >> 4 for b in range(256))
_TO_HIGH_NIBBLE = bytes((b & 0xF) << 4 for b in range(256))


def _is_power_of_two(value: int) -> bool:
    return value & (value - 1) == 0


@lru_cache(maxsize=8)
def _orders(
    width: int, height: int, block: tuple[int, int], morton: bool, x_first: bool
) -> tuple[array[int], array[int]]:
    """``(stored position per pixel, pixel per stored position)`` of one shape.

    Cached because a texture's map is the same on every load and costs a pass
    over every pixel to build.
    """
    order = block_order(width, height, *block, morton=morton, x_first=x_first)
    inverse = array("I", bytes(order.itemsize * len(order)))
    for pixel, stored in enumerate(order):
        inverse[stored] = pixel
    return order, inverse


class BlockOrderReshape:
    """A texture stored in blocks, as one preset describes it.

    ``width`` None means a square texture sized by the region; ``block`` None
    means the whole texture is Morton ordered.
    """

    def __init__(
        self,
        pixel_bits: int,
        *,
        width: int | None = None,
        block: tuple[int, int] | None = None,
        morton: bool = False,
        x_first: bool = True,
        low_nibble_first: bool = True,
        plugin_id: str = BLOCK_ORDER_ENGINE,
        name: str = "Block order",
        category: str = "",
    ) -> None:
        self.pixel_bits = pixel_bits
        self.width = width
        self.block = block
        self.morton = morton
        self.x_first = x_first
        self.low_nibble_first = low_nibble_first
        self.info = reshape_info(plugin_id, name, category)

    def _shape(self, length: int) -> tuple[int, int]:
        """The texture's width and height in pixels, from the region's length."""
        pixels, spare = divmod(length * 8, self.pixel_bits)
        if spare or not pixels:
            raise ValueError(
                f"{length} bytes is not a whole number of {self.pixel_bits}-bit "
                "pixels: slice exactly the texture's pixels"
            )
        if self.width is None:
            side = isqrt(pixels)
            if side * side != pixels:
                raise ValueError(
                    f"{length} bytes is {pixels} pixels at {self.pixel_bits}bpp, "
                    "which is not a square texture: slice exactly the texture's "
                    "pixels, or for a texture that is not square use a preset "
                    "that states params.width (copy reshape/_block-order.toml)"
                )
            return side, side
        if pixels % self.width:
            raise ValueError(
                f"{length} bytes is {pixels} pixels at {self.pixel_bits}bpp, "
                f"which is not whole rows of a texture {self.width} pixels wide: "
                "slice exactly the texture's pixels"
            )
        return self.width, pixels // self.width

    def _block_for(self, width: int, height: int) -> tuple[int, int]:
        """The block size to use on a texture of this shape, or a refusal."""
        if self.block is None:
            side = min(width, height)
            if not _is_power_of_two(side) or max(width, height) % side:
                raise ValueError(
                    f"a {width}x{height} texture cannot be Morton ordered whole: "
                    "its shorter side must be a power of two and its longer side "
                    "a multiple of that"
                )
            return side, side
        block_width, block_height = self.block
        if width % block_width or height % block_height:
            raise ValueError(
                f"a {width}x{height} texture is not whole blocks of "
                f"{block_width}x{block_height} pixels: slice exactly the "
                "texture's pixels, with any padding it is stored with"
            )
        return self.block

    def _apply(self, data: bytes, forward: bool) -> bytes:
        width, height = self._shape(len(data))
        block = self._block_for(width, height)
        order, inverse = _orders(width, height, block, self.morton, self.x_first)
        moves = order if forward else inverse
        if self.pixel_bits == 4:
            return self._apply_nibbles(data, moves)
        # One pass per byte of the pixel, each over that byte of every pixel, so
        # a 24-bit pixel needs no more than a 16-bit one does.
        unit = self.pixel_bits // 8
        out = bytearray(len(data))
        for lane in range(unit):
            source = data[lane::unit]
            out[lane::unit] = bytes([source[at] for at in moves])
        return bytes(out)

    def _apply_nibbles(self, data: bytes, moves: array[int]) -> bytes:
        first, second = _LOW_NIBBLE, _HIGH_NIBBLE
        if not self.low_nibble_first:
            first, second = second, first
        pixels = bytearray(len(data) * 2)
        pixels[0::2] = data.translate(first)
        pixels[1::2] = data.translate(second)
        moved = bytes([pixels[at] for at in moves])
        low, high = moved[0::2], moved[1::2]
        if not self.low_nibble_first:
            low, high = high, low
        return or_bytes(low, high.translate(_TO_HIGH_NIBBLE))

    def reshape(self, data: bytes, ctx: PipelineContext) -> bytes:
        return self._apply(data, forward=True)

    def unshape(self, data: bytes, ctx: PipelineContext) -> bytes:
        return self._apply(data, forward=False)


def block_order_from_spec(spec: dict) -> BlockOrderReshape:
    """Build the plugin a parsed ``reshape.block-order`` preset spec describes."""
    plugin_id, name, category, params = adapter_spec(
        spec,
        engine_id=BLOCK_ORDER_ENGINE,
        stage=Stage.RESHAPE,
        known=(
            "pixel_bits",
            "width",
            "block_width",
            "block_height",
            "inner",
            "morton_first",
            "first_nibble",
        ),
    )
    pixel_bits = one_of(params, "pixel_bits", (4, 8, 16, 24, 32), None)
    morton = one_of(params, "inner", ("rows", "morton"), None) == "morton"
    x_first = one_of(params, "morton_first", ("x", "y"), "x") == "x"
    low_first = one_of(params, "first_nibble", ("low", "high"), "low") == "low"
    width = None
    if "width" in params:
        width = integer(params, "width", low=1, high=MAX_SIDE)
    block = None
    if "block_width" in params or "block_height" in params:
        # Each is required once the other is given, which integer() reports.
        block = (
            integer(params, "block_width", low=1, high=MAX_SIDE),
            integer(params, "block_height", low=1, high=MAX_SIDE),
        )
        if morton and not all(map(_is_power_of_two, block)):
            raise ValueError(
                "a Morton block's sides must be powers of two, got "
                f"{block[0]}x{block[1]}"
            )
        if width is not None and width % block[0]:
            raise ValueError(
                f"width {width} is not a multiple of block_width {block[0]}"
            )
    elif not morton:
        raise ValueError(
            'inner = "rows" needs block_width and block_height: rows inside one '
            "block the size of the texture is the order it already has"
        )
    return BlockOrderReshape(
        pixel_bits,
        width=width,
        block=block,
        morton=morton,
        x_first=x_first,
        low_nibble_first=low_first,
        plugin_id=plugin_id,
        name=name,
        category=category,
    )
