"""Audio CD preparation: tag/duration probing, conversion to CD audio, CD-TEXT."""

import os
from dataclasses import dataclass

import gi
gi.require_version("Gst", "1.0")
gi.require_version("GstPbutils", "1.0")
from gi.repository import GLib, Gst, GstPbutils  # noqa: E402

from .media import CD_SECTORS_PER_SECOND  # noqa: E402

Gst.init(None)

CD_MAX_SECONDS = 80 * 60
CD_MAX_TRACKS = 99
CDTEXT_FIELD_MAX = 160      # keeps the whole text block well inside CD-TEXT limits


@dataclass
class Track:
    path: str
    title: str = ""
    artist: str = ""
    duration: float = 0.0   # seconds
    album: str = ""
    album_artist: str = ""

    @property
    def sectors(self):
        return int(round(self.duration * CD_SECTORS_PER_SECOND))


def _tag(tags, name):
    if tags is None:
        return ""
    ok, value = tags.get_string(name)
    return value.strip() if ok and value else ""


def probe(path, timeout=10):
    """Read duration and tags. Raises ValueError for files without audio."""
    discoverer = GstPbutils.Discoverer.new(timeout * Gst.SECOND)
    try:
        info = discoverer.discover_uri(Gst.filename_to_uri(os.path.abspath(path)))
    except GLib.Error as e:
        raise ValueError(f"{os.path.basename(path)}: {e.message}") from None
    if not info.get_audio_streams():
        raise ValueError(f"{os.path.basename(path)} has no audio")

    tags = info.get_tags()
    title = _tag(tags, Gst.TAG_TITLE)
    if not title:
        title = os.path.splitext(os.path.basename(path))[0]
    return Track(path=path,
                 title=title,
                 artist=_tag(tags, Gst.TAG_ARTIST),
                 duration=info.get_duration() / Gst.SECOND,
                 album=_tag(tags, Gst.TAG_ALBUM),
                 album_artist=_tag(tags, Gst.TAG_ALBUM_ARTIST))


def album_info(tracks):
    """(album title, album artist) when the tracks agree, else blanks."""
    albums = {t.album for t in tracks if t.album}
    title = albums.pop() if len(albums) == 1 else ""
    artists = {t.album_artist for t in tracks if t.album_artist}
    if not artists:
        artists = {t.artist for t in tracks if t.artist}
    artist = artists.pop() if len(artists) == 1 else ""
    return title, artist


PLAYLIST_EXTENSIONS = (".m3u", ".m3u8")


def read_playlist(path):
    """Local file paths listed in an .m3u / .m3u8 playlist, in order."""
    base = os.path.dirname(os.path.abspath(path))
    paths = []
    # .m3u8 is UTF-8 by definition; plain .m3u almost always is too nowadays
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip().lstrip("\ufeff")
            if not line or line.startswith("#"):
                continue
            if line.startswith("file://"):
                line = Gst.uri_get_location(line) or ""
            elif "://" in line:
                continue        # streams can't be burned
            if line and not os.path.isabs(line):
                line = os.path.join(base, line)
            if line:
                paths.append(os.path.normpath(line))
    return paths


def _run_pipeline(pipeline, src, what, on_progress=None, is_cancelled=None, on_tags=None):
    bus = pipeline.get_bus()
    wanted = Gst.MessageType.EOS | Gst.MessageType.ERROR
    if on_tags:
        wanted |= Gst.MessageType.TAG
    pipeline.set_state(Gst.State.PLAYING)
    try:
        while True:
            msg = bus.timed_pop_filtered(250 * Gst.MSECOND, wanted)
            if is_cancelled and is_cancelled():
                from .process import Cancelled
                raise Cancelled()
            if msg is None:
                if on_progress:
                    ok_pos, pos = pipeline.query_position(Gst.Format.TIME)
                    ok_dur, dur = pipeline.query_duration(Gst.Format.TIME)
                    if ok_pos and ok_dur and dur > 0:
                        on_progress(min(pos / dur, 1.0))
                continue
            if msg.type == Gst.MessageType.TAG:
                on_tags(msg.parse_tag())
                continue
            if msg.type == Gst.MessageType.ERROR:
                err, _debug = msg.parse_error()
                raise RuntimeError(f"Could not {what} {os.path.basename(src)}: {err.message}")
            break
    finally:
        pipeline.set_state(Gst.State.NULL)
    if on_progress:
        on_progress(1.0)


