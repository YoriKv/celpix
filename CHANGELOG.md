# Changelog

## v1.2.30 - unreleased

- Native Windows ARM build
- --export and --import command line options for automation
- Fixed importing and copy pasting index PNGs
- Added reshapes: PSP swizzled, 3DS tiled, GameCube/Wii blocks and whole-texture Morton order
- Fixes to Windows palette files (RIFF .pal)
- Exported file names keep non-English letters, avoid Windows reserved names, and no longer conflict when case is the only difference
- Fixed Dreamcast PVR textures drawing mirrored across the diagonal
- A format missing because refresh fixed
- Various other bug fixes

## v1.2.29 - 2026-12-18

- Transparent 0 is now a shared setting on the top toolbar, transparent shows as a checkerboard
- Pasted and imported images correctly match transparency when transparent 0 is on
- PNG export with Transparent 0 keeps color 0's RGB with zero alpha
- A few more fixes related to palette row and copy/paste/import

## v1.2.28 - 2026-12-12

- Copying tilemap cells also puts their pixels into the system clipboard
- Fixed a crash when dragging a tilemap row in the Files list

## v1.2.27 - 2026-12-09

- Added folders functionality to the Files list
- A blank run in a composite view can now pad up to a set position

## v1.2.26 - 2026-12-07

- Added Middle-button drag pan in addition to space+drag

## v1.2.25 - 2026-12-06

- Palette offset now has a full set of step buttons

## v1.2.24 - 2026-12-06

- Detect button beside Bitmap Width guesses a 2D bitmap's width using heuristics

## v1.2.23 - 2026-11-28

- Better UI for editing palette row of tilemaps

## v1.2.22 - 2026-11-28

- Fixed a bug when making edits to several compressed slices sharing one stream

## v1.2.21 - 2026-11-21

- Drag-selecting tiles past the edge of the view now scrolls

## v1.2.20 - 2026-11-11

- Fixed Debian crash

## v1.2.19 - 2026-11-10

- Native Debian package (`.deb`) for Debian 13 and newer

## v1.2.18 - 2026-11-04

- SMB public sample project and some fixes related to that
- Slices over the same bytes no longer undo each other's edits when written
- Slices outside an iNES cart's CHR ROM can be written

## v1.2.17 - 2026-10-30

- Game Gear palette preset (BGR444, 12-bit) under Sega
- Emulator State palettes read Mesen Master System and Game Gear save states

## v1.2.16 - 2026-10-24

- Lots of improvements to compression, scan, and smart scan
- Added the To Slice button back in
- Edit spritemap improvements
- New file fix for spritemaps
- Copy/Paste View Settings carries a sprite map's frame box

## v1.2.15 - 2026-10-22

- Added the N64 TLUT palette presets: RGBA16 (RGBA5551 big-endian) and IA16 (intensity+alpha, big-endian)
- Don't show edits that a compression refused
- Navigate -> Auto Focus View to be able to toggle auto focus
- Sprite editing functionality
- Edits and undo on large projects sped up
- Undo navigation (where the view jumps to on an undo) improved

## v1.2.14 - 2026-10-18

- Fixed some sprite and animation issues in OBX/OBZ/SPR
- Added zlib compression
- Fixed an issue with bitmap rendering

## v1.2.13 - 2026-10-17

- Linux build AppImage improvements

## v1.2.12 - 2026-10-16

- Added Subset to Edit Palette which lets you select individual colors

## v1.2.11 - 2026-10-16

- Sprite record presets can read a size code and added offsets to bit field
- A sprite preset that states its size pair hides the Sm/Lg inputs
- Added a wikie page for example plugins

## v1.2.10 - 2026-10-14

- Jump to source changes rows/cols as well now

## v1.2.9 - 2026-10-14

- Edit Palette… added to View as Palette/Swatch view.
- Added Jump to Source on the palette dock.
- Jump to Source on a slice now gives the file the slice's Cols and Rows.

## v1.2.8 - 2026-10-13

