# Kiln

A small GTK4 disc burner for Linux. Burns audio CDs (with CD-TEXT), data discs and ISO images, and checks the disc afterwards so a burn that silently wrote nothing gets reported as a failure instead of a success.

> **Status: beta.** Erasing, audio CDs (with CD-TEXT and track gaps), data discs, ISO images and saving a disc as an image have all been tested end to end, with verification, on an Optiarc AD-5240S. BIN/CUE burning is not hardware tested yet, and adding a session doesn't work with that drive (Kiln detects and reports it). The test run, automatic disc reload and Check Again (see the [changelog](CHANGELOG.md)) are not hardware tested yet.

## Why

Kiln started after Brasero kept failing on an Optiarc AD-5240S drive:

- its `wodim` backend reported successful burns at impossible speeds while the disc stayed blank
- it kept treating a burned, closed CD-RW as blank, so it never offered to erase it before a reburn

Kiln is built around three rules that come from that:

1. **Never trust a cached disc state.** Every check asks the drive directly through libburn.
2. **Never trust "success".** After every burn Kiln reads the disc back before ejecting: every file against its MD5 for data discs, byte for byte for images, and the length of every track for audio CDs.
3. **Don't waste discs.** Write-once discs get a test run with the laser off first, a drive that takes data faster than it can write is caught during that test, and a disc that merely couldn't be read back is reported as unchecked (with Check Again), not as failed.

## Features

- **Audio CD**: drop in any format GStreamer can decode (FLAC, MP3, Ogg, WAV, ...) or an M3U playlist. Album, titles and artists are read from tags and written as CD-TEXT, with a warning on characters CD-TEXT can't store. Tracks can be renamed, dragged into order and removed, with an optional pause between them. **Even out volume** makes songs from different albums play at about the same loudness without clipping. A capacity bar shows minutes used against the real disc.
- **Data disc**: files and folders, ISO 9660 with Rock Ridge and Joliet, custom disc name, files over 4 GiB. Optionally leave the disc open and add more sessions later (drive support varies).
- **Disc image**: burn `.iso`, `.img` and BIN/CUE images.
- **Projects**: save an audio CD or data disc as a `.kiln` file and open it again later to burn the same disc, with your track titles. Projects survive their folder being moved.
- **Copy disc**: copy a data disc or an audio CD (with its CD-TEXT) using one burner. Kiln reads the original, asks for a blank disc, burns the copy and verifies it.
- **Save disc as image**: copy a data disc to an `.iso`, then burn it again.
- **Erase**: quick or full, only offered for rewritable discs.
- **Test run first**: CD-Rs and DVD-Rs are written with the laser off before the real burn, so drive and disc problems show up while the disc is still blank. On by default.
- **Simulate only**: a test burn with the laser off, without the real burn.
- **Check Again**: when the drive couldn't read a freshly burned disc, verify it again without burning another.
- **Check Disc**: verify any disc later. Kiln's data discs are checked against the MD5 of every file; other data discs are read block by block.
- **Copies**: burn another copy straight after a successful burn, or try again after a failed one.
- Pre-flight checks: disc present, writable, fits, 80 minute / 99 track limits, audio only on CDs, audio and images only on blank write-once discs, every file readable, enough free space to prepare the audio.
- Warns before burning a write-once disc when the kernel log shows the burner losing its connection recently (that needs the `adm` or `systemd-journal` group to read).
- Notices a drive taking data faster than it can write it, a sign it isn't writing at all.
- Rewritable discs that already have data are erased automatically before burning. Automounted discs are unmounted first.
- Failed burns explain common causes in plain words, with the tool output under Details.
- Blocks suspend and logout while a burn is running, asks before closing or cancelling mid-burn, and sends a notification when a job finishes in the background.
- Preferences for the default speed, ejecting, verification and track pause.
- Every command and its output is logged to `~/.cache/kiln/kiln.log` (rotated at 1 MiB).

## Requirements

- Python 3.10+
- GTK 4 and libadwaita 1.5+ with PyGObject
- GStreamer 1.0 with the base and good plugins (for decoding audio)
- `xorriso` and `cdrskin` (both from the libburnia project)
- `cdparanoia`, only for copying audio CDs

On Ubuntu / Debian:

```sh
sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 \
  gir1.2-gstreamer-1.0 gir1.2-gst-plugins-base-1.0 \
  gstreamer1.0-plugins-good xorriso cdrskin cdparanoia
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

Files can be opened directly: `kiln *.flac` or `kiln album.m3u` starts an audio CD, `kiln image.iso` or `kiln game.cue` opens the image page, and `kiln mix.kiln` opens a saved project.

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
| Test run, simulation | `cdrskin -dummy`, `xorriso -dummy on` |
| Audio verification | `cdrskin -toc`, every track length compared |
| Data verification | `xorriso -check_md5_r` |
| Checking discs without checksums | `xorriso -check_media` |
| Image verification | the disc read back and compared byte for byte |
| Reloading an unreadable disc | `CDROMEJECT` / `CDROMCLOSETRAY` ioctls |
| Drive health | `journalctl -k`, matched to the drive's ATA port and SCSI address |
| Save disc as image | the disc read directly, sized from its ISO 9660 descriptor |
| Copying an audio CD | `cdparanoia -w` per track, CD-TEXT from `cdrskin cdtext_to_v07t=` |

Audio is decoded with GStreamer to 44.1 kHz / 16-bit / stereo WAV before burning (with Even out volume, measured with `rganalysis` first and scaled with `volume`). CD-TEXT is written in ISO-8859-1; characters outside it become `_`.

## Tests

```sh
make test
```

The parser tests use output captured from real drives.

## License

Copyright (C) 2026 Codeminute

Kiln is free software, licensed under the [GNU General Public License v3.0 or later](LICENSE). You can use, modify and share it; if you distribute it or a modified version, it has to stay under the GPL with its source code available.
