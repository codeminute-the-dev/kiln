# Changelog

## 0.3.0 (2026-12-20)

### Projects
- **Save Project** (Ctrl+S) stores the Audio CD or Data Disc page in a `.kiln` file: the tracks in their order with the titles and artists as you edited them, album, pause and Even out volume, or the files and folders with the disc name. **Open Project** (Ctrl+Shift+O) brings it back to burn the same disc again later.
- A project remembers where each file is relative to itself, so a project kept next to its music still opens after the folder is moved or copied to another computer. Files that are gone are listed and left out.
- `.kiln` files open in Kiln from the file manager and the command line (`kiln mix.kiln`).

### Even out volume
- Audio CDs have an **Even out volume** switch, for mixes of songs from different albums. Kiln measures how loud each track sounds (ReplayGain analysis) and brings every track to the loudness of the middle one, so the disc as a whole stays about as loud as its music.
- A quiet track is only raised as far as its peaks allow, so nothing distorts, and no track is raised by more than 12 dB.
- The switch is remembered, and the measured levels and the change made to each track are written to the log.

### Copy Disc
- **Copy Disc** (main menu) copies the disc in the drive with a single burner: Kiln reads it, ejects it, asks for a blank or rewritable disc and burns the copy, then verifies it like any other burn. **Burn Another Copy** makes more without reading the original again.
- Data discs are copied through an image of their first session and the copy is compared byte for byte.
- Audio CDs are read track by track with cdparanoia, which corrects read errors, and keep their CD-TEXT (album, titles and artists). Each track on the copy is checked for its length.
- The original isn't erased by mistake: a rewritable disc that looks like the one being copied is refused, and so is a disc the copy doesn't fit on or a DVD for an audio CD.
- Kiln checks that there is room in `~/.cache/kiln` for the copy before reading, and removes it when the dialog is closed (or at the next start, after a crash).
- Save Disc as Image also checks for free space first.

### Fewer coasters

Every change here comes from a burn in the log that went wrong, or was reported wrong.

### Good discs are no longer reported as failed
- Right after a burn, some drives can't read the new disc until it is taken out and put back. Two data CDs burned on 2026-11-29 were fine but failed verification this way. Kiln now waits longer between checks, and if the drive still can't read the disc after 45 seconds it opens and closes the tray itself and tries again. Drives that can't close their own tray ask for a push.
- A disc that can't be read back is no longer called empty. Kiln says it couldn't check the disc, and a **Check Again** button verifies it again without burning anything. Discs proven bad (still blank, wrong files, wrong track lengths) are still reported as failures.
- A disc the desktop automounts while Kiln is waiting for it is unmounted again instead of blocking verification.
- MD5 mismatches count each bad file once (one file used to show as three).

### Bad burns are caught before they use up the disc
- **Test run first**: CD-Rs and DVD-Rs are written once with the laser off before the real burn (on by default, in Options and Preferences). A failure there leaves the disc blank, with a **Burn Without Test Run** button for when the drive or disc can't do test writes. DVD+R and BD-R can't do test writes, so they are burned straight away.
- **Fake burn detection**: if a drive takes data faster than it can write the disc (sustained, more than 1.5 times its fastest speed for the disc), the test run stops and says so. This is what the failing Optiarc AD-5240S did on 2026-11-23: it "wrote" a DVD-R at 86x (24x at most), reported success and left the disc empty. During a real burn Kiln doesn't stop (that would ruin the disc), but the verification failure says what happened.
- **Drive health**: before burning a write-once disc, Kiln reads the kernel log for the drive losing its connection (SATA link resets, the device going offline) in the last week, and warns with the option of a test run first. Both bad burns in the log came minutes after the drive had dropped out and been replugged.
- Audio CDs and disc images need a blank write-once disc. Burning them onto a CD-R that already has a session added a second session that CD players and BIOSes ignore. Data discs on such a disc ask for "Add to existing disc" or a blank disc.
- Data discs: unreadable files are reported before anything happens. xorriso refused them too, but only after a CD-RW had been erased for the burn.
- Stopping a burn on a write-once disc while it is being written asks first.
- "Try Again" on a write-once disc that the failed burn used up ejects it and waits for a blank one.
- The burn fifo is 16 MiB instead of 4 MiB, so slow sources (USB disks, network shares) are less likely to starve the drive.

### Checking discs
- **Check Disc** (main menu) checks the disc in the drive at any time, for example one whose burn dialog you already closed, or an old disc you don't trust. Data discs burned by Kiln are checked file by file against the MD5 stored on them. Other data discs are read block by block and any unreadable area is reported. Audio CDs get their track list read.
- A "Full Erase" that finishes too fast to have covered the whole disc is reported. The Optiarc AD-5240S finishes them in 3 seconds on a CD-RW, which means it only does a quick erase.

### Other
- After a verified burn, "Burn Another Copy" skips the test run: the drive has just shown that it writes.
- Job starts and outcomes are written to the log, with the options used, and probes log the disc's product ID and top write speed.
- The capacity bar counts files the way they sit on the disc (rounded to 2 KiB sectors), so many small files no longer underestimate.
- A failed erase before burning offers Try Again.
- Failures explain unreadable source files and a burner that stopped responding.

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
