# Project File Format

Specification of the `.celpix` project file. Schema version **9**.

**Contents**

- [1. Encoding](#1-encoding)
- [2. Conventions](#2-conventions)
  - [2.1 Types](#21-types)
  - [2.2 Defaults and tolerance](#22-defaults-and-tolerance)
  - [2.3 Paths](#23-paths)
  - [2.4 Entry references](#24-entry-references)
  - [2.5 Plugin and preset ids](#25-plugin-and-preset-ids)
  - [2.6 Built-in defaults](#26-built-in-defaults)
- [3. Versioning](#3-versioning)
- [4. Top level](#4-top-level)
  - [4.1 Folder record](#41-folder-record)
- [5. Entry](#5-entry)
  - [5.1 Order](#51-order)
  - [5.2 Kinds](#52-kinds)
  - [5.3 Key matrix](#53-key-matrix)
  - [5.4 Common keys](#54-common-keys)
  - [5.5 `slice`](#55-slice)
  - [5.6 `bookmark`](#56-bookmark)
  - [5.7 `palette`](#57-palette)
  - [5.8 `composite`](#58-composite)
  - [5.9 `font`](#59-font)
  - [5.10 `inputs`](#510-inputs)
  - [5.11 `session`](#511-session)
  - [5.12 `view`](#512-view)
  - [5.13 `palette`](#513-palette)
  - [5.14 Tilemap keys](#514-tilemap-keys)
- [6. Load behavior](#6-load-behavior)
- [7. Clipboard form](#7-clipboard-form)
- [8. Example](#8-example)

## 1. Encoding

| Property | Value |
|---|---|
| Extension | `.celpix` |
| Container | One JSON document; top-level value is an object |
| Character encoding | UTF-8, no BOM |
| Non-ASCII | Written literally, not as `\uXXXX` escapes |
| Indentation | 2 spaces |
| Line endings | LF, trailing newline |
| Content | References and settings only. No file bytes, no undo history |

Not stored in the file:

| State | Where it lives |
|---|---|
| Tile selection | Not persisted |
| Zoom, grid, pinned-region visibility | App settings |
| Window geometry, panel layout | App settings |
| Recent projects list | App settings |
| Plugins | `plugins/` directory beside the `.celpix`, loaded as a plugin root. Not referenced from the JSON |

## 2. Conventions

### 2.1 Types

| Type | Definition |
|---|---|
| int | JSON integer. `true`/`false` are **not** integers and read as absent |
| bool | JSON `true`/`false` |
| string | JSON string. An empty string reads as absent where a default exists |
| id | string naming a registered plugin or preset, e.g. `compression.lz2`, `preset.pixel.snes-4bpp` |
| path | string; see §2.3 |
| entry ref | int; 0-based position in `entries`; see §2.4 |

### 2.2 Defaults and tolerance

- Unknown keys: ignored.
- Missing optional keys: default value.
- Keys marked *omitted at default* are not written when they hold the default.
- A malformed value reads as its default unless stated otherwise.
- A record that cannot be parsed is skipped; it still occupies its position (§2.4).
- The file as a whole fails to load only when: unreadable, not valid JSON/UTF-8,
  top level not an object, or `entries` present and not an array.

### 2.3 Paths

| Rule | |
|---|---|
| Written form | Relative to the directory holding the `.celpix`, `/` separators |
| Fallback | Absolute when no relative path exists (e.g. another Windows drive) |
| Read | Relative paths resolve against the `.celpix` directory, then normalized |
| Case | If the path does not exist, each missing segment is matched case-insensitively against the directory listing |
| Missing file | Entry is kept and flagged; it is not skipped |

### 2.4 Entry references

Keys that name another entry: `current`, `parent_index`,
`tile_source.entry_index`, `pieces[].entry_index`, `inputs.*.*.entry_index`,
`palette.entry`.

| Rule | |
|---|---|
| Value | 0-based index into `entries` |
| Counting | Counts **every** record in `entries`, including records that fail to parse |
| `-1` | Written for a reference to an entry that is no longer open |
| Out of range | Treated as no reference (per-key behavior in the sections below) |
| Reordering `entries` | Changes the meaning of every reference past the moved record |

### 2.5 Plugin and preset ids

| Case | Load behavior |
|---|---|
| Renamed id | Translated to the current id through the built-in alias table; the next save writes the current id |
| Unknown id, byte stage (`container_id`, `reshape_id`, `compression_id`) | Kept verbatim. Stage runs as pass-through; entry is view-only; user is notified |
| Unknown id, interpret preset (`pixel_preset_id`, `palette_preset_id`, `tilemap_preset_id`) | Shown through the stage default (§2.6); user is notified. A save writes the id verbatim unless the user picked another format |
| Unknown id, toolbar pick (session `compression_id`, `palette_view_preset_id`) | As an interpret preset; the compression preview shows none |

### 2.6 Built-in defaults

| Stage | Default id |
|---|---|
| Container | `container.raw-file` |
| Reshape | `reshape.none` |
| Compression | `compression.none` |
| Pixel preset | `preset.pixel.snes-4bpp` |
| Palette preset | `preset.palette.bgr555` |
| Tilemap preset | `preset.tilemap.snes-bg` |

## 3. Versioning

| Rule | |
|---|---|
| `version` | Top-level int. Missing reads as `1` |
| Writer | Always writes the current version (`9`) |
| Older file | Migrated forward one version at a time before any key is read |
| Newer file | Opened with the tolerance rules of §2.2; the UI warns that saving rewrites it at version 9 and drops unknown keys |
| Plugin id renames | Independent of `version` (§2.5) |

| Migration | Change |
|---|---|
| 1 → 2 | `view.subpalette_row` renamed to `view.palette_row`. If both are present, `palette_row` wins |
| 2 → 3 | None. Adds `inputs` |
| 3 → 4 | None. Adds `palette_mode: "entry"` with `palette.entry`; `offset` palettes on composites; new plugin input keys |
| 4 → 5 | None. Adds `session`/`view` on `palette` entries, `parent` on slices and bookmarks, `current` naming a `palette` entry |
| 5 → 6 | None. Adds the choice binding shape (§5.10); nested slices: `parent: "slice"` with `parent_index` (§5.5) |
| 6 → 7 | No key rewritten. Adds `tile_source.addressing` (§5.14); `inputs` on `palette` entries (§5.10); `match_parent` on slices (§5.5). `base_index` changes unit (§5.14): once the project's plugins are registered, a map whose format's engine counts records and states their shape by its record keys has its base re-counted from cells to records — exact where it is whole records that shift every index alike; otherwise the record its old start falls in, with a warning. Done once, by whatever opens the project, not by the migration itself |
| 7 → 8 | None. Adds `compression_id` on `file` entries (§5.4) and `reshape_id` on `palette` entries (§5.7); `palette_row_base` and `font` are read on `palette` entries. Offsets of a child of a file with its own `compression_id` count in its decompressed stream (§5.5) |
| 8 → 9 | None. Adds top-level `folders` (§4.1); `until` on a composite's pad pieces (§5.8) |

## 4. Top level

| Key | Type | Required | Default | Written | Meaning |
|---|---|---|---|---|---|
| `version` | int | yes | `1` | always | Schema version (§3) |
| `current` | entry ref \| `null` | no | `null` | always | The entry shown. Reads as `null` if out of range or naming a `bookmark` |
| `entries` | array of Entry | no | `[]` | always | The entry list, in display order (§5.1) |
| `hidden_pixel_presets` | array of id | no | `[]` | omitted when empty | Pixel presets hidden from the codec dropdown. Sorted. Non-string items ignored |
| `pixel_aspect` | `[int, int]` | no | unset | omitted when unset | Pixel shape `[width, height]`, both > 0. Unset is distinct from `[1, 1]`: unset lets a container's hint apply |
| `folders` | array of Folder | no | `[]` | omitted when empty | The Files list's folders, in display order among siblings (§4.1). Non-array reads as `[]` |

Key order as written: `version`, `current`, `entries`, `hidden_pixel_presets`, `pixel_aspect`, `folders`.

### 4.1 Folder record

A folder groups rows of the Files list. It is not an entry and is never an entry ref target.

| Key | Type | Required | Default | Written | Meaning |
|---|---|---|---|---|---|
| `name` | string | yes | | always | Display name |
| `section` | `"pixels"` \| `"tilemap"` \| `"palette"` | one of `section` / `anchor` | | when section-scoped | Groups top-level rows under that section heading |
| `anchor` | entry ref | one of `section` / `anchor` | | when anchor-scoped | Groups the children of that `file`, `palette` or `slice` entry |
| `parent` | int | no | none | when nested | Index into `folders` of the enclosing folder. Same scope as this record |
| `entries` | array of entry ref | no | `[]` | omitted when empty | The entries filed directly in this folder |

| Condition | Result |
|---|---|
| Record not an object, `name` not a string | Record dropped; still counted for `parent` indices |
| Both or neither of `section` / `anchor`, unknown `section`, `anchor` out of range or naming a `bookmark` or `composite` | Record dropped |
| `parent` out of range, naming itself, a dropped record, a record of another scope, or part of a cycle | Record dropped |
| Member of a dropped record | Loads in no folder |
| `entries` item out of range | Item skipped |
| Entry listed by several records | The last record wins |
| Member not a row of the folder's scope | Shown outside the folder; not written back |

Written: only folders whose `anchor` entry is in `entries`.

## 5. Entry

### 5.1 Order

- `entries` order is the display order and is restored exactly. No sorting is applied on load.
- A `slice` or `bookmark` of a file must follow the entry its `path` names. A nested `slice` must follow the slice its `parent_index` names. One written before its parent loads as a top-level row.
- Hierarchy: `file`/`palette` → `slice`/`bookmark`; `slice` → nested `slice`, to any depth. A `bookmark` is never nested.

### 5.2 Kinds

| `kind` | Is | `path` names | Can be `current` |
|---|---|---|---|
| `file` | A whole file (or multi-file region) | The file | yes |
| `slice` | A byte range of a parent: a file, a palette, or (nested) another slice's decoded bytes | The **root** file its chain ends at | yes |
| `bookmark` | A saved position in a parent | The **parent's** file | no |
| `palette` | A registered external palette file | The palette file | yes |
| `composite` | A view assembled from other entries | — (no `path`) | yes |

Unknown or missing `kind` reads as `file`.

### 5.3 Key matrix

`●` always written · `○` optional · `–` not used for this kind

| Key | file | slice | bookmark | palette | composite |
|---|---|---|---|---|---|
| `kind` | ● | ● | ● | ● | ● |
| `name` | ○ | ○ | ○ | ○ | ○ |
| `path` | ● | ● | ● | ● | – |
| `extra_paths` | ○ | ○ | ○ | – | – |
| `container_id` | ○ | – | – | ○ | – |
| `reshape_id` | ○ | ○ | – | ○ | – |
| `compression_id` | ○ | ● | – | – | – |
| `parent` | – | ○ | ○ | – | – |
| `parent_index` | – | ○ | – | – | – |
| `slice_offset` | – | ● | – | – | – |
| `slice_length` | – | ● | – | – | – |
| `match_parent` | – | ○ | – | – | – |
| `slot_fill` | – | ○ | – | – | – |
| `offset` | – | – | ● | – | – |
| `palette_preset_id` | – | – | – | ● | – |
| `pieces` | – | – | – | – | ● |
| `content_kind` | ○ | ○ | – | – | – |
| `tilemap_preset_id` | ○ | ○ | – | – | – |
| `tile_source` | ○ | ○ | – | – | – |
| `sprite_size_pair` | ○ | ○ | – | – | – |
| `palette_row_base` | ○ | ○ | – | ○ | ○ |
| `font` | ○ | ○ | – | ○ | ○ |
| `inputs` | ○ | ○ | – | ○ | – |
| `session` | ● | ● | ● | ○ | ● |
| `view` | ○ | ○ | ○ | ○ | ○ |
| `palette` | ○ | ○ | ○ | – | ○ |

The matrix is what the editor produces. `file`, `slice` and `bookmark` records are
read through one path, so a key the editor never sets on a bookmark
(`reshape_id`, `content_kind`, `palette_row_base`, `font`, the tilemap keys) is
still read there and written back when present.

Required keys: an entry without them is skipped (`path`) or opens on defaults.

| `kind` | Required |
|---|---|
| `file` | `path` |
| `slice` | `path`, `slice_offset` |
| `bookmark` | `path`, `offset` |
| `palette` | `path` |
| `composite` | `pieces` |

### 5.4 Common keys

| Key | Type | Default | Written | Meaning |
|---|---|---|---|---|
| `kind` | string | `"file"` | always | §5.2 |
| `name` | string | basename of `path`; `"composite"` for a composite | always | Display name. Free text |
| `path` | path | — | always (not on composite) | Non-empty. Missing, empty or non-string: entry skipped |
| `extra_paths` | array of path | `[]` | omitted when empty | Further files joined after `path`, in join order, forming one region. On a slice/bookmark: the parent's list; on a nested slice: the root file's. Offsets are into the joined bytes |
| `container_id` | id | `container.raw-file` | omitted at default | Container the bytes are read and written through |
| `reshape_id` | id | `reshape.none` | omitted at default | Byte reordering of the region |
| `compression_id` | id | `compression.none` | file: omitted at default; slice: always | Scheme the region is decompressed and recompressed with. On a file: the whole file, as one stream |
| `content_kind` | string | `"pixels"` | omitted at default | `"pixels"` \| `"tilemap"` \| `"palette"`. Unknown reads as `"pixels"` |
| `palette_row_base` | int | unset | omitted when unset; **written at 0** | Palette row the entry's row 0 counts from. Unset = the format's value. Signed |
| `font` | object | — | omitted when empty | §5.9 |
| `inputs` | object | `{}` | omitted when empty | §5.10 |
| `session` | object | defaults of §5.11 | see §5.11 | §5.11 |
| `view` | object | — | when the entry has view state | §5.12 |
| `palette` | object | — | when the entry has a palette source | §5.13 |

### 5.5 `slice`

| Key | Type | Default | Written | Meaning |
|---|---|---|---|---|
| `slice_offset` | int | `0` | always | Start, in bytes, in the parent's coordinate space (below) |
| `slice_length` | int \| `null` | `null` | always | Length in bytes. `null` = determined by decompression on first load. Always an int when `reshape_id` is set |
| `match_parent` | bool | `false` | omitted when `false` | `true`: the length is the parent's end less `slice_offset`, re-measured on every read; `slice_length` holds the last measurement. Parent's end: the file size (joined), the parent's buffer under a reordering container, or the parent slice's decoded length when nested. Only a literal `true` counts |
| `slot_fill` | string | `"ff"` | omitted at default | Padding after a recompressed stream shorter than its slot: `"ff"` (pad `$FF`), `"zero"` (pad `$00`), `"keep"` (leave old bytes). Unknown reads as `"ff"` |
| `parent` | string | `"file"` | omitted when `"file"` | Kind of row the slice is cut from: `"file"` \| `"palette"` \| `"slice"` (nested). Other values read as `"file"` |
| `parent_index` | entry ref | — | when `parent` is `"slice"` | Position in `entries` of the parent slice. Read only when `parent` is `"slice"`. Written `-1` when the parent is not in the list |

- Parent coordinate space — what an offset into a parent counts, here and wherever §5.6, §5.10 and §5.13 refer to it:

  | Parent | Offsets are |
  |---|---|
  | `file` or `palette` read straight: a container that keeps positions, `reshape_id` and `compression_id` at the pass-through | Absolute from byte 0 of the joined region. Not relative to any container header |
  | `file` or `palette` with a `reshape_id` or `compression_id` other than the pass-through | Positions in its decoded buffer (after container, reshape and decompression), from 0 |
  | `file` or `palette` whose container permutes bytes | Positions in its buffer, counted from where the container recorded its start |
  | `slice` (nested) | From byte 0 of the parent slice's decoded bytes (after its reshape and decompression) |

- Nested slice: `path`/`extra_paths` are the root file's; bytes are read from the parent slice, never from the file.
- `parent_index` out of range, not a `slice`, the entry itself, or on a loop: the chain is broken. The entry stays nested with no parent and opens inert (no bytes, not writable).

### 5.6 `bookmark`

| Key | Type | Default | Written | Meaning |
|---|---|---|---|---|
| `offset` | int | `0` | always | Position, in bytes, in the parent's coordinate space (§5.5) |
| `parent` | string | `"file"` | omitted when `"file"` | `"file"` \| `"palette"`. Other values, `"slice"` included, read as `"file"` |

- `session`, `view`, `palette`: snapshot of the parent's settings, applied to the parent when the bookmark is opened.
- `view.offset` and `view.byte_nudge` are written as `0`.

### 5.7 `palette`

| Key | Type | Default | Written | Meaning |
|---|---|---|---|---|
| `palette_preset_id` | id | `preset.palette.bgr555` | always | Color codec the file is decoded with |
| `container_id` | id | `container.raw-file` | omitted at default | Which bytes of the file are colors |
| `reshape_id` | id | `reshape.none` | omitted at default | Byte reordering of the file, read by the swatch sheet and the colors alike |

- `session` and `view`: present only once the palette has been opened as a swatch sheet. Absent `session` stays absent on re-save.
- Never carries a `palette` sub-object.
- A `palette` entry is always top-level, even when its `path` equals a `file` entry's.

### 5.8 `composite`

| Key | Type | Default | Written | Meaning |
|---|---|---|---|---|
| `pieces` | array of Piece | `[]` | always | Runs assembled end to end, in order |

Piece:

| Key | Type | Default | Written | Meaning |
|---|---|---|---|---|
| `entry_index` | entry ref | absent | absent on a pad | Source entry |
| `offset` | int ≥ 0 | `0` | omitted at 0 | Start of the run, bytes into the source's resolved data |
| `length` | int ≥ 0 | `0` | see shapes | Length of the run in bytes |
| `until` | int ≥ 0 | `0` | see shapes | Pad only: byte position in the composite the pad runs up to. Ignored on a piece with `entry_index` |
| `measured` | int ≥ 0 | `0` | omitted at 0 | Bytes the run produced at last assembly. Cache; used as the run's size when the source cannot be read |

Piece shapes:

| Keys present | Shape |
|---|---|
| `length`, no `entry_index` | Pad: `length` blank bytes |
| `until`, no `entry_index`, no `length` (+ `measured`) | Pad up to a position: blank bytes from the end of the previous piece to byte `until` of the composite; none when the pieces before it already reach past `until` |
| `entry_index` (+ `measured`) | Whole source entry |
| `entry_index`, `offset`, no `length` (+ `measured`) | From `offset` to the end of the source, rounded up to a whole tile |
| `entry_index`, `length` (+ `offset`, `measured`) | Byte range of the source |

- Resolved data = the source's decompressed stream when compressed, its own bytes otherwise.
- Valid source: an entry that can be shown, has `content_kind` `"pixels"`, is not a composite, and is not this entry.
- Invalid or out-of-range source: the piece becomes a pad of the recorded size.
- Negative `offset`, `length`, `until`, `measured` read as `0`.
- A piece that is not an object reads as a zero-length pad.

### 5.9 `font`

Written on a **pixels** entry: the character each tile draws.

| Key | Type | Default | Written | Meaning |
|---|---|---|---|---|
| `use` | bool | `false` | omitted when `false` | Use as Font. When `false` the table is not read |
| `base` | int | `0` | omitted at 0 | Code drawn by tile 0. Shifts `chars` only |
| `prepend` | int ≥ 0 | `0` | omitted at 0 | Extra editor rows before tile 0. Negative reads as 0 |
| `append` | int ≥ 0 | `0` | omitted at 0 | Extra editor rows after the last tile. Negative reads as 0 |
| `chars` | string | `""` | omitted when empty | One code point per tile, in tile order: tile *i* draws code `base + i`. `U+0000` = tile draws no character. Trailing `U+0000` trimmed. Non-string reads as `""` |
| `codes` | array of Code | `[]` | omitted when empty | Absolute codes. Override `chars` where they collide. Not shifted by `base` |

Code — character form:

| Key | Type | Meaning |
|---|---|---|
| `code` | int | Absolute code |
| `text` | string | Characters drawn. One character = role `text`; several = role `dict` |

Code — command form:

| Key | Type | Required | Meaning |
|---|---|---|---|
| `code` | int | yes | Absolute code |
| `name` | string | yes | Command name, as typed inside `[...]`. Whitespace and brackets become `-` |
| `role` | string | yes | `"break"` (line end) \| `"control"` (any other command) |
| `description` | string | no | Tooltip text. Omitted when empty |
| `params` | int ≥ 0 | no | Operand cells consumed after the code. Omitted at 0 |

- Records with a non-integer `code` or empty `text`/`name` are skipped.
- Missing `role` reads as `"text"`; unknown `role` reads as `"text"`.
- Legacy, when `font` is absent or not an object: a non-empty `alphabet_preset_id` reads as `use: true`; `"alphabet.ascii-upper"` and `"alphabet.ascii"` also supply `chars` (the **Fill with…** runs), any other id an empty run. `alphabet_base` reads as `base`; absent or 0 takes that preset's own (`0` / `32`). Never written.

### 5.10 `inputs`

Values bound to inputs a plugin declares (data outside the entry's bytes).

```
"inputs": { <plugin id>: { <input key>: <binding>, ... }, ... }
```

- Both levels sorted by key when written.
- Plugin ids go through the alias table (§2.5).
- On a `file` or `palette`: bindings for each compression preview codec; a `file`'s own `compression_id` reads its bindings from the same set. On a `slice` or tilemap: bindings for the plugins it reads through.
- On save, bindings for plugins the entry no longer uses and keys the plugin no longer declares are removed. A plugin not installed keeps every key.

Binding shapes (determined by type and keys present):

| Shape | JSON | Constraints |
|---|---|---|
| Flag | `true` \| `false` | — |
| Choice | string | One of the option keys the plugin declares. Any other string loads, but the input fails to resolve and the entry opens degraded |
| Literal integer | int | — |
| Region | `{"offset": int, "length": int}` | `offset` ≥ 0, `length` ≥ 0 |
| Integer from bytes | `{"offset": int, "width": int, "endian": "big" \| "little"}` | `offset` ≥ 0, `width` ≥ 1. A `width` over 8 loads, but the input fails to resolve and the entry opens degraded. `endian` other than `"little"` reads as big. Presence of `width` selects this shape |

- Region and integer-from-bytes: `offset` is in the coordinate space (§5.5) of the entry's own file — a slice's parent file; a nested slice's root file. Exception: where that file has its own `compression_id`, offsets are into its bytes before decompression (after its container and reshape) — from 0 under a reshape, absolute from byte 0 of the region otherwise.
- Optional `entry_index` (entry ref) on either: offset is into that entry's resolved data instead.
- `entry_index` naming nothing: the binding is removed on load.
- Malformed bindings are skipped.

### 5.11 `session`

| Key | Type | Default | Written | Meaning |
|---|---|---|---|---|
| `pixel_preset_id` | id | `preset.pixel.snes-4bpp` | always | Pixel format preset |
| `palette_preset_id` | id | `preset.palette.bgr555` | always | Palette color format preset |
| `palette_mode` | string | `"default"` | always | `"default"` \| `"file"` \| `"offset"` \| `"entry"` \| `"emulator"` \| `"custom"`. Unknown reads as `"default"`. Selects the `palette` shape (§5.13) |
| `compression_id` | id | `compression.none` | always | Compression preview selection. On a slice, or a file with its own `compression_id`, this is not the entry's codec |
| `palette_view_preset_id` | id | `preset.palette.bgr555` | omitted at default | Color format used when the pixel preset is the palette-swatch view |

Written on every entry except a `palette` entry never opened as a sheet.

### 5.12 `view`

| Key | Type | Default | Written | Meaning |
|---|---|---|---|---|
| `columns` | int ≥ 1 | `16` | always | Tiles across |
| `rows` | int ≥ 1 | `16` | always | Tiles down |
| `palette_row` | int ≥ 0 | `0` | always | Palette row drawn through |
| `offset` | int ≥ 0 | `0` | always | Top-left tile index |
| `byte_nudge` | int ≥ 0 | `0` | always | Sub-tile byte shift of the grid |
| `block_columns` | int ≥ 1 | `1` | always | Tiles per block, horizontally |
| `block_rows` | int ≥ 1 | `1` | always | Tiles per block, vertically |
| `block_order` | string | `"row"` | always | `"row"` \| `"column"` \| `"row-interleave"`. Unknown reads as `"row"` |
| `two_dimensional` | bool | `false` | always | Read the bytes as a bitmap rather than tiles |
| `bitmap_width` | int ≥ 0 | `0` | always | Bitmap width in pixels. `0` = the codec's tile width |
| `pages_across` | int ≥ 0 | `0` | omitted at 0 | Pages of a paged tilemap laid side by side. `0` = default arrangement. Ignored where the format states its own |
| `show_all_frames` | bool | `false` | only when `true` | Sprite map: show every frame slot |
| `frame_width` | int 0–1024 | `0` | omitted at 0 | Sprite map: each frame's box is at least this wide, in pixels, from the aligned side. Out of range clamps |
| `frame_height` | int 0–1024 | `0` | omitted at 0 | Sprite map: as `frame_width`, down |
| `frame_align_x` | string | `"fit"` | omitted when `"fit"` | Sprite map: where the origin sits across the frame box. `"fit"` \| `"left"` \| `"center"` \| `"right"`. Unknown reads as `"fit"` |
| `frame_align_y` | string | `"fit"` | omitted when `"fit"` | Sprite map: where the origin sits down the frame box. `"fit"` \| `"top"` \| `"center"` \| `"bottom"`. Unknown reads as `"fit"` |
| `show_origin` | bool | `false` | only when `true` | Sprite map: draw the axis lines through the origin in every frame |
| `transparent_zero` | bool | `false` | only when `true` | Indexed entries: draw color index 0 of every palette row as transparent. Ignored by a direct-color pixel format |
| `tile_rearrangement` | array of `[virtual, actual]` | `[]` | omitted when empty | Tile permutation. Non-negative ints; identity pairs dropped |
| `tile_orientations` | array of `[tile, flags]` | `[]` | omitted when empty | Per-tile orientation. `flags` 1–7: bit 0 mirror H, bit 1 mirror V, bit 2 transpose (applied after the mirrors) |
| `show_rearranged` | bool | `true` | when a rearrangement or orientation exists | Apply the rearrangement |
| `palette_regions` | array of `[start, length, row]` | `[]` | omitted when empty | Pinned palette rows. `start`/`length` in pixels of the entry's picture; `length` > 0. Written sorted, disjoint, coalesced |

- Values are clamped against the file size on load.
- `tile_rearrangement`: a virtual index listed twice keeps its last pair. The result must be a permutation: no actual index repeated, no negative index, and the set of virtual indices equals the set of actual indices. Otherwise both rearrangement keys are dropped.
- `tile_orientations`: a tile listed twice keeps its last entry; `flags` 0 drops that entry. A negative tile or `flags` outside 0–7 drops both rearrangement keys.
- `palette_regions`: malformed triples are skipped; overlaps resolve earlier-wins.
- Legacy, read but never written: `tile_map` (= `tile_rearrangement`). Ignored: `zoom`.

### 5.13 `palette`

Shape selected by `session.palette_mode`:

| `palette_mode` | `palette` object | Meaning |
|---|---|---|
| `default` | absent | Built-in fallback palette |
| `custom` | `{"colors": [string, ...]}` | Colors stored in the project. Each `"#AARRGGBB"`: 32-bit hex, uppercase when written. `#` optional on read; fewer than 8 digits zero-fill from the top (alpha `00`) |
| `file` | `{"path": path, "offset": int}` | External palette file, read whole through its `palette` entry's `container_id` and `reshape_id`. `offset` is ignored on load; a run of a palette file is an `entry` palette on a slice of its `palette` entry |
| `offset` | `{"offset": int}` | The entry's own bytes at `offset`, in the owning file's coordinate space (§5.5). Slice: its parent file; nested slice: the root file. Composite: the file of its first piece that names an entry. Under an owner that reorders or decompresses, the colors are read from its buffer; an edit is written through the owner's own write (view-only where the owner cannot write) |
| `entry` | `{"entry": entry ref, "offset": int}` | Another entry's resolved data at `offset` |
| `emulator` | `{"path": path, "offset": int}` | Emulator save state. `offset` is written but ignored: the palette location and console codec are re-detected on load |

- Color codec: `session.palette_preset_id`, except `emulator`, where the detected console decides.
- Read precedence when keys are mixed: `colors` → `path` → `entry` → `offset`.
- Any unparseable color in `colors`: the whole object is ignored (default palette).
- `entry` mode: never on a `palette` entry. Valid source: any other entry that can be shown (not a `bookmark`), has `content_kind` `"pixels"`, and is not this entry — a `palette` entry and its slices qualify. Otherwise the default palette is used.
- Missing `file`/`emulator` file: default palette is used; the reference is kept and re-written on save.

### 5.14 Tilemap keys

Written only when `content_kind` is `"tilemap"`. Read on any `file`/`slice` record; a non-tilemap entry drops them on the next save.

| Key | Type | Default | Written | Meaning |
|---|---|---|---|---|
| `tilemap_preset_id` | id | `preset.tilemap.snes-bg` | when set | Cell format preset |
| `tile_source` | object | unbound | when bound | Entry supplying the tiles |
| `sprite_size_pair` | `[int, int]` | unset | omitted when unset | Sprite map: the two subsprite sizes, in tiles, selected by the size bit. Both > 0; otherwise unset |

`tile_source`:

| Key | Type | Default | Written | Meaning |
|---|---|---|---|---|
| `mode` | string | — | always | `"entry"`. `"none"` or unknown = unbound |
| `entry_index` | entry ref | `-1` | always | Tile source entry |
| `base_index` | int | `0` | omitted at 0 | Added to the index before it names anything, in the index's unit: index N draws tile (or cell) `base_index + N`; under ordinal addressing the first of unit `base_index + N` (a metatile or stamp). Signed. Version ≤ 6: counted tiles or cells in both addressings (§3) |
| `addressing` | string | unset | omitted when unset | `"corner"`: an index names its unit's first tile or cell. `"ordinal"`: an index counts units. Overrides the cell format's. Unknown = unset |

- Valid source: a `pixels` entry, or a `tilemap` entry whose own chain of `tile_source` bindings does not loop back. Never a `bookmark`, never itself.
- Unresolvable `entry_index`: the tilemap opens unbound.

## 6. Load behavior

| Condition | Result |
|---|---|
| Record not an object, or unusable `path` | Record skipped and named in an alert on open; still counted for entry refs. The next save writes the project without it |
| Referenced data file missing | Entry listed and flagged; document UI disabled until relocated |
| Any file of a multi-file region missing | Entry unloadable until relocated |
| External palette file missing | Default palette; reference kept |
| Unknown id | §2.5 |
| `current` names a `bookmark` | `current` = `null` |
| Documents | Not read from disk until the entry is first shown |

## 7. Clipboard form

Copying entries places the same Entry records on the clipboard.

| Property | Value |
|---|---|
| MIME type (entries) | `application/x-celpix-entries` |
| MIME type (Copy Inputs) | `application/x-celpix-inputs` |
| Envelope | `{"version": 1, "session": string, "entries": [Entry, ...]}` |
| Envelope for Copy Inputs | `{"version": 1, "session": string, "inputs": {…}}` (§5.10 shape) |
| `version` | Clipboard version, independent of the project version. Any other value: nothing to paste |
| `session` | Token identifying the editor process that copied |
| Paths | Absolute, `/` separators |
| Extra key per Entry | `source_index`: the record's position in the list it was copied from |
| Extra key per `slice` / `bookmark` | `parent_depth`: 0 = cut from a `file` / `palette`; *n* = its parent slice is *n* slices below the file. Missing: 1 when `parent` is `"slice"`, else 0 |
| Entry refs | Positions in the source list. Resolved against other records of the same payload via `source_index`; in the same process, against the still-open entry; otherwise dropped |

## 8. Example

```json
{
  "version": 7,
  "current": 1,
  "entries": [
    {
      "kind": "file",
      "name": "game.sfc",
      "path": "roms/game.sfc",
      "container_id": "container.copier-header",
      "session": {
        "pixel_preset_id": "preset.pixel.snes-4bpp",
        "palette_preset_id": "preset.palette.bgr555",
        "palette_mode": "file",
        "compression_id": "compression.none"
      },
      "view": {
        "columns": 16,
        "rows": 16,
        "palette_row": 8,
        "offset": 4096,
        "byte_nudge": 0,
        "block_columns": 1,
        "block_rows": 1,
        "block_order": "row",
        "two_dimensional": false,
        "bitmap_width": 0
      },
      "palette": {
        "path": "roms/game.pal",
        "offset": 0
      }
    },
    {
      "kind": "slice",
      "name": "Title tiles",
      "path": "roms/game.sfc",
      "slice_offset": 1048576,
      "slice_length": 24576,
      "compression_id": "compression.lz2",
      "font": {
        "use": true,
        "base": 32,
        "chars": "ABCDEFGHIJKLMNOPQRSTUVWXYZ",
        "codes": [
          { "code": 26, "text": "th" },
          { "code": 254, "name": "line-break", "role": "break" }
        ]
      },
      "session": {
        "pixel_preset_id": "preset.pixel.snes-4bpp",
        "palette_preset_id": "preset.palette.bgr555",
        "palette_mode": "custom",
        "compression_id": "compression.none"
      },
      "view": {
        "columns": 16,
        "rows": 8,
        "palette_row": 0,
        "offset": 0,
        "byte_nudge": 0,
        "block_columns": 2,
        "block_rows": 2,
        "block_order": "row",
        "two_dimensional": false,
        "bitmap_width": 0
      },
      "palette": {
        "colors": ["#FF000000", "#FFFFFFFF", "#FFB040A0"]
      }
    },
    {
      "kind": "slice",
      "name": "Title map",
      "path": "roms/game.sfc",
      "slice_offset": 1073152,
      "slice_length": 2048,
      "compression_id": "compression.none",
      "content_kind": "tilemap",
      "tilemap_preset_id": "preset.tilemap.snes-bg",
      "tile_source": { "mode": "entry", "entry_index": 1, "base_index": -256 },
      "session": {
        "pixel_preset_id": "preset.pixel.snes-4bpp",
        "palette_preset_id": "preset.palette.bgr555",
        "palette_mode": "entry",
        "compression_id": "compression.none"
      },
      "view": {
        "columns": 32,
        "rows": 32,
        "palette_row": 0,
        "offset": 0,
        "byte_nudge": 0,
        "block_columns": 1,
        "block_rows": 1,
        "block_order": "row",
        "two_dimensional": false,
        "bitmap_width": 0,
        "transparent_zero": true
      },
      "palette": { "entry": 5, "offset": 0 }
    },
    {
      "kind": "bookmark",
      "name": "$91:8000",
      "path": "roms/game.sfc",
      "offset": 1146880,
      "session": {
        "pixel_preset_id": "preset.pixel.snes-4bpp",
        "palette_preset_id": "preset.palette.bgr555",
        "palette_mode": "offset",
        "compression_id": "compression.none"
      },
      "view": {
        "columns": 16,
        "rows": 16,
        "palette_row": 3,
        "offset": 0,
        "byte_nudge": 0,
        "block_columns": 1,
        "block_rows": 1,
        "block_order": "row",
        "two_dimensional": false,
        "bitmap_width": 0
      },
      "palette": { "offset": 231234 }
    },
    {
      "kind": "palette",
      "name": "game.pal",
      "path": "roms/game.pal",
      "palette_preset_id": "preset.palette.bgr555"
    },
    {
      "kind": "composite",
      "name": "CGRAM",
      "pieces": [
        { "entry_index": 0, "offset": 1200128, "length": 256 },
        { "length": 256 }
      ],
      "session": {
        "pixel_preset_id": "preset.pixel.snes-4bpp",
        "palette_preset_id": "preset.palette.bgr555",
        "palette_mode": "default",
        "compression_id": "compression.none"
      }
    }
  ],
  "pixel_aspect": [8, 7]
}
```
