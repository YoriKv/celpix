"""Windows palette files (``.pal``) — a RIFF container around R, G, B, flags.

The layout is a RIFF file of form ``PAL `` whose ``data`` chunk is a Windows
logical palette::

    0x00  4  "RIFF"
    0x04  4  u32 LE  size of everything after this field
    0x08  4  "PAL "
    0x0C  4  "data"
    0x10  4  u32 LE  chunk size (4 + 4 * count)
    0x14  2  u16 LE  version, 0x0300
    0x16  2  u16 LE  entry count
    0x18  .. entries, 4 bytes each: R, G, B, flags

``data`` normally comes first, but it is found by walking the chunks, each
padded to an even length.

**The flags byte is not alpha.** It is normally 0, so read as an alpha it would
make every color transparent. The entries therefore have a preset of their own,
published as ``KEY_PALETTE_PRESET`` so the palette dock adopts it.

**The entry count outranks a chunk size that cannot be one.** Files exist whose
``data`` size is 0 with a correct count beside it. A size too small for the
chunk's own header, or running past the file, is ignored and a save writes the
right one. A size that *is* possible bounds the entries as usual.
"""

from __future__ import annotations

from dataclasses import dataclass

from celpix.core.address import format_hex
from celpix.core.capabilities import ContentKind
from celpix.core.context import KEY_PALETTE_PRESET, KEY_SOURCE_OFFSET, PipelineContext
from celpix.core.errors import Stage
from celpix.plugins.base import (
    ContainerField,
    PluginInfo,
    ReadSource,
    WriteTarget,
)

from ._container_fields import require_header

PLUGIN_ID = "container.riff-palette"
ENTRY_PRESET = "preset.palette.rgbx8888"

# bytes: the file this palette came out of, so a Save As keeps its version and
# its other chunks.
KEY_RIFF_SOURCE = "riff-palette.source"

_ENTRY = 4
_FORM_HEADER = 12  # "RIFF", size, "PAL "
_CHUNK_HEADER = 8  # id, size
_LOG_HEADER = 4  # version, count
_VERSION = 0x0300
_MAX_COUNT = 0xFFFF


def _fail(reason: str) -> ValueError:
    return ValueError(f"Windows palette: {reason}")


def _u32(raw: bytes, at: int) -> int:
    return int.from_bytes(raw[at : at + 4], "little")


@dataclass(frozen=True)
class RiffPalette:
    """Where the parts of a palette file sit; every offset is into the file."""

    data_at: int  # the data chunk's id
    version: int
    count: int
    chunk_end: int  # past the data chunk, before any padding byte
    size_ok: bool  # whether the data chunk's size field could be believed
    riff_end: int  # past the RIFF form; anything beyond is not part of it

    @property
    def start(self) -> int:
        return self.data_at + _CHUNK_HEADER + _LOG_HEADER

    @property
    def end(self) -> int:
        return self.start + self.count * _ENTRY


def _chunks(raw: bytes, at: int, end: int) -> tuple[list[tuple[int, bytes, int]], int]:
    """``(offset, id, size)`` of the whole chunks in ``raw[at:end]``, and their end."""
    found = []
    while at + _CHUNK_HEADER <= end:
        size = _u32(raw, at + 4)
        if at + _CHUNK_HEADER + size > end:
            break
        found.append((at, raw[at : at + 4], size))
        at = min(at + _CHUNK_HEADER + size + size % 2, end)
    return found, at


def parse(raw: bytes) -> RiffPalette:
    """The parts of ``raw``, or a :class:`ValueError` naming what is wrong."""
    require_header(raw, _FORM_HEADER, b"RIFF", what="the RIFF signature", fail=_fail)
    if raw[8:12] != b"PAL ":
        raise _fail(f"RIFF file holds {_chunk_name(raw[8:12])}, not a palette ('PAL ')")

    # Stops at the first chunk that does not fit, which is where a data chunk
    # with an impossible size is found.
    before, at = _chunks(raw, _FORM_HEADER, len(raw))
    at = next((offset for offset, name, _ in before if name == b"data"), at)
    if raw[at : at + 4] != b"data":
        raise _fail("no data chunk, so no colors")
    start = at + _CHUNK_HEADER + _LOG_HEADER
    if len(raw) < start:
        raise _fail("file ends inside the data chunk's header")

    size = _u32(raw, at + 4)
    version = int.from_bytes(raw[start - 4 : start - 2], "little")
    count = int.from_bytes(raw[start - 2 : start], "little")
    entries_end = start + count * _ENTRY
    if entries_end > len(raw):
        raise _fail(
            f"header states {count} entries but the file holds "
            f"{(len(raw) - start) // _ENTRY}"
        )
    chunk_end = at + _CHUNK_HEADER + size
    size_ok = size >= _LOG_HEADER and chunk_end <= len(raw)
    if not size_ok:
        chunk_end = entries_end
    elif entries_end > chunk_end:
        raise _fail(
            f"header states {count} entries but its data chunk holds "
            f"{(size - _LOG_HEADER) // _ENTRY}"
        )
    riff_end = _CHUNK_HEADER + _u32(raw, 4)
    if not chunk_end <= riff_end <= len(raw):
        riff_end = len(raw)
    return RiffPalette(at, version, count, chunk_end, size_ok, riff_end)


