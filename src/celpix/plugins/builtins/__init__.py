"""Built-in plugin registration.

Every built-in behaviour is a plugin on the same API third parties use
(``docs/design/overview.md`` §3). :func:`register_builtins` wires the stage
engines into a registry and loads every shipped preset from the TOML under
``resources/data/presets/``. Those use the same schema and
folder-gives-the-stage layout as user-dropped presets
(:mod:`celpix.plugins.discovery`); they simply ship inside the package.
"""

from __future__ import annotations

from functools import lru_cache
from typing import TYPE_CHECKING

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # pragma: no cover - exercised only on 3.9/3.10
    import tomli as tomllib

from celpix import resources
from celpix.core.errors import Stage
from celpix.plugins.block_order import BlockOrderReshape
from celpix.plugins.discovery import (
    PRESET_FOLDER_STAGE,
    RESHAPE_ENGINES,
    preset_from_toml,
)
from celpix.plugins.formats import adapt_format
from celpix.plugins.gs_swizzle import GsSwizzleReshape
from celpix.plugins.split_parts import SplitPartsReshape

from .aplib import AplibCompression
from .bluesky_lz import BlueSkyLzCompression
from .byte_swap import ByteSwapReshape
from .capcom_mask8 import CapcomMask8Compression
from .color_codec import ColorCodec
from .comper import (
    ComperCompression,
    ComperModuledCompression,
    ComperXCompression,
    ComperXModuledCompression,
)
from .containers import (
    CopierHeaderContainer,
    INesContainer,
    SmdContainer,
    SnesInterleavedContainer,
)
from .d88 import D88Container
from .direct_color_codec import DirectColorCodec
from .enigma import EnigmaCompression
from .gb_rom import GbRomContainer
from .gba_diff import GbaDiff8Compression, GbaDiff16Compression
from .gba_huffman import GbaHuffmanCompression
from .gba_lz77 import GbaLz77Compression
from .gba_rle import GbaRleCompression
from .gbdk_lz import GbdkLzCompression
from .gbdk_rle import GbdkRleCompression
from .indexed_codec import IndexedColorCodec
from .indirect_record import IndirectRecordCodec
from .koei_lz import KoeiLzCompression
from .konami_lz import KonamiLz1kCompression, KonamiLz4kCompression
from .konami_rle import KonamiFdsRle, KonamiNesRle
from .kosinski import KosinskiCompression, KosinskiModuledCompression
from .kosinski_plus import KosinskiPlusCompression, KosinskiPlusModuledCompression
from .linear_codec import PackedStraddlingCodec
from .lz4w import Lz4wCompression
from .lz16 import Lz16Compression, Lz16ImprovedCompression
from .lz_command import Lz1, Lz1Improved, Lz2, Lz2Improved
from .lzkn1 import Lzkn1Compression, Lzkn1ModuledCompression
from .lzss_ring import LzssRingCompression
from .lzw import LzwCompression
from .m7_vram import M7VramReshape
from .md_rom import MdRomContainer
from .md_sprite import MdSpriteCodec
from .n64_rom import N64RomContainer
from .namco_lz import NamcoLzCompression, StrikeLzCompression
from .nemesis import NemesisCompression
from .nes_nametable import NesNametableFormat
from .nes_ppu_list import NesPpuListCompression
from .nibble_planar_codec import NibblePlanarCodec
from .object_codec import ObjectCodec, ObzCodec, SprCodec
from .packbits import PackBitsCompression
from .packed_codec import PackedCodec
from .palette_swatch import PaletteSwatchCodec
from .passthrough import PassthroughCompression, PassthroughReshape
from .phantasy_star_rle import PhantasyStarRleCompression
from .planar_codec import PlanarCodec
from .prs import PrsCompression
from .pvr import PvrCompression
from .raw_file import RawFileContainer
from .riff_palette import RiffPaletteContainer
from .rnc import Rnc1Compression, Rnc2Compression
from .running_sum import RunningSumReshape
from .saxman import SaxmanCompression
from .scgcad import (
    CgxContainer,
    ColContainer,
    MapContainer,
    ObjContainer,
    ObzContainer,
    PnlContainer,
    ScrContainer,
    StdContainer,
)
from .sega_mask32 import SegaMask32Compression
from .slz import Slz16Compression, Slz24Compression
from .sms_rom import SmsRomContainer
from .snes_rle import Rle1Compression, Rle2Compression
from .snes_rom import SnesRomContainer
from .sonic2_tiles import Sonic2TilesCompression
from .sprite_record import SpriteRecordCodec
from .sprite_table import SpriteTableCodec
from .tilemap_codec import TilemapCodec
from .tim import TimClutContainer, TimContainer
from .tpl_palette import TplPaletteContainer
from .ys_spr import SprContainer
from .zlib_stream import ZlibCompression
from .zx0 import Zx0Compression

