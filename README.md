# Kiln

A small GTK4 disc burner for Linux. Burns audio CDs (with CD-TEXT), data discs and ISO images, and checks the disc afterwards so a burn that silently wrote nothing gets reported as a failure instead of a success.

> **Status: beta.** Erasing, audio CDs (with CD-TEXT and track gaps), data discs, ISO images and saving a disc as an image have all been tested end to end, with verification, on an Optiarc AD-5240S. BIN/CUE burning is not hardware tested yet, and adding a session doesn't work with that drive (Kiln detects and reports it). See the [changelog](CHANGELOG.md) for what is new in 0.2.0.

## Why

Kiln started after Brasero kept failing on an Optiarc AD-5240S drive:

- its `wodim` backend reported successful burns at impossible speeds while the disc stayed blank
- it kept treating a burned, closed CD-RW as blank, so it never offered to erase it before a reburn

Kiln is built around two rules that come from that:

1. **Never trust a cached disc state.** Every check asks the drive directly through libburn.
2. **Never trust "success".** After every burn Kiln reads the disc back before ejecting: every file against its MD5 for data discs, byte for byte for images, and the length of every track for audio CDs.

## Features

- **Audio CD**: drop in any format GStreamer can decode (FLAC, MP3, Ogg, WAV, ...) or an M3U playlist. Album, titles and artists are read from tags and written as CD-TEXT, with a warning on characters CD-TEXT can't store. Tracks can be renamed, dragged into order and removed, with an optional pause between them. A capacity bar shows minutes used against the real disc.
- **Data disc**: files and folders, ISO 9660 with Rock Ridge and Joliet, custom disc name, files over 4 GiB. Optionally leave the disc open and add more sessions later (drive support varies).
- **Disc image**: burn `.iso`, `.img` and BIN/CUE images.
- **Save disc as image**: copy a data disc to an `.iso`, then burn it again.
- **Erase**: quick or full, only offered for rewritable discs.
- **Simulate**: a test burn with the laser off.
- **Copies**: burn another copy straight after a successful burn, or try again after a failed one.
- Pre-flight checks: disc present, writable, fits, 80 minute / 99 track limits, audio only on CDs, enough free space to prepare the audio.
- Rewritable discs that already have data are erased automatically before burning. Automounted discs are unmounted first.
- Failed burns explain common causes in plain words, with the tool output under Details.
- Blocks suspend and logout while a burn is running, asks before closing mid-burn, and sends a notification when a job finishes in the background.
- Preferences for the default speed, ejecting, verification and track pause.
- Every command and its output is logged to `~/.cache/kiln/kiln.log` (rotated at 1 MiB).

## Requirements

- Python 3.10+
- GTK 4 and libadwaita 1.5+ with PyGObject
- GStreamer 1.0 with the base and good plugins (for decoding audio)
- `xorriso` and `cdrskin` (both from the libburnia project)

On Ubuntu / Debian:

```sh
sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 \
  gir1.2-gstreamer-1.0 gir1.2-gst-plugins-base-1.0 \
  gstreamer1.0-plugins-good xorriso cdrskin
```

Your user needs access to the drive, which on most distros means being in the `cdrom` group.

## Running

```sh
git clone https://github.com/codeminute-the-dev/kiln.git
cd kiln
bin/kiln
```

To install it for your user (into `~/.local`), or system wide:

```sh
make install
sudo make install PREFIX=/usr/local
```

`make uninstall` with the same `PREFIX` removes it again.

Files can be opened directly: `kiln *.flac` or `kiln album.m3u` starts an audio CD, `kiln image.iso` or `kiln game.cue` opens the image page.

| Shortcut | Action |
| --- | --- |
| Ctrl+O | Add files |
| Ctrl+B | Burn |
| Ctrl+E | Eject |
| F5 | Check the disc again |
| Ctrl+, | Preferences |
| Ctrl+Q | Quit |

## How it works

| Job | Tool |
| --- | --- |
| Drive list and disc status | `xorriso -devices`, `xorriso -toc` |
| Audio CD + CD-TEXT | `cdrskin -sao -audio` with a v07t CD-TEXT sheet |
| ISO image | `cdrskin -data` |
| BIN/CUE image | `cdrskin -sao cuefile=` |
| Data disc | `xorriso -md5 on -map ... -commit` (`-dev` to add a session) |
| Erase | `xorriso -blank` |
| Simulation | `cdrskin -dummy`, `xorriso -dummy on` |
| Audio verification | `cdrskin -toc`, every track length compared |
| Data verification | `xorriso -check_md5_r` |
| Image verification | the disc read back and compared byte for byte |
| Save disc as image | the disc read directly, sized from its ISO 9660 descriptor |

Audio is decoded with GStreamer to 44.1 kHz / 16-bit / stereo WAV before burning. CD-TEXT is written in ISO-8859-1; characters outside it become `_`.

## Tests

```sh
make test
```

The parser tests use output captured from real drives.

## License

Copyright (C) 2026 Codeminute

Kiln is free software, licensed under the [GNU General Public License v3.0 or later](LICENSE). You can use, modify and share it; if you distribute it or a modified version, it has to stay under the GPL with its source code available.
