# Twm3 - Photo

Find and remove hidden metadata from photos, videos and PDFs — entirely on
your own computer. Nothing is ever uploaded anywhere.

![Twm3 - Photo screenshot](docs/screenshot.png)

## Why this matters

Most photos carry far more than you'd expect: the exact GPS coordinates
where they were taken, the make/model and serial number of the device, the
software used, the author's name, and sometimes a hidden thumbnail of the
*original, uncropped* picture. Posting such a file online can reveal your
home address, your device, or more — without you ever seeing it.

## Supported files

| Type | Formats |
|---|---|
| Images | JPEG, PNG, WebP, TIFF, GIF, BMP, HEIC/HEIF/AVIF |
| Video | MP4, MOV, M4V, 3GP |
| Documents | PDF |

## Features

- **Scan** any number of files or a whole folder (with subfolders) at once
- Groups every finding into clear categories: **GPS location**, **device /
  software**, **dates**, **author / copyright**, and **extras** (thumbnails,
  XMP/IPTC, AI-generation data, hidden PDF data, data appended after the file)
- A **risk level** (High / Medium / Low / Clean) for every file, so you can
  spot what matters first
- **Clean** selectively — remove just the GPS data, say, and keep the rest —
  or strip everything in one pass
- **Images are never re-encoded**: cleaning edits the file's metadata blocks
  directly, so the pixels stay bit-for-bit identical and there is no quality
  loss. Videos are handled the same way — the video/audio streams are never
  re-encoded, only the metadata atoms are blanked
- An option to **keep the photo's orientation** even after a full clean, so
  it doesn't appear sideways
- **Originals are never modified** — cleaning always writes a new copy
- Built-in GPS link to Google Maps / OpenStreetMap for any file that has a
  location
- Export a full report as HTML (styled, shareable), CSV, or JSON

## How to use

1. **Add files** or **Add folder** (toggle **Include subfolders** for a
   recursive scan).
2. Watch the scan finish — each file gets a risk badge and a one-line
   summary of what was found.
3. Press **Details** on any file to see every metadata field, or the GPS
   link to open it on a map.
4. Choose which categories to remove (GPS, Device, Dates, Author, Extras)
   with the switches, then:
   - **Clean this file** (from Details), or
   - Tick files and press **Clean selected**, or
   - **Clean all**.
5. Pick a destination folder — cleaned copies are saved there with a
   `_clean` suffix; your originals are untouched.
6. **Export report** to save everything as HTML, CSV, or JSON.

### Keyboard shortcuts

| Shortcut | Action |
|---|---|
| `Ctrl+E` | Export report |
| `Esc` | Stop the current scan |

## Requirements

- Python 3.10 or newer (Windows, macOS, or Linux)
- The packages in `requirements.txt`

## Run from source

```bash
pip install -r requirements.txt
python app.py
```

## Build a Windows .exe

Place `icon.ico` next to `app.py` (optional), then run:

```bat
build.bat
```

This installs the requirements and builds `dist\Twm3-Photo.exe` with
PyInstaller. Run `build.bat debug` instead to get a build with a console
window, useful while testing.

## Project files

| File | Purpose |
|---|---|
| `app.py` | The GUI (customtkinter) |
| `photo_engine.py` | Reads and cleans metadata for every supported format |
| `tools_photo.py` | Risk levels, config, and the HTML/CSV/JSON report builders |
| `build.bat` | One-click Windows build script |

Settings are stored in `%APPDATA%\Twm3-Photo\` (Windows) or the equivalent
user config directory on other platforms.

## Notes on cleaning

- JPEG/PNG/WebP/HEIC: the file's internal structure is edited directly —
  the compressed image data is copied byte-for-byte, so there is **no
  re-encoding and no quality loss**.
- MP4/MOV: metadata atoms are overwritten with filler in place; the file
  stays the exact same size and the video/audio streams are untouched.
- TIFF and PDF cleaning currently remove **all** metadata in one pass
  (selective category removal isn't available for these two formats yet).
- GIF and BMP carry no metadata this tool can usefully remove, so they're
  scan-only.

## License

MIT — see [LICENSE](LICENSE).