if TYPE_CHECKING:
    from celpix.plugins.base import Preset, ReshapePlugin
    from celpix.plugins.registry import Registry


def register_builtins(reg: Registry) -> None:
    for plugin in (
        RawFileContainer(),
        CopierHeaderContainer(),
        SnesRomContainer(),
        INesContainer(),
        SmdContainer(),
        SnesInterleavedContainer(),
        GbRomContainer(),
        SmsRomContainer(),
        MdRomContainer(),
        N64RomContainer(),
        D88Container(),
        ScrContainer(),
        PnlContainer(),
        MapContainer(),
        ObjContainer(),
        ObzContainer(),
        StdContainer(),
        SprContainer(),
        CgxContainer(),
        ColContainer(),
        TimContainer(),
        TimClutContainer(),
        TplPaletteContainer(),
        RiffPaletteContainer(),
        PassthroughReshape(),
        M7VramReshape(),
        ByteSwapReshape(),
        RunningSumReshape(),
        PassthroughCompression(),
        KonamiNesRle(),
        KonamiFdsRle(),
        NesPpuListCompression(),
        KonamiLz1kCompression(),
        KonamiLz4kCompression(),
        Rle1Compression(),
        Rle2Compression(),
        Lz1(),
        Lz1Improved(),
        Lz2(),
        Lz2Improved(),
        Lz16Compression(),
        Lz16ImprovedCompression(),
        KoeiLzCompression(),
        LzssRingCompression(),
        LzwCompression(),
        GbaLz77Compression(),
        GbaRleCompression(),
        GbaHuffmanCompression(),
        GbaDiff8Compression(),
        GbaDiff16Compression(),
        NemesisCompression(),
        EnigmaCompression(),
        KosinskiCompression(),
        KosinskiModuledCompression(),
        KosinskiPlusCompression(),
        KosinskiPlusModuledCompression(),
        SaxmanCompression(),
        Lzkn1Compression(),
        Lzkn1ModuledCompression(),
        ComperCompression(),
        ComperModuledCompression(),
        ComperXCompression(),
        ComperXModuledCompression(),
        Slz16Compression(),
        Slz24Compression(),
        NamcoLzCompression(),
        StrikeLzCompression(),
        BlueSkyLzCompression(),
        Rnc1Compression(),
        Rnc2Compression(),
        PrsCompression(),
        AplibCompression(),
        Lz4wCompression(),
        GbdkLzCompression(),
        GbdkRleCompression(),
        Zx0Compression(),
        PvrCompression(),
        PackBitsCompression(),
        ZlibCompression(),
        PhantasyStarRleCompression(),
        CapcomMask8Compression(),
        SegaMask32Compression(),
        Sonic2TilesCompression(),
        PlanarCodec(),
        PackedCodec(),
        NibblePlanarCodec(),
        PackedStraddlingCodec(),
        DirectColorCodec(),
        # Handed the registry: it lends a *color* format a tile shape, so it
        # resolves that format's engine the way the palette pathway would.
        PaletteSwatchCodec(reg),
        ColorCodec(),
        IndexedColorCodec(),
        TilemapCodec(),
        MdSpriteCodec(),
        SpriteRecordCodec(),
        SpriteTableCodec(),
        IndirectRecordCodec(),
    ):
        reg.register(plugin)

    # The shipped **code formats**: a bespoke implementation of one codec rather
    # than a parameterised engine, so there is no preset to author beside it and
    # no example TOML that could teach anything (`plugins/formats.py`). What the
    # host has to be told rides in the format's own `declares`. Registered as the
    # engine-plus-preset pair `adapt_format` builds, which is the same pair a
    # user's `register_format` call produces from a plugin folder.
    for fmt, stage in (
        (NesNametableFormat(), Stage.INTERPRET_TILEMAP),
        (ObjectCodec(), Stage.INTERPRET_TILEMAP),
        (ObzCodec(), Stage.INTERPRET_TILEMAP),
        (SprCodec(), Stage.INTERPRET_TILEMAP),
    ):
        engine, preset = adapt_format(fmt, stage)
        reg.register(engine)
        reg.register_preset(preset)

    for preset in _shipped_presets():
        reg.register_preset(preset)
    for plugin in _shipped_reshape_plugins():
        reg.register(plugin)


