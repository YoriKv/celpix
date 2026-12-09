"""The `.celpix` schema, restated.

This is a deliberate second copy of what ``wiki/Project-File-Format.md``
specifies and ``celpix/project/projectfile.py`` reads. The linter does not
import that reader, for two reasons:

- It has to run where celPix is not installed, which is most of what it is for.
- More importantly, **the reader cannot be used to lint**. It is tolerant by
  design: an unknown ``kind`` becomes ``"file"``, a malformed glyph is skipped,
  a bad ``entry_index`` becomes an unbound map. By the time it hands back an
  ``Entry`` the evidence of the mistake is gone — the very thing a linter is
  supposed to report. Checking the *document* rather than the parse result is
  the only way to see what was written as opposed to what was understood.

The cost of the copy is drift, and it is paid down where it can be: the plugin
ids live in a generated snapshot with a test behind it (``data/registry.json``),
and the enumerations below carry the source they were taken from so a reviewer
can check a row without hunting for it.
"""

from __future__ import annotations

#: The reader's own :data:`celpix.project.projectfile.PROJECT_VERSION`. A file
#: claiming more than this is one a newer celPix wrote.
KNOWN_PROJECT_VERSION = 9

# -- enumerations (celpix.project.workspace, celpix.core) ------------------
#: ``EntryKind`` — how an entry is *bounded*.
KINDS = ("file", "slice", "bookmark", "palette", "composite")
#: The kinds that can be shown, and so can be ``current`` (``EntryKind.has_document``).
KINDS_WITH_DOCUMENT = ("file", "slice", "palette", "composite")
#: ``ContentKind`` — what an entry's bytes *are*.
CONTENT_KINDS = ("pixels", "tilemap", "palette")
#: ``PaletteMode``.
PALETTE_MODES = ("default", "file", "offset", "entry", "emulator", "custom")
#: What a slice or bookmark's ``parent`` may say it was cut from. Absent means
#: ``"file"``; ``"slice"`` (a nested slice) is read on a slice alone.
PARENT_KINDS = ("file", "palette", "slice")
#: ``TileMode``. ``none`` means unbound and the writer never emits it.
TILE_MODES = ("none", "entry")
#: ``SlotFill``. ``ff`` is the default and is omitted when written.
SLOT_FILLS = ("ff", "zero", "keep")
DEFAULT_SLOT_FILL = "ff"
#: ``celpix.core.arrangement.BLOCK_ORDERS``.
BLOCK_ORDERS = ("row", "column", "row-interleave")
#: ``GlyphRole``.
GLYPH_ROLES = ("text", "dict", "break", "control")
#: ``celpix.core.errors.Stage``, as the snapshot keys them.
STAGES = (
    "container",
    "reshape",
    "compression",
    "interpret-pixel",
    "interpret-palette",
    "interpret-tilemap",
)

#: The pass-through / plain-bytes ids each stage omits when writing.
PASSTHROUGH = {
    "container": "container.raw-file",
    "reshape": "reshape.none",
    "compression": "compression.none",
}

# -- key inventories -------------------------------------------------------
TOP_LEVEL_KEYS = frozenset(
    {"version", "current", "entries", "hidden_pixel_presets", "pixel_aspect", "folders"}
)

#: Every key an entry may legitimately carry, in any combination the rules
#: below allow. Anything outside this is silently ignored on load, which is
#: worth saying: a misspelled key reads as an absent one.
ENTRY_KEYS = frozenset(
    {
        "kind",
        "name",
        "path",
        "extra_paths",
        "container_id",
        "reshape_id",
        "slice_offset",
        "slice_length",
        "match_parent",
        "compression_id",
        "slot_fill",
        "offset",
        "palette_preset_id",
        "pieces",
        "content_kind",
        "tilemap_preset_id",
        "tile_source",
        "sprite_size_pair",
        "palette_row_base",
        "font",
        "inputs",
        "session",
        "view",
        "palette",
        "parent",
        "parent_index",
        # Read but never written — the older spelling of `tile_rearrangement`'s
        # owner. Tolerated at the entry level for the same reason the view
        # tolerates the key itself.
        "alphabet_preset_id",
        "alphabet_base",
    }
)

#: Keys only meaningful on certain **kinds**. A key used outside its kinds is
#: not an error the loader reports — it simply never reads it — so the value
#: the author wrote does nothing.
KIND_ONLY = {
    "path": ("file", "slice", "bookmark", "palette"),
    "extra_paths": ("file", "slice", "bookmark", "palette"),
    "container_id": ("file", "palette"),
    # A reshape is a property of the region, whichever kind holds it; a
    # composite's bytes are other entries' buffers, already through theirs.
    "reshape_id": ("file", "slice", "palette"),
    "slice_offset": ("slice",),
    "slice_length": ("slice",),
    "match_parent": ("slice",),
    # A slice's own scheme, or a file that is one compressed stream, unpacked
    # whole. A palette has none: its colours are read as they lie.
    "compression_id": ("file", "slice"),
    "slot_fill": ("slice",),
    "offset": ("bookmark",),
    "palette_preset_id": ("palette",),
    "pieces": ("composite",),
    # What a slice's or a tilemap's codecs need from outside its bytes, and on a
    # file or a palette the compression preview's bindings; a composite reads no
    # byte stage, and a bookmark decodes through nothing that could declare one.
    "inputs": ("file", "slice", "palette"),
    # A palette entry opens as a sheet of swatches, so it has a session and a
    # view like anything shown — but no palette source: its colours are its own
    # bytes. Every kind carries a session and a view, so neither is listed.
    "palette": ("file", "slice", "bookmark", "composite"),
    # What a slice or bookmark was cut from — "palette" for a registered palette
    # file, "slice" for a slice nested in another, absent for a graphics file —
    # which only a child has.
    "parent": ("slice", "bookmark"),
    # Which entry a nested slice was cut from, by position: only a slice nests.
    "parent_index": ("slice",),
}

