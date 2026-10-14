# Changelog

## 0.2.1 (2026-10-14)

- Kiln no longer closes the tray while you're changing the disc. It used to check an empty drive with xorriso every few seconds, and libburn closes an open tray when it takes the drive. Kiln now asks the kernel for the tray state first and only reads the disc once one is in and the tray is shut.
- Popping a disc out with the drive's own button is noticed; before, Kiln kept showing the old disc.
- Discs automounted by the desktop are unmounted when Kiln starts and whenever it checks the disc. While a disc was mounted, Kiln showed "No disc", or "No burner found" at startup.
- A drive held by another program is reported as busy instead of empty.
- Waiting for the next disc for another copy no longer closes the tray mid-swap.

## 0.2.0 (2026-10-14)

### Verification
- Data discs are burned with an MD5 checksum for every file. Afterwards Kiln reads each file back and compares it with its checksum.
- ISO images are compared byte for byte with the disc, reading straight from the drive past the page cache. A mismatch reports the exact offset.
- Audio CDs are checked per track. Each track on the disc must have the length that was burned, not just the right number of tracks.
- Fixed: audio verification read only the last 40 lines of the TOC, so discs with more than about 25 tracks could never verify.
- Image verification reads only the written area. The kernel reports the size of the whole disc, and on the Optiarc AD-5240S a read spanning into unwritten sectors returned garbage instead of an error.

### New
- BIN/CUE images (open the .cue, or the .bin if its .cue sits next to it).
- Leave disc open: burn a data disc that can take more sessions later.
- Add to existing disc: append a new session to an open data disc. Verification checks the session really appears in the disc's table of contents. The Optiarc AD-5240S with Princo CD-RWs silently fails to record a second session (plain cdrskin does the same), and Kiln reports this instead of claiming success.
- Simulate: a test burn with the laser off, to check that the drive and disc cooperate.
- Burn Another Copy after a successful burn. Audio is converted only once for all copies.
- Try Again after a failed burn.
- Save Disc as Image: copy a data disc to an .iso file, then burn it with one click.
- Pause between tracks (0 to 4 seconds) for audio CDs, counted in the capacity bar.
- M3U and M3U8 playlists can be dropped or opened on the Audio CD page.
- Album title and album artist are filled in from the tags.
- Drag tracks by their handle to reorder them.
- A warning icon shows on titles and artists that CD-TEXT can't store exactly.
- An empty track artist falls back to the album artist in CD-TEXT.

### Interface
- Preferences: default speed, eject when done, verify after burning (turning it off asks first) and the default track pause.
- Burn options popover (eject, verify, simulate) in place of the single checkbox.
- The burn dialog shows elapsed time and an estimate of the time left. The window title shows the progress.
- Desktop notification when a job finishes while Kiln is in the background.
- Closing the window during a burn asks first instead of killing the burn.
- Failed burns explain common causes in plain words (drive busy, no permission, closed disc, buffer underrun, write error).
- Main menu with About, Keyboard Shortcuts, Preferences and Open Log Folder.
- Shortcuts: Ctrl+O add, Ctrl+B burn, Ctrl+E eject, F5 check the disc, Ctrl+, preferences, Ctrl+Q quit.
- USB burners plugged in or removed while Kiln is open are picked up.
- Files opened from the file manager or command line go to the matching page: audio and playlists to Audio CD, images to Disc Image, everything else to Data Disc.
- New app icon.

### Reliability
- Fixed the alpha bug where erasing, or burning to a used CD-RW, failed with a non-zero exit. Right after erasing, some drives keep reporting the disc as closed for about 25 seconds, so the burn tools refused to write to it and Kiln's erase check failed. Kiln now erases as its own step and waits until the drive reports a blank disc.
- Fixed: `-md5 on` must come before `-indev`, or xorriso loads no checksums and reports success after checking nothing. Verification now requires an explicit match.
- Simulated burns refuse to erase a disc that has data on it.
- cdrskin rejects `sao_pregap=off` despite its documentation; it is no longer passed for the first track.
- Discs automounted by the desktop are unmounted before burning. This was a cause of unexplained non-zero exits from cdrskin and xorriso.
- Files larger than 4 GiB work on data DVDs and BDs (ISO 9660 level 3).
- Free space is checked before converting audio.
- Converted audio left behind by a crash is cleaned up at startup.
- The log is rotated at 1 MiB, and idle drive polling no longer logs the same probe every few seconds.

### Packaging
- `make install` / `make uninstall` (user or system wide, `DESTDIR` aware).
- AppStream metainfo and scalable plus symbolic icons.
- GitHub Actions runs the tests and validates the desktop and metainfo files.

## 0.1.0 (2026-10-03)

First version: audio CDs with CD-TEXT, data discs, ISO images, quick and full erase, verification by session and track count.