@lru_cache(maxsize=8)
def _read_preset_dir(subdir: str) -> tuple[str, ...]:
    """Every ``.toml`` under ``data/presets/<subdir>``, in name order.

    Cached because this is *read-only package data*: the shipped tree cannot
    change while the app runs, yet on a Windows drive mounted into WSL these reads
    cost ~0.35 s a pass, and a registry is built for every window, every plugin
    refresh and every test. Name order keeps the registered order stable
    regardless of how the filesystem iterates.
    """
    node = resources.resource("data", "presets", subdir)
    named = sorted(
        (entry.name, entry.read_text(encoding="utf-8"))
        for entry in node.iterdir()
        if entry.name.endswith(".toml")
    )
    return tuple(text for _, text in named)


@lru_cache(maxsize=1)
def _shipped_presets() -> tuple[Preset, ...]:
    """Every shipped pixel/palette preset, parsed once per process.

    The parse is cached as well as the read, being almost all of what building a
    registry costs. Sharing the objects across registries is safe:
    :class:`~celpix.plugins.base.Preset` is frozen and nothing mutates a preset's
    ``params`` in place — the pipeline derives a new dict when it needs different
    values.
    """
    # The shipped tree mirrors the user plugin layout: the folder name gives the
    # stage (the shared PRESET_FOLDER_STAGE map), so preset TOMLs carry none.
    return tuple(
        preset_from_toml(text, stage)
        for subdir, stage in PRESET_FOLDER_STAGE.items()
        for text in _read_preset_dir(subdir)
    )


def _shipped_reshape_plugins() -> list[ReshapePlugin]:
    """The shipped ``reshape/*.toml`` tables, adapted into reshape plugins.

    A reshape preset becomes a *plugin* rather than a ``Preset``: its engine_id
    discriminates which adapter builds it instead of naming an engine to resolve
    at decode time, exactly as for user-dropped ones
    (:func:`~celpix.plugins.discovery._load_reshape_preset`). Built per registry
    rather than cached, since only the file read is expensive and
    :func:`_read_preset_dir` already caches that.
    """
    plugins = [
        RESHAPE_ENGINES[spec["engine_id"]](spec)
        for spec in (tomllib.loads(text) for text in _read_preset_dir("reshape"))
    ]
    return sorted(plugins, key=_picker_order)


def _picker_order(plugin: ReshapePlugin) -> tuple:
    """Where a shipped reshape sits in its picker category.

    The picker keeps registration order inside a category rather than sorting
    by name (:func:`~celpix.ui.searchable_combo.info_rows`), and file-name order
    is not a reading order for the joins: ``-`` sorts before ``.``, so
    ``split-words-2x2-clockwise.toml`` comes ahead of ``split-words-2x2.toml``.
    The joins are ordered by what they join instead - one table before several,
    bytes before words, fewer parts first, the plain corner order before the
    clockwise one - and every other table keeps its file order ahead of them.
    The PS2 swizzles go by depth, then width as a number: in file order
    ``w1024`` would sort ahead of ``w128``. The block-stored textures go by
    layout, then depth as a number, for the same reason.
    """
    if isinstance(plugin, GsSwizzleReshape):
        return 1, plugin.bpp, plugin.width
    if isinstance(plugin, BlockOrderReshape):
        return 3, plugin.info.id.rsplit("-", 1)[0], plugin.pixel_bits
    if not isinstance(plugin, SplitPartsReshape):
        return (0,)
    return 2, plugin.groups, plugin.unit, plugin.parts, plugin.clockwise