- Bitmap width now finds tile sizes better.
- Edit Palette… on the palette dock with a few options. Undo and preview supported.
- Replace Color pixel tool. Replaces every pixel of the clicked color in the view.
- PS2 GS swizzle reshapes. Read and edit 4bpp/8bpp PS2 textures stored in GS-memory order.

## v1.2.7 - 2026-10-10

- More fine grained palette offset control (hold ctrl or shift for big jumps)
- Copy/Paste View Settings (Ctrl+Shift+C/V)
- Move to Previous/Next File (Ctrl+Shift+Up/Down)
- Copying and pasting a whole palette row is now Ctrl+Alt+C/V
- Importing a new file uses the current view's settings if able
- Added a search box to shortcuts

## v1.2.6 - 2026-10-09

- Added compression and reshape to all file types
- Added a compression dropdown for tilemap views and tilemap preview
- Lots of small fixes

## v1.2.5 - 2026-10-09

- Fixed Write putting old pixels back where an Offset palette's window overlaps the graphic

## v1.2.4 - 2026-10-05

- Added PS2 CLUT palette format with 0x80 as max alpha

## v1.2.3 - 2026-09-30

- Big code review and re-org, lots of small fixes

## v1.2.2 - 2026-09-30

- Import from PNG works on tilemaps

## v1.2.1 - 2026-09-30

- Tooltip, shortcuts, and other text updates
- Lots more tilemap fixes

## v1.2.0 - 2026-09-29

- Added tilemap *Index unit* that allows a tilemap to switch between indexing cells or whole records (stampes/metatiles/etc)
- Reworked the entire tilemap pathway to support switching index types
- Added `record_header`: allows skipping a header start of each record that come before its stamp
- New and Edit Slice can Match parent size, slice sizes itself to its parent automatically
- Fixed the Edit Slice dialog inputs display text
- Fixed performance on big projects
- Lots of other fixes and improvements to how/where warnings and errors show up

## v1.1.7 - 2026-09-29

- Added LZW compression with input parameters for lzw variants
- Added GBDK LZ, GBDK RLE and ZX0 compression (Game Boy, Master System and Z80 homebrew)
- Added GBA/NDS BIOS RLE, Huffman and 8/16-bit diff filter compression
- Added enum/choice inputs to plugin input types
- Added nested slices, a decompressed slice can be further sliced
- Added a row-order one-byte stamp table preset (`stamp-table-8bit-row`)
- Lots of fixes

## v1.1.6 - 2026-09-27

- Fixed Kosinski and Kosinski+ compress stage to be more efficient
- Added a shared core for some LZ based compression algorithms
- Container for header checksum repair of Mega Drive / Genesis ROMs
- Fixed a tilemap drawn through another tilemap ignoring its own `cell_tiles`:
  a 2x2 cell now draws a 2x2 block of the source map's cells
- Fixed a malformed piece in a hand-edited composite view drawing the project's
  first entry instead of a blank run
- Added base tile offset option to a tilemap using another tilemap as a source
- A tilemap can draw through a chain of tilemaps of any depth instead of being limited
  to two
- Added Jump to Source to a composite view's right click menu that jumps to each piece
  of the composite
- A tilemap format can declare `cell_column_stride` to support col major order
- Fixed a CHR-RAM NES cart warning
- NES 2.0 headers' extended PRG/CHR sizes are read, so large carts find their CHR
- Added Sega 32-byte tile mask compression (Mega Drive: Phantasy Star II, Super League)
- Split-part joins are now a reshape preset engine, so different split-parts join
  presets can be a single `.toml` file
- Better support for stamp based tilemaps
- Tilemap cells can take palette rows, flips or bank bits from a separate array
  in the ROM via `side_fields`, bound as an input of the entry
- A bunch of other various fixes for tilemaps

## v1.1.5 - 2026-09-24

- New Sega (Mega Drive) compression formats: Kosinski moduled, Kosinski+, Comper,
  ComperX, Saxman and Konami LZKN1, with moduled variants, tested against mdcomp

## v1.1.4 - 2026-09-24

- Sprite record presets can set a fixed piece size (`subsprite_tiles`), used
  for SNES OAM tables of 16x16 objects
