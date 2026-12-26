# celPix

**celPix** is a cross-platform graphics viewer and editor for romhacking and research.
It supports a variety of formats, including compression, and has a full plugin
system with examples to extend to custom and rarer formats.

If you run into issues or have questions. Submit a github issue or reach out to me (Epi)
on Discord through the https://romhack.ing/ Discord server.

celPix is built on Python + Qt (PySide6) and runs on Windows, macOS, and Linux.

| | | |
|:-:|:-:|:-:|
| [![Pixel formats & editing](screenshots/cel_1.png)](screenshots/cel_1.png) | [![Tilemaps](screenshots/cel_2.png)](screenshots/cel_2.png) | [![Prototype & leak research](screenshots/cel_3.png)](screenshots/cel_3.png) |
| Pixel formats & editing | Tilemaps | Prototype & leak research |
| [![Slices & pixel editing](screenshots/cel_4.png)](screenshots/cel_4.png) | [![Containers & project plugins](screenshots/cel_5.png)](screenshots/cel_5.png) | [![Reshaping, & slices](screenshots/cel_6.png)](screenshots/cel_6.png) |
| Slices & pixel editing | Containers & project plugins | Reshaping & slices |

## Features

- **Supported formats** - a wide variety of pixel and palette formats, covering
  the full set of formats supported by existing tools (YY-CHR, etc).
- **Compression** - SNES LZ1/LZ2/LZ16, Konami RLE, PackBits, LZSS, GBA/NDS BIOS
  LZ77/RLE/Huffman, Sega's Nemesis/Enigma/Kosinski, and more. A decompressed preview overlay
  and support for editing decompressed pixel data.
- **Containers & Reshaping** - support for appending multiple files together and then a variety of byte "reshaping" plugins such as merging split ROM chips, deinterleaving, reversing bit order, etc
- **Editing** - full set of editing tools with undo/redo, copy/paste/etc internally
  and to external editors.
- **Tilemaps** - full set of tools for working with tilemaps and a plugin format to
  define how tile data is parsed. Uses a provided pixel source as a list of tiles
  that it indexes into.
- **Spritemaps** - a subtype of tilemaps that is used for rendering sprites and animations.
- **Fontmaps** - a subtype of tilemaps that reads and edits a ROM's strings,
  rendering them using a font bitmap for preview.
- **Import & export** - PNG import/export supporting both indexed and RGB.
- **Files, slices, and bookmarks** - edit multiple files at once, create bookmarks
  to quickly jump to different offsets and settings, create slices to work on
  individual graphics files out of a larger ROM file with saved settings.
- **Plugin system** - extensive plugin support for pixel formats, palette formats,
  compression, etc. Full custom python code and config file based for more
  templateable formats.
- **Projects** - session can be saved as a `.celpix` file and picked up later.

## Getting Started

### Install

Grab the build for your platform from the [Releases page](https://github.com/YoriKv/celpix/releases), unpack and run, no installer.
On Linux, `celpix-x86_64.AppImage` is a single file instead: mark it executable
(`chmod +x celpix-x86_64.AppImage`) and run it. On Debian 13 or newer,
`celpix_<version>_all.deb` installs it as a native package on the system's own
Python and Qt: `sudo apt install ./celpix_<version>_all.deb`.

### First steps

1. **Open a file** - File -> Open pixel data, or drag a ROM/binary onto the window.
2. **Find the graphics** - pick a pixel format preset, then scroll, page through,
   or type in an offset.
3. **Pick the palette** - use the Palette panel to load a palette from an offset
   using an address or Palette from Selection (`P`), from a pal or CGRAM dump
   file, or from emulation state.
4. **Edit** - draw in tile or pixel mode, paste from an external image editor, or
   import a PNG.
5. **Write/Save** - write pixel and palette data back to the original file. Save
   your project session to resume later.

Help -> Shortcuts (`F1`) to view a list of keyboard shortcuts.

Check out the [Getting Started](https://github.com/YoriKv/celpix/wiki/Getting-Started) guides on the wiki.

### Command line

```
celpix                          # open the editor
celpix game.celpix              # open a project
celpix game.sfc tiles.bin       # open one or more files
celpix -t tilemap screen.bin    # -t/--type: pixels, tilemap or palette
celpix --export out game.celpix # export every graphic as PNGs to ./out/
celpix --import out game.celpix # import the edited PNGs and save
celpix --trust-plugins ...      # with --export/--import: approve code plugins
```

A file's format is automatically detected if possible `-t` is for raw data that
can't be auto-detected. `celpix --help` lists every option.

## Thank You

Thanks to the following projects that I used as reference for this tool, and for
the accumulated community knowledge this project represents. No code was copied
or used from these projects directly. Codecs were tested against these other
tools for accuracy where available.

- **[YY-CHR](https://romhack.ing/database/content/entry/ydNw5JQBNs8FWu0CSI9m/yy_chr-net)**
- **[Tile Molester](https://github.com/toruzz/TileMolester)**
- **[MushROMs](https://github.com/bonimy/MushROMs)**
- **[CrystalTile2](https://romhack.ing/database/content/entry/SNNw5JQBNs8FWu0CVJJ2/crystal-tile-2)**
- **[Advynia](https://github.com/KarisaAdvynia/Advynia)**
- **[DreamCompress](https://www.romhacking.net/utilities/1900/)**
- **[SuperFamiconv](https://github.com/Optiroc/SuperFamiconv)**
- **[Tile Layer Pro](https://segaretro.org/Tile_Layer_Pro)**
- **[PSXSDK](https://github.com/nathanhi/psxsdk)**
- **[hcgcad](https://github.com/LuigiBlood/hcgcad)**
- **[MAME](https://github.com/mamedev/mame)**
- **[mdcomp](https://github.com/flamewing/mdcomp)**
- **[Beehive](https://github.com/BigEvilCorporation/Beehive)**
- **[mdtools](https://github.com/sikthehedgehog/mdtools)**
- **[SGDK](https://github.com/Stephane-D/SGDK)**
- **[Koei Decompress](https://romhack.ing/database/content/entry/btNw5JQBNs8FWu0CS5By/koei-decompress)**
- **[GBDK-2020](https://github.com/gbdk-2020/gbdk-2020)**
- **[clownnemesis](https://github.com/Clownacy/clownnemesis)**
- **[konami-compression-tools](https://github.com/vladikcomper/konami-compression-tools)**
- **[bemaniutils](https://github.com/DragonMinded/bemaniutils)**
- **[bmp2tilecompressors](https://github.com/maxim-zhao/bmp2tilecompressors)**

## AI Use Disclaimer

This tool was created with the help of an AI coding agent. All of the code and
some of the tooltips are AI generated, but the design and other aspects of this
project are my own.