def convert_to_cd_wav(src, dest, on_progress=None, is_cancelled=None, volume=1.0):
    """Decode any GStreamer-readable file to 44.1 kHz 16-bit stereo WAV.

    volume scales the samples (1.0 leaves them alone).
    """
    pipeline = Gst.parse_launch(
        "filesrc name=src ! decodebin ! audioconvert ! volume name=volume ! "
        "audioconvert ! audioresample ! "
        "audio/x-raw,format=S16LE,rate=44100,channels=2,layout=interleaved ! "
        "wavenc ! filesink name=sink")
    pipeline.get_by_name("src").set_property("location", src)
    pipeline.get_by_name("sink").set_property("location", dest)
    pipeline.get_by_name("volume").set_property("volume", volume)
    _run_pipeline(pipeline, src, "convert", on_progress, is_cancelled)


# ---------------------------------------------------------------- volume

# Loudest a levelled track may peak, a little under full scale so the
# conversion to 16 bit can't clip
PEAK_LIMIT = 0.98
MAX_BOOST_DB = 12.0


def measure_loudness(src, on_progress=None, is_cancelled=None):
    """(ReplayGain track gain in dB, sample peak 0..1) of a file.

    The gain is how much the track would have to change to sound as loud as
    the ReplayGain reference; louder tracks get a lower gain.
    """
    pipeline = Gst.parse_launch(
        "filesrc name=src ! decodebin ! audioconvert ! audioresample ! "
        "audio/x-raw,rate=44100,channels=2 ! rganalysis name=rg forced=true ! "
        "fakesink sync=false")
    pipeline.get_by_name("src").set_property("location", src)
    found = {}

    def on_tags(tags):
        ok, gain = tags.get_double(Gst.TAG_TRACK_GAIN)
        if ok:
            found["gain"] = gain
        ok, peak = tags.get_double(Gst.TAG_TRACK_PEAK)
        if ok:
            found["peak"] = peak

    _run_pipeline(pipeline, src, "measure", on_progress, is_cancelled, on_tags)
    if "gain" not in found:
        raise RuntimeError(f"Could not measure the volume of {os.path.basename(src)}.")
    return found["gain"], found.get("peak", 1.0)


def level_volumes(measured):
    """Volume factors that make tracks sound about equally loud.

    measured is a (gain dB, peak) pair per track. Every track is brought to
    the loudness of the median track, so the disc as a whole stays about as
    loud as its music. A track is raised only as far as its peaks allow, so
    nothing distorts; one that can't go all the way stays a little quieter.
    """
    if len(measured) < 2:
        return [1.0] * len(measured)
    gains = sorted(g for g, _p in measured)
    mid = len(gains) // 2
    median = gains[mid] if len(gains) % 2 else (gains[mid - 1] + gains[mid]) / 2
    factors = []
    for gain, peak in measured:
        change = min(gain - median, MAX_BOOST_DB)
        factor = 10 ** (change / 20)
        if factor > 1.0 and peak > 0:
            # never raise a track past the point where its peaks clip
            factor = min(factor, max(PEAK_LIMIT / peak, 1.0))
        factors.append(round(factor, 4))
    return factors


def cdtext_lossy(text):
    """True if CD-TEXT can't store text as typed (non ISO-8859-1 characters)."""
    return any(ord(c) >= 256 for c in text or "")


def _latin1(text):
    """CD-TEXT block 0 is ISO-8859-1; replace what cannot be represented."""
    text = " ".join((text or "").split())[:CDTEXT_FIELD_MAX]
    return "".join(c if ord(c) < 256 else "_" for c in text)


def make_v07t_sheet(album_title, album_artist, tracks):
    """CD-TEXT input sheet in the Sony v07t format that libburn/cdrskin read."""
    lines = [
        "Input Sheet Version = 0.7T",
        "Text Code           = 8859",
        "Language Code       = English",
        f"Album Title         = {_latin1(album_title)}",
        f"Artist Name         = {_latin1(album_artist)}",
        "Text Data Copy Protection = OFF",
        "First Track Number  = 1",
        f"Last Track Number   = {len(tracks)}",
    ]
    for i, track in enumerate(tracks, 1):
        lines.append(f"Track {i:02d} Title      = {_latin1(track.title)}")
        artist = track.artist.strip() or album_artist
        lines.append(f"Track {i:02d} Artist     = {_latin1(artist)}")
    return ("\n".join(lines) + "\n").encode("latin-1")


def format_duration(seconds):
    seconds = int(round(seconds))
    return f"{seconds // 60}:{seconds % 60:02d}"