- Better error handling on entries (plugins, files missing, etc)

## v1.1.3 - 2026-09-22

- Palette files can now be opened as swatches and sliced
- Project version 5 due to project format changes
- Fixed a few render issues

## v1.1.2 - 2026-09-22

- Edit Slice can resize a compressed slice
- File ▸ Reload From Disk to re-read files changed externally
- Automatic file reload detection

## v1.1.1 - 2026-09-21

- Improved pickers for composite view add source and palette entry source
- "New Composite View" in the files panel right click menu, starting from the clicked row or selection
- Files panel right click menu reorganized
- Various other composite view fixes

## v1.1.0 - 2026-09-21

- Composite views can now be used as a palette
- Opening a composite view opens the files its pieces are cut from
- Export gif or png sequence from animation viewer
- Export pngs with transparency if "Transparent 0" is checked
- Added size header option to RLE compression
- More options for sprite record presets
- Removed $ and 0x prefixes from address/offset inputs, they'll still parse correctly
  if pasted in
- Project version 4 due to project format changes
- Some SNES and NES codec improvements
- Plugin examples updated
- Better pipeline errors
- Fixes and improvements to plugins across the board

## v1.0.4 - 2026-09-20

- SNES ROM container that automatically fixes the internal header's checksum
- Cols picks how a tilemap's pages sit side by side when there are multiple pages
- More codec fixes
- A few more small fixes

## v1.0.3 - 2026-09-20

- Compress & Reshape plugin type, allows combining a compression & reshape plugin
- File ▸ New Compress & Reshape Plugin… creates a custom compression & reshape plugin
  local to the current project
- Running sum reshape, usually used with compression

## v1.0.2 - 2026-09-19

- Command line options, mostly for opening files
- Fontmap small fixes

## v1.0.1 - 2026-09-18

- Undo fixes
- Button colors fixes
- Other small bug fixes

## v1.0.0 - 2026-09-18

- 1.0 release
- Export from multi-select

## v0.5.27 - 2026-09-17

- Konami LZ compression, both the 1 kb and 4 kb variants
- Capcom 8-byte mask RLE compression (SNES)
- Generic 8-bit index tilemap format

## v0.5.26 - 2026-09-17

- Koei LZ compression (SNES)

## v0.5.25 - 2026-09-16

- Added smart scan, a heuristic based scan for compressed graphics

## v0.5.24 - 2026-09-16

- LZ4W and aPLib compression (from SGDK)
- Boolean checkbox plugin inputs

## v0.5.23 - 2026-09-16

- "View as palette" feature. View ROM data interpreted as a palette to make
  it easier to find palette data
- Stamp tilemap plugin stride is not its own parameters instead of using cols
- A plugin example for plugin inputs
- A few cleanup fixes
- More undo stack fixes

## v0.5.22 - 2026-09-15

- Added plugin inputs that allow a plugin to be configurable, mostly used
  for plugins that reference other parts of the ROM for tables
- The Slice dialog can edit its codec's inputs, from a button beside its own
  compression picker
- More sega compression formats
- Expanded reshape plugin, added `reshape.split-words-2x2-clockwise`
- Added `column_major` to tilemap formats
- More things added to the undo stack
- Various fixes

## v0.5.21 - 2026-09-14

- Built-in D88 floppy disk image container (.d88/.d77 and relatives)

## v0.5.20 - 2026-09-12

- Fix composite view editing

## v0.5.19 - 2026-09-11

- Lots of composite view fixes

## v0.5.18 - 2026-09-02

- New File (Ctrl+Shift+N) creates a blank pixel, palette or tilemap file using
  the provided settings and size
- Edit File Container can resize files now
- New light/dark fusion theme
- Improved icons

## v0.5.17 - 2026-09-01

- Improved hex viewer
- Added README screenshots

## v0.5.16 - 2026-09-01

- Added SNES RLE1 and RLE 2 compression algorithms
- Cleaned up pixel and tilemap format names
- Unified naming of subpalette/palette row to just palette row everywhere
- Project version migration added

## v0.5.15 - 2026-08-31

- Performance improvements on large projects

