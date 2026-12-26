"""The Windows RIFF palette container and the color preset its entries use."""

from __future__ import annotations

import pytest

from celpix.core.capabilities import ContentKind
from celpix.core.context import KEY_PALETTE_PRESET, KEY_SOURCE_OFFSET, PipelineContext
from celpix.core.errors import Stage
from celpix.core.palette import Palette
from celpix.plugins.base import RAW_CONTAINER, ReadSource, WriteTarget
from celpix.plugins.builtins import riff_palette
from celpix.plugins.detect import detect_container
from celpix.plugins.registry import default_registry

CONTAINER = riff_palette.RiffPaletteContainer()


def _entries(count: int) -> bytes:
    return b"".join(bytes([i, i * 3 & 0xFF, 255 - i, 0]) for i in range(count))


def _chunk(name: bytes, body: bytes) -> bytes:
    return name + len(body).to_bytes(4, "little") + body + bytes(len(body) % 2)


def _pal(entries: bytes, *, before: bytes = b"", after: bytes = b"") -> bytes:
    head = b"\x00\x03" + (len(entries) // 4).to_bytes(2, "little")
    body = b"PAL " + before + _chunk(b"data", head + entries) + after
    return b"RIFF" + len(body).to_bytes(4, "little") + body


def _fields(raw: bytes) -> dict[str, str]:
    rows = CONTAINER.describe(ReadSource(raw), PipelineContext())
    return {row.name: row.value for row in rows}


def test_reads_the_entries_and_states_their_format() -> None:
    raw = _pal(_entries(16))
    ctx = PipelineContext()
    assert CONTAINER.read(ReadSource(raw), ctx) == _entries(16)
    assert ctx.get(KEY_SOURCE_OFFSET) == 0x18
    assert ctx.get(KEY_PALETTE_PRESET) == riff_palette.ENTRY_PRESET
    assert _fields(raw) == {"Version": "$0300", "Entries": "16 at 0x18"}


@pytest.mark.parametrize("count", [16, 4, 40])
def test_write_keeps_the_other_chunks_and_updates_every_count(count: int) -> None:
    """An odd-length chunk on each side of the colors: both are walked over their
    padding byte, and both survive a palette that changes length."""
    around = {"before": _chunk(b"note", b"abc"), "after": _chunk(b"tail", b"12345")}
    raw = _pal(_entries(16), **around)
    ctx = PipelineContext()
    assert CONTAINER.read(ReadSource(raw), ctx) == _entries(16)
    assert ctx.get(KEY_SOURCE_OFFSET) == 0x18 + 12
    assert _fields(raw)["Other chunks"] == "'note' (3 bytes), 'tail' (5 bytes)"

    expected = _pal(_entries(count), **around)
    assert CONTAINER.write(_entries(count), WriteTarget(raw), ctx) == expected
    # A Save As into nothing copies from the file that was read.
    assert CONTAINER.write(_entries(count), WriteTarget(b""), ctx) == expected


def test_bytes_no_header_accounts_for_survive_a_write() -> None:
    raw = bytearray(_pal(_entries(4) + b"\xaa" * 4))
    raw[0x16] = 4  # one entry's worth of slack inside the chunk
    raw += b"junk!"  # and bytes past the end of the RIFF form
    raw = bytes(raw)
    assert _fields(raw)["Trailing bytes"].startswith("9 ")
    assert CONTAINER.write(_entries(4), WriteTarget(raw), PipelineContext()) == raw


@pytest.mark.parametrize("size", [0, 0x1000])
def test_an_impossible_chunk_size_yields_to_the_count(size: int) -> None:
    """Writers exist that leave the size 0 beside a correct count; a save repairs it."""
    good = _pal(_entries(16))
    raw = good[:0x10] + size.to_bytes(4, "little") + good[0x14:]
    ctx = PipelineContext()
    assert CONTAINER.read(ReadSource(raw), ctx) == _entries(16)
    assert "not usable" in _fields(raw)["Data chunk size"]
    assert CONTAINER.write(_entries(16), WriteTarget(raw), ctx) == good


_GOOD = _pal(_entries(16), after=_chunk(b"tail", bytes(64)))


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        (_entries(16), "does not begin with the RIFF signature"),
        (b"RIFF\x04\x00\x00\x00WAVE", "holds 'WAVE', not a palette"),
        (b"RIFF\x04\x00\x00\x00PAL ", "no data chunk"),
        (_pal(_entries(16))[:-8], "states 16 entries but the file holds 14"),
        (
            _GOOD[:0x16] + b"\x14\x00" + _GOOD[0x18:],
            "states 20 entries but its data chunk holds 16",
        ),
    ],
)
def test_an_unreadable_file_is_refused_by_name(raw: bytes, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        riff_palette.parse(raw)


def test_a_partial_entry_is_not_written() -> None:
    with pytest.raises(ValueError, match="not a whole number"):
        CONTAINER.write(bytes(6), WriteTarget(_GOOD), PipelineContext())


def test_a_new_file_gets_a_header_of_its_own() -> None:
    ctx = PipelineContext()
    assert CONTAINER.write(_entries(16), WriteTarget(b""), ctx) == _pal(_entries(16))
    ctx.set(KEY_PALETTE_PRESET, "preset.palette.rgba8888")
    with pytest.raises(ValueError, match="not the color format"):
        CONTAINER.write(_entries(16), WriteTarget(b""), ctx)


def test_only_the_signature_claims_a_pal(tmp_path) -> None:
    """The suffix is also that of a raw palette dump."""
    reg = default_registry()

    def claimed(raw: bytes) -> str:
        path = tmp_path / "colors.pal"
        path.write_bytes(raw)
        return detect_container(reg, str(path), kind=ContentKind.PALETTE)

    assert claimed(_GOOD) == riff_palette.PLUGIN_ID
    assert claimed(_entries(16)) == RAW_CONTAINER
    assert claimed(_GOOD.replace(b"PAL ", b"WAVE")) == RAW_CONTAINER


def test_the_flags_byte_is_not_alpha() -> None:
    reg = default_registry()
    preset = reg.preset(riff_palette.ENTRY_PRESET)
    engine = reg.plugin(Stage.INTERPRET_PALETTE, preset.engine_id)
    ctx = PipelineContext()
    colors = engine.decode(b"\x10\x20\x30\x00\x10\x20\x30\x04", preset.params, ctx)
    assert colors.colors == [0xFF102030, 0xFF102030]
    encoded = engine.encode(Palette([0xFF102030, 0x00102030]), preset.params, ctx)
    assert encoded == b"\x10\x20\x30\x00" * 2


def test_opening_one_adopts_its_format(qtbot, tmp_path) -> None:
    from celpix.ui.main_window import MainWindow
    from celpix.ui.widgets import select_combo_data

    path = tmp_path / "windows.pal"
    path.write_bytes(_pal(b"\xff\x00\x00\x00\x00\xff\x00\x00"))
    window = MainWindow()
    qtbot.addWidget(window)
    select_combo_data(window._palette_import_preset, "preset.palette.rgb888")
    window._open_palette_data(str(path))
    entry = window._workspace.find_palette(str(path))
    assert entry is not None
    assert entry.container_id == riff_palette.PLUGIN_ID
    assert entry.palette_preset_id == riff_palette.ENTRY_PRESET
    assert window._palette_panel._colors[:2] == [0xFFFF0000, 0xFF00FF00]