#: Keys the loader needs, by kind. Absent means the entry is skipped entirely
#: (``path``) or opens on a default that is unlikely to be what was meant.
REQUIRED = {
    "file": ("path",),
    "slice": ("path", "slice_offset"),
    "bookmark": ("path", "offset"),
    "palette": ("path",),
    "composite": ("pieces",),
}

#: Keys read only from a **tilemap** entry, whatever its kind.
TILEMAP_ONLY = ("tilemap_preset_id", "tile_source", "sprite_size_pair")

# -- plugin inputs (celpix.project.inputs) ------------------------------------
#: The stages whose plugins may declare inputs, as the snapshot keys them.
INPUT_STAGES = ("compression", "interpret-tilemap")
#: The byte orders an integer read from bytes may name; anything else reads as big.
INPUT_ENDIANS = ("big", "little")
#: The widest integer a binding may read from bytes (``inputs._MAX_INT_WIDTH``).
MAX_INPUT_WIDTH = 8

SESSION_KEYS = frozenset(
    {
        "pixel_preset_id",
        "palette_preset_id",
        "palette_mode",
        "compression_id",
        "palette_view_preset_id",
    }
)

VIEW_KEYS = frozenset(
    {
        "columns",
        "rows",
        "palette_row",
        "offset",
        "byte_nudge",
        "block_columns",
        "block_rows",
        "block_order",
        "two_dimensional",
        "bitmap_width",
        "pages_across",
        "show_all_frames",
        "transparent_zero",
        "tile_rearrangement",
        "tile_orientations",
        "show_rearranged",
        "palette_regions",
        # Read but never written: the key `tile_rearrangement` was stored under
        # before the type was renamed.
        "tile_map",
        # Likewise: `palette_row` under its version-1 spelling. A project the
        # reader migrates is still a project this may be pointed at.
        "subpalette_row",
        # No longer read at all - zoom is an app-wide preference now - but listed
        # so it draws its own note (I704) rather than an unknown-key warning.
        "zoom",
    }
)

#: View keys that must be non-negative integers, with the minimum each accepts.
VIEW_INT_MINIMUMS = {
    "columns": 1,
    "rows": 1,
    "palette_row": 0,
    "offset": 0,
    "byte_nudge": 0,
    "block_columns": 1,
    "block_rows": 1,
    "bitmap_width": 0,
    "pages_across": 0,
}
VIEW_BOOL_KEYS = (
    "two_dimensional",
    "show_all_frames",
    "transparent_zero",
    "show_rearranged",
)

FONT_KEYS = frozenset({"use", "base", "prepend", "append", "chars", "codes"})
GLYPH_KEYS = frozenset({"code", "text", "name", "role", "description", "params"})
TILE_SOURCE_KEYS = frozenset({"mode", "entry_index", "base_index", "addressing"})
PIECE_KEYS = frozenset({"entry_index", "offset", "length", "measured"})
PALETTE_KEYS = frozenset({"colors", "path", "offset", "entry"})

#: Which key a palette mode needs in the entry's ``palette`` block. ``default``
#: needs none — it *is* the absence of a source.
PALETTE_MODE_NEEDS = {
    "custom": "colors",
    "file": "path",
    "emulator": "path",
    "offset": "offset",
    # A position in ``entries``, resolved back to the entry whose resolved bytes
    # the colours are decoded from (``docs/design/palette-editing.md``).
    "entry": "entry",
}

#: The stage each id-bearing key is looked up in.
ID_STAGES = {
    "container_id": "container",
    "reshape_id": "reshape",
    "compression_id": "compression",
    "tilemap_preset_id": "interpret-tilemap",
    "palette_preset_id": "interpret-palette",
    "palette_view_preset_id": "interpret-palette",
    "pixel_preset_id": "interpret-pixel",
}

#: Whether a stage's ids name plugins or presets. The interpret stages are
#: picked as presets (a preset names its engine); the byte stages as plugins.
PRESET_STAGES = ("interpret-pixel", "interpret-palette", "interpret-tilemap")


def is_int(value: object) -> bool:
    """A JSON integer — ``bool`` excluded, since it is an ``int`` subclass and a
    stray ``true`` must not read as a count of 1 (the reader's own rule)."""
    return isinstance(value, int) and not isinstance(value, bool)