## v0.5.14 - 2026-08-31

- More tilemap properties editing improvements and cleanup

## v0.5.13 - 2026-08-31

- Tilemap properties are now editable both in place and when placing tiles
- Some more tilemap fixes

## v0.5.12 - 2026-08-31

- Edit tiles previews the selected tile or stamp
- Right click drag in edit tile mode to select a stamp for placement. Works in both the canvas and tile source
- Fixes for stamp based tilemaps
- Cleand up S-CG-CAD tilemap format naming

## v0.5.11 - 2026-08-28

- Files list multi-select for move up/down and delete
- Canvas zoom is app-wide instead of per file
- Fixes

## v0.5.10 - 2026-08-14

- Added a filter box in the files list
- Added Pixel Aspect setting for rendering 2:1 and other pixel aspect ratios
- New composite views to model composite VRAM
- Lots of fontmap work improvements and fixes

## v0.5.9 - 2026-08-12

- More fontmap fixes

## v0.5.8 - 2026-08-12

- Fixed Refresh Plugins breaking tilemaps

## v0.5.7 - 2026-08-12

- Even more example plugin cleanup

## v0.5.6 - 2026-08-12

- Clean up comments on all plugin examples

## v0.5.5 - 2026-08-12

- Sort files and slices by name, offset, type
- Lots of updates and fixes to both the functionality and ui of font maps

## v0.5.4 - 2026-08-11

- Reorder slices, as well as cut/copy/paste/duplicate
- Added snes 16x16 tilemap format
- Lots of fontmap cleanup
- Lots of other various fixes and cleanups

## v0.5.3 - 2026-08-10

- **Subsprites window** (View -> Subsprites): separate window for displaying
  the subsprites of a sprite map
- **Bit layouts in presets**: any plugin config or preset that requires decoding
  bits can now specify how via a bit layout (ex: `vhop ppii iiii iiii`)
- Lots of fontmap and tilemap fixes
- Tooltips and shortcuts cleaned up and updated

## v0.5.2 - 2026-08-10

- Improved fontmap support, new alphabet editor build into the UI

## v0.5.1 - 2026-08-10

- Big cleanup pass on all code, plugins, and comments

## v0.5.0 - 2026-08-09

- **Fontmaps**: experimental support for "Fontmaps" which will theoretically be
  a universal string editing system for tile based fonts
- **New formats**: Nemesis, Enigma, Kosinski, SLZ16 and SLZ24 compression
- **Pixel editing on sprite objects**: added
- **Searchable, grouped format pickers**: cleaner and easier to use
- **Project plugins**: local to project plugin support
- Windows remember their layout
- Various fixes

## v0.4.9 - 2026-08-08

- Local build support: `packaging/build.py`
- Various fixes

## v0.4.8 - 2026-08-06

- **SNES LZ1/LZ2 variants**: byte-identical encoders alongside "improved"
  variants that pack tighter and still decompress accurately
- Various fixes

## v0.4.7 - 2026-08-04

- **New formats**: PlayStation TIM textures (all four depths), GBA/NDS BIOS LZ77
  compression, TPL palettes, PlayStation 4bpp/8bpp tiles, and a 128-wide 8bpp
  linear bitmap
- Animation player panning
- Various fixes

## v0.4.6 - 2026-08-03

- **Pixel editing on a tilemap**: the drawing tools work on the map itself, and
  the edit lands in the tile bank it is bound to
- **Animation player** (View ▸ Animation): sprite files play their stored
  animation sequences in a window of their own
- **Compression**: better-packing variants of the LZ algorithms alongside their
  byte-exact implementations
- Various fixes

## v0.4.5 - 2026-07-31

- **Palette rows**: unified palette row pin and tilemap palette row selection
- **Formats**: more tile and palette formats
- Various fixes

## v0.4.4 - 2026-07-31

- **View toggles**: Show Pinned Palette Colors and Show Pinned Palette Rows are
  stored in user preferences
- **Base Palette Row** applies to tile banks as well as maps, from the palette
  panel