def _built_file(preset: object) -> bytes:
    """An empty palette file, for a new palette with no file to copy from.

    The entries have one possible format, so nothing has to be stated; a host
    that states another is asking for a file every reader would decode wrongly.
    """
    if preset and preset != ENTRY_PRESET:
        raise _fail(
            f"{preset} is not the color format this file holds; "
            f"its entries are {ENTRY_PRESET}"
        )
    body = (
        b"PAL data"
        + _LOG_HEADER.to_bytes(4, "little")
        + _VERSION.to_bytes(2, "little")
        + bytes(2)
    )
    return b"RIFF" + len(body).to_bytes(4, "little") + body


def _chunk_name(name: bytes) -> str:
    return repr(name.decode("latin-1"))


class RiffPaletteContainer:
    """A Windows palette, read past its headers to the 4-byte entries."""

    info = PluginInfo(
        id=PLUGIN_ID,
        name="Windows palette (RIFF)",
        stage=Stage.CONTAINER,
        extensions=(".pal",),
        # The form type alone. Probes are alternatives, never a conjunction, so
        # adding "RIFF" would claim every sound and video file; and a raw
        # palette dump, which shares the suffix, has no signature to match.
        magic=((8, b"PAL "),),
        short_name="RIFF PAL",
        content_kinds=(ContentKind.PALETTE,),
        category="Authoring tools",
        preserves_offsets=True,
    )

    def read(self, source: ReadSource, ctx: PipelineContext) -> bytes:
        pal = parse(source.data)
        ctx.set(KEY_SOURCE_OFFSET, pal.start)
        ctx.set(KEY_PALETTE_PRESET, ENTRY_PRESET)
        ctx.set(KEY_RIFF_SOURCE, source.data)
        return source.data[pal.start : pal.end]

    def write(self, data: bytes, dest: WriteTarget, ctx: PipelineContext) -> bytes:
        count, partial = divmod(len(data), _ENTRY)
        if partial:
            raise _fail(
                f"{len(data)} bytes of colors is not a whole number of "
                f"{_ENTRY}-byte entries"
            )
        if count > _MAX_COUNT:
            raise _fail(f"{count} entries; the count field holds at most {_MAX_COUNT}")
        existing = dest.existing
        if not existing:
            stashed = ctx.get(KEY_RIFF_SOURCE)
            existing = (
                bytes(stashed)
                if isinstance(stashed, (bytes, bytearray))
                else _built_file(ctx.get(KEY_PALETTE_PRESET))
            )
        pal = parse(existing)
        # Rebuilt rather than spliced, so a different entry count moves what
        # follows. Entries are 4 bytes, so the chunk's length stays odd or even
        # and the padding byte carried in the tail stays right.
        size = _LOG_HEADER + len(data) + (pal.chunk_end - pal.end)
        riff_size = pal.riff_end - _CHUNK_HEADER + len(data) - (pal.end - pal.start)
        return b"".join(
            (
                existing[:4],
                riff_size.to_bytes(4, "little"),
                existing[8 : pal.data_at + 4],
                size.to_bytes(4, "little"),
                pal.version.to_bytes(2, "little"),
                count.to_bytes(2, "little"),
                data,
                existing[pal.end :],
            )
        )

    def describe(
        self, source: ReadSource, ctx: PipelineContext
    ) -> tuple[ContainerField, ...]:
        raw = source.data
        pal = parse(raw)
        usual = "" if pal.version == _VERSION else f" (normally ${_VERSION:04X})"
        fields = [
            ContainerField(
                "Version",
                f"${pal.version:04X}{usual}",
                "The Windows logical palette version\nA save keeps it",
            ),
            ContainerField(
                "Entries",
                f"{pal.count} at {format_hex(pal.start, 2)}",
                "Four bytes each: red, green, blue, flags\n"
                "The flags byte is not alpha; every color is opaque\n"
                "A save updates the count and both size fields",
            ),
        ]
        if not pal.size_ok:
            fields.append(
                ContainerField(
                    "Data chunk size",
                    f"{_u32(raw, pal.data_at + 4)} - not usable",
                    "The size is too small or runs past the file,\n"
                    "so the entry count was used instead\n"
                    "A save writes the correct size",
                )
            )
        # A padding byte after an odd chunk belongs to it, not to what follows.
        after = pal.chunk_end + (pal.chunk_end - pal.data_at) % 2
        before, _ = _chunks(raw, _FORM_HEADER, pal.data_at)
        behind, stop = _chunks(raw, after, pal.riff_end)
        if others := before + behind:
            fields.append(
                ContainerField(
                    "Other chunks",
                    ", ".join(
                        f"{_chunk_name(name)} ({size} bytes)"
                        for _, name, size in others
                    ),
                    "Not colors; a save keeps them byte for byte",
                )
            )
        if unknown := (pal.chunk_end - pal.end) + max(0, len(raw) - stop):
            fields.append(
                ContainerField(
                    "Trailing bytes",
                    f"{unknown} outside the entries and chunks",
                    "Not described by the headers\nA save keeps them byte for byte",
                )
            )
        return tuple(fields)