- **Palette ▸ Wrap Palette Rows** (off by default): a row pushed off one end of
  the palette comes back on at the other
- **Plugin examples**: refreshed, with a more uniform naming scheme
- Various fixes

## v0.4.3 - 2026-07-31

- **Tilemaps**: improvements across the board

## v0.4.2 - 2026-07-30

- **File Container**: info popup describing the container
- **Tilemaps**: Tile source panel and edit tiles mode
- **Tile Source panel**: Ctrl+wheel zoom, hold-space panning, a Set Base Tile
  button, grid lines every 16 tiles, and the sheet reads in the selected cell's
  palette row
- Tooltip cleanup pass
- Various fixes

## v0.4.1 - 2026-07-30

- 0.5 zoom level
- Various fixes

## v0.4.0 - 2026-07-30

- **Back / Forward navigation** like a browser's: `Alt+Left` / `Alt+Right`, the
  mouse's back/forward buttons, or the Navigate menu. The tilemap bar's Tiles
  picker has a jump button to the entry the map draws from
- **Zoom 0.5**: a half-size zoom for reading a whole file or sprite sheet at
  once, remembered with the project
- **Tilemaps**: extensive tilemap support with custom containers, tilemap tools,
  and a complete set of SNES tilemap formats (CGX/SCR/OBJ/PNL/MAP), sprite maps
  as a sub-type, all plugin-based. **Still experimental**
- **View ▸ Show Tile IDs**: numbers each cell with the tile it names, in hex
- Ctrl while dragging a file in prompts for the type to import it as
- `.col` palette support, and palette entries can be renamed from the Files list
- Various fixes

## v0.3.5 - 2026-07-28

- **Compression**: LZSS (4 KiB ring, size-prefixed), PRS (Sega LZ + RLE), and
  PowerVR (Dreamcast) textures
- **Presets**: ARGB4444
- **View ▸ Entire File**: show the whole file at once instead of a row window.
  Editing performance on large files will be poor

## v0.3.4 - 2026-07-27

- Highlight for the currently viewed file
- Various fixes

## v0.3.3 - 2026-07-27

- **Dark Mode**
- **Palette**: pinned palette regions — pin tiles to a palette row and keep that
  value through global palette changes — plus cleaner palette imports and format
  selection
- Right-click menu and menu bar cleanup

## v0.3.2 - 2026-07-27

- **Grid**: more grid settings, improved visuals, and grid saved to preferences
- **Reshape presets**: more presets and plugin kinds, covering a wider variety of
  MAME graphics
- **Open Recent** in the File menu
- Various fixes

## v0.3.1 - 2026-07-27

- Various fixes

## v0.3.0 - 2026-07-27

- **Reshape stage**: byte reordering and split bitplanes, configurable under
  `Edit File Container`
- **Files**: support for several component ROMs appended into one file, with
  renaming and Move Up/Down (`Shift+Up`/`Shift+Down`)
- **Containers**: auto-detection from magic bytes or extension
- **Rearrange tool**: rotate tiles and blocks
- **Navigation**: improved block-mode navigation
- **Plugins**: an example per config-based plugin engine, data-LUT reshape
  plugins for scrambled values, byte-swapped word reshape for MAME's
  `ROM_LOAD16_WORD_SWAP`, and a plugin-folder README
- Keyboard mnemonics on all menus, and right-click Show in File Manager
- Various fixes

## v0.2.5 - 2026-07-25

- **Performance**: large improvement pass
- **Shortcuts**: `H`/`V` flip and `C`/`X` rotate from the transform bar, `Shift`
  for the block transforms, `R` for the rearrange tool and `Shift+R` to swap its
  view
- Various fixes

## v0.2.4 - 2026-07-24

- **Rearrange tool**: drag and mirror tiles into a readable order for editing,
  without changing the file
- **Compression**: PackBits (TIFF / ILBM / MacPaint)
- **Bitmap Width**: view data of any pixel width without shearing
- Various fixes

## v0.2.3 - 2026-07-24

- Undo/redo and palette grid cleanup
- Various fixes

## v0.2.2 - 2026-07-24

- Help menu, readme, and name change (celPix)

## v0.2.1 - 2026-07-24

- Improved layout
- Various fixes

## v0.2.0 - 2026-07-24

- **Pixel editing mode**: a full pixel editing mode with drawing tools, cut /
  copy / paste, and transforms
- **Canvas navigation**: Ctrl+scrollwheel zoom and hold space to pan
- **Flip and rotate transforms**: a toolbar with tile- and block-based
  flip/rotate
- **File palettes**: cleaner file palette workflow
- **Tooltips**: expanded, on labels as well as inputs
- Various fixes

## v0.1.0 - 2026-07-23

- **Color palette editing**: edit colors and write them back to file/offset
- **Cut/Copy/Paste pixels**: inside the application and to/from external editors,
  with a rectangle selection mode
- **Export to PNG**: export files and slices as images
- **Import from PNG**: to the tile selection position, from indexed or RGB PNGs,
  including drag and drop
- **Palette files**: shown in the Files list, each remembering the color format
  it was last read with
- **Palette from Emulator**: save-state palette import for modern emulators
- Various fixes

## v0.0.6 - 2026-07-22

- **Files panel browsing**: bookmarks, slices and bookmarks sorted by offset, and
  icons to tell them apart
- **Hex panel**: raw hex dump alongside the pixels
- **Undo/Redo**: full undo/redo stack
- **Tile arrangement**: a picker of named arrangement presets
- **Emulator state palette**: import the live palette from an emulator save state
- View and grid improvements

## v0.0.5 - 2026-07-22

- Rapidly switching pixel formats keeps the position
- When the stream ends mid-row, the rest of the row shows the neutral background
- Various fixes

## v0.0.4 - 2026-07-22

- **Projects**: save and reopen a session as a `.celpix` file
- **Open multiple files with slices**: a Files dock holds several open files, and
  offset+length regions (raw or compressed) edit and write back into the parent
- **More SNES hardware support**: Mode 7 pixel/map split, direct-color and 2bpp
  presets, and an interleaved-ROM reader
- **Konami RLE**: full round trip, with two variants

## v0.0.3 - 2026-07-21

- **macOS builds for Intel Macs**: separate Apple Silicon and Intel apps
  (macOS 13 or later)

## v0.0.2 - 2026-07-21

- **Address mapping**: LoROM/HiROM presets in both anchor conventions with mirror
  folding, plus ExHiROM and ExLoROM for >4 MB carts
- **SNES LZ compression**: LZ1, LZ2 and LZ16, decompress and recompress
- **Decompression preview overlay**: live-previews the current view window
  decompressed while the main view keeps showing raw bytes, with Jump to Next and
  Scan for finding more compressed graphics
- **Header skip**: hide a file header so offsets line up with the ROM proper

## v0.0.1 - 2026-07-21

- **First release**: a cross-platform (Windows/Linux/macOS) retro-graphics tile
  viewer built on Python + PySide6, MIT-licensed, with packaged builds
- **Plugin pipeline**: strictly-linear pixel and palette pathways where every
  stage is a plugin — drop-in TOML presets and Python code plugins with a trust
  prompt, plugin-folder discovery, and F5 hot-reload
- **Broad format support**: planar, packed, chunky and direct-color tile formats;
  mask-based and fixed hardware palettes; little- and big-endian variants
- **Containers & compression**: iNES header skip, Sega `.smd` deinterleave, and
  view-only Konami NES RLE decompression
- **Windowed viewing of files of any size**: only the visible tile window is
  decoded; drag & drop to open; partial-tile files load fine; byte-identical
  save-back
- **Navigation**: tile/row/page stepping, a byte nudge (+B/−B/0B) for realigning
  off-grid graphics, a byte-exact offset box with bank-address formats (SNES
  LoROM/HiROM, GB, GBA, PCE) alongside flat hex, a file-position scrollbar, and a
  View menu listing every shortcut
- **Palette workflow**: a dockable swatch-grid panel with subpalette-aware
  selection, readout and keyboard stepping; palette sources Custom / File /
  Offset, including Load from Selection (P) for palettes embedded in the pixel
  file
