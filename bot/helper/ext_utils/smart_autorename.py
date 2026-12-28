import re
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from logging import getLogger
from os import path as ospath
from os import walk as os_walk

from aiofiles.os import path as aiopath
from aiofiles.os import rename

from .media_utils import get_document_type, get_streams
from .smart_autorename_providers import CanonicalMetadata, CanonicalMetadataResolver

LOGGER = getLogger(__name__)


class SmartMediaType(str, Enum):  # noqa: UP042
    MOVIE = "movie"
    SINGLE_EPISODE = "single_episode"
    EPISODE_RANGE = "episode_range"
    SEASON_PACK = "season_pack"
    UNKNOWN = "unknown"


@dataclass
class SmartFilenameContext:
    original_filename: str
    media_extension: str
    split_suffix: str = ""

    title: str = ""
    year: str | None = None

    season: int | None = None
    episode_start: int | None = None
    episode_end: int | None = None

    media_type: SmartMediaType = SmartMediaType.UNKNOWN
    is_anime: bool = False
    has_explicit_season: bool = False
    # Name alone is not proof of the identity: rename only on a provider match.
    needs_match: bool = False
    # False when there is not even enough to look the title up.
    searchable: bool = True
    # The part of the name after the title, where release tags live.
    release_tags: str = ""

    ott: str | None = None
    source: str | None = None
    filename_quality: str | None = None
    filename_codec: str | None = None
    filename_audio: str | None = None
    filename_esubs: bool = False


@dataclass
class AudioTrackDetail:
    index: int
    languages: str
    codec: str
    channels: str
    bitrate: str | None = None
    flags: tuple[str, ...] = ()


@dataclass
class SmartMediaMetadata:
    quality: str | None = None
    video_codec: str | None = None
    audio_language: str | None = None
    subtitle_languages: tuple[str, ...] = ()
    has_english_subtitle: bool = False
    audio_count: int = 0
    subtitle_count: int = 0
    audio_tracks_detail: tuple[AudioTrackDetail, ...] = ()
    subtitle_flags: tuple[str, ...] = ()


@dataclass
class MetadataSnapshot:
    original_filename: str
    title: str
    year: str | None = None
    season: int | None = None
    episode_start: int | None = None
    episode_end: int | None = None
    episode_title: str | None = None
    media_type: SmartMediaType = SmartMediaType.UNKNOWN
    is_anime: bool = False
    identity: str = ""

    quality: str | None = None
    source_tokens: tuple[str, ...] = ()
    encoder_tokens: tuple[str, ...] = ()
    codec_tokens: tuple[str, ...] = ()
    bit_depth: str | None = None
    hdr: str | None = None
    fps: str | None = None
    edition_flags: tuple[str, ...] = ()

    audio_track_count: int = 0
    audio_summary: str = ""
    audio_tracks: tuple[AudioTrackDetail, ...] = ()
    explicit_release_audio_label: str | None = None

    subtitle_track_count: int = 0
    subtitle_summary: str = ""
    subtitle_languages: tuple[str, ...] = ()
    subtitle_flags: tuple[str, ...] = ()

    ott: str | None = None
    extension: str = ".mkv"
    split_suffix: str = ""


@dataclass
class SmartNameParts:
    title: str
    identity: str = ""
    year: str | None = None
    episode_title: str | None = None
    quality: str | None = None
    ott: str | None = None
    source: str | None = None
    audio: str | None = None
    codec: str | None = None
    esubs: bool = False
    extension: str = ".mkv"
    split_suffix: str = ""


_MEDIA_EXT_PATTERN = r"\.(?:mkv|mp4|avi|webm|flv|mov|m4v|3gp|ts|m2ts|wmv|asf|divx|ogv|vob|mpg|mpeg|rar|zip|7z|tar|gz|iso)"

_SPLIT_PATTERN_RE = re.compile(
    r"(?i)(?:"
    r"(?P<part_pre>\.part\d+)(?P<ext1>" + _MEDIA_EXT_PATTERN + r")|"
    r"(?P<ext2>" + _MEDIA_EXT_PATTERN + r")(?P<split_post>\.(?:part\d+|\d+))|"
    r"(?P<standalone>\.(?:part\d+|\d+))"
    r")$"
)

_START = r"(?i)(?:^|(?<=[\s.\-\[(]))"
_END = r"(?:v\d)?(?!\w)"

# Season and episode are both written out.
_EXPLICIT_EPISODE_RES = (
    re.compile(
        _START + r"S(?P<season>\d{1,2})[\s.\-]*EP?(?P<start>\d{1,4})"
        r"(?:(?:[\s.]*(?:[-–~+&,]|to|and)?[\s.]*EP?|[-–~+&])(?P<end>\d{1,4}))*" + _END
    ),
    re.compile(
        _START + r"(?P<season>\d{1,2})x(?!26[45])(?P<start>\d{2,3})"
        r"(?:-(?:\d{1,2}x)?(?P<end>\d{2,3}))?" + _END
    ),
    re.compile(
        _START + r"Season[\s.\-]*(?P<season>\d{1,2})[\s.,\-]*(?:Episodes?|EP?)[\s.\-]*"
        r"(?P<start>\d{1,4})(?:-(?P<end>\d{1,4}))?" + _END
    ),
    # Fansub style: "Title S2 - 05", "Title 2nd Season - 05"
    re.compile(
        _START + r"(?:S|Season[\s.]*)?(?P<season>\d{1,2})(?:(?<=S\d)|(?<=S\d\d)|"
        r"(?<=Season\d)|(?<=Season[\s.]\d)|(?<=Season[\s.]\d\d)|(?:st|nd|rd|th)[\s.]*Season)"
        r"[\s.]+-[\s.]*(?P<start>\d{1,4})(?:-(?P<end>\d{1,4}))?" + _END
    ),
)
# Only an episode number: "Title - 05", "Title EP05", "Title Episode 5"
_LOOSE_EPISODE_RE = re.compile(
    _START + r"(?P<prefix>-[\s.]*|E(?=\d)|EP[\s.]*|Episode[\s.]*)(?P<start>\d{1,4})"
    r"(?:(?:[-–]|\s*~\s*)(?:EP?)?(?P<end>\d{1,4}))?" + _END
)
_SEASON_RE = re.compile(
    _START + r"(?:S(\d{1,2})|Season[\s.]*(\d{1,2})|(\d{1,2})(?:st|nd|rd|th)[\s.]*Season)(?!\w)"
)
_MULTI_SEASON_RE = re.compile(
    _START + r"(?:S\d{1,2}[\s.]*-[\s.]*S\d{1,2}|S\d{1,2}-\d{1,2}|"
    r"Seasons?[\s.]*\d{1,2}[\s.]*(?:-|to)[\s.]*\d{1,2})(?!\w)"
)
_FANSUB_RE = re.compile(r"^\s*\[(?![^\]]*[@.])[^\]]+\]")

_YEAR_RE = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")
_DATE_RE = re.compile(
    r"(?<!\d)(?:(?:19|20)\d{2}[\s.\-](?:0[1-9]|1[0-2])[\s.\-](?:0[1-9]|[12]\d|3[01])|"
    r"(?:0?[1-9]|[12]\d|3[01])[\s.\-](?:0?[1-9]|1[0-2])[\s.\-](?:19|20)\d{2})(?!\d)"
)
_SAMPLE_RE = re.compile(r"(?i)(?:^|(?<=[\s.\-\[(]))sample(?=$|[\s.\-\])])")
# Files that belong to a title but are not the title itself.
_EXTRA_RE = re.compile(
    r"(?i)\b(?:trailers?|teaser|featurettes?|nc(?:op|ed)\d*|creditless|extras|bonus|"
    r"behind[\s.]the[\s.]scenes|deleted[\s.]scenes?|(?:cd|disc)[\s.]?\d)\b"
)
_HALF_RE = re.compile(r"(?i)\b(?:part|pt)[\s.]?\d{1,2}\b")

_QUALITY_RE = re.compile(r"(?i)(?<!\d)(480p|540p|576p|720p|1080p|1440p|2160p|4320p|4k)(?!\w)")
_CODEC_RE = re.compile(r"(?i)(?<!\w)(x264|x265|h\.?264|h\.?265|hevc|av1|vp9|vp8)(?!\w)")
_SOURCE_RE = re.compile(
    r"(?i)(?<!\w)(web[-. ]?dl|web[-. ]?rip|web(?=[\s.]+(?:[xh]\.?26[45]|\d{3,4}p))|blu-?ray|bd-?rip|"
    r"br-?rip|hd-?rip|dvd-?rip|hdtv-?rip|hdtv|remux)(?!\w)"
)

OTT_ALIASES = {
    "amzn": "AMZN",
    "amazon": "AMZN",
    "nf": "NF",
    "netflix": "NF",
    "dsnp": "DSNP",
    "disney": "DSNP",
    "hmax": "HMAX",
    "max": "MAX",
    "atv": "ATVP",
    "atvp": "ATVP",
    "apple": "ATVP",
    "hulu": "Hulu",
    "hstar": "HOTSTAR",
    "hotstar": "HOTSTAR",
    "jio": "JIO",
    "jc": "JIO",
    "jiocinema": "JIO",
    "sonyliv": "SONYLIV",
    "wb": "WB",
    "cr": "CR",
    "crunchyroll": "CR",
    "zee5": "ZEE5",
}

_OTT_RE = re.compile(rf"(?i)(?<!\w)({'|'.join(OTT_ALIASES)})(?!\w)")
_TECH_RE = re.compile(
    rf"(?i)(?:(?<!\w)(?:{'|'.join(OTT_ALIASES)})[\s.\-]+)?"
    rf"(?:{_QUALITY_RE.pattern[4:]}|{_CODEC_RE.pattern[4:]}|{_SOURCE_RE.pattern[4:]}|"
    r"(?<!\w)(?:10bit|8bit|uhd|hdr\d*|dovi|repack)(?!\w))"
)

VIDEO_CODEC_MAP = {
    "x264": "x264",
    "x265": "x265",
    "h264": "x264",
    "avc1": "x264",
    "hevc": "x265",
    "h265": "x265",
    "hev1": "x265",
    "av1": "AV1",
    "vp9": "VP9",
    "vp8": "VP8",
    "mpeg4": "MPEG4",
    "mpeg2video": "MPEG2",
}

LANGUAGE_NAME_MAP = {
    "en": "English",
    "eng": "English",
    "english": "English",
    "hi": "Hindi",
    "hin": "Hindi",
    "hindi": "Hindi",
    "ja": "Japanese",
    "jpn": "Japanese",
    "japanese": "Japanese",
    "ko": "Korean",
    "kor": "Korean",
    "korean": "Korean",
    "ta": "Tamil",
    "tam": "Tamil",
    "tamil": "Tamil",
    "te": "Telugu",
    "tel": "Telugu",
    "telugu": "Telugu",
    "es": "Spanish",
    "spa": "Spanish",
    "spanish": "Spanish",
    "fr": "French",
    "fre": "French",
    "fra": "French",
    "french": "French",
    "de": "German",
    "ger": "German",
    "deu": "German",
    "german": "German",
    "zh": "Chinese",
    "chi": "Chinese",
    "zho": "Chinese",
    "chinese": "Chinese",
    "ru": "Russian",
    "rus": "Russian",
    "russian": "Russian",
    "it": "Italian",
    "ita": "Italian",
    "italian": "Italian",
    "ml": "Malayalam",
    "mal": "Malayalam",
    "malayalam": "Malayalam",
    "kn": "Kannada",
    "kan": "Kannada",
    "kannada": "Kannada",
    "mr": "Marathi",
    "mar": "Marathi",
    "marathi": "Marathi",
    "bn": "Bengali",
    "ben": "Bengali",
    "bengali": "Bengali",
    "pa": "Punjabi",
    "pan": "Punjabi",
    "punjabi": "Punjabi",
}

_LANGUAGE_RE = re.compile(
    rf"(?i)(?<!\w)({'|'.join(k for k in LANGUAGE_NAME_MAP if len(k) > 2)})(?!\w)"
)
_TRAILING_LANGUAGES_RE = re.compile(
    rf"(?i)(?:[\s.\-\[(]+(?:{'|'.join(k for k in LANGUAGE_NAME_MAP if len(k) > 3)}))+[\s.\])]*$"
)


def split_media_filename(filename: str) -> tuple[str, str, str]:
    """Return (logical_stem, extension, split_suffix)."""
    match = _SPLIT_PATTERN_RE.search(filename)
    if match:
        stem = filename[: match.start()]
        if match.group("part_pre"):
            ext = match.group("ext1").lower()
            split = f"{match.group('part_pre')}{match.group('ext1')}"
            return stem, ext, split
        elif match.group("ext2"):
            ext = match.group("ext2").lower()
            split = match.group("split_post")
            return stem, ext, split
        elif match.group("standalone"):
            split = match.group("standalone")
            return stem, "", split

    path_stem, path_ext = ospath.splitext(filename)
    return path_stem, path_ext.lower(), ""


def normalize_video_codec(codec_name: str | None) -> str | None:
    if not codec_name:
        return None
    value = codec_name.strip().lower().replace(".", "")
    return VIDEO_CODEC_MAP.get(value, value.upper())


def quality_from_size(width: int | None, height: int | None) -> str | None:
    if not height:
        return None
    # A 1280x536 film is 720p, not 540p: cropped bars only lower the height.
    long_side, short_side = max(width or 0, height), min(width or height, height)
    height = max(short_side, long_side * 9 // 16)
    if height <= 480:
        return "480p"
    if height <= 540:
        return "540p"
    if height <= 576:
        return "576p"
    if height <= 720:
        return "720p"
    if height <= 1080:
        return "1080p"
    if height <= 1440:
        return "1440p"
    if height <= 2160:
        return "2160p"
    if height <= 4320:
        return "4320p"
    return f"{height}p"


def normalize_language(lang_code: str | None) -> str | None:
    if not lang_code:
        return None
    code = lang_code.strip().lower()
    if code in {"und", "unknown", "none", "zxx"}:
        return None
    return LANGUAGE_NAME_MAP.get(code, code.capitalize())


# Release names use dots as spaces, so "Catch.Me.If" or "Time.in.Hollywood" must
# not be read as domains: a site needs "www." or a space after its suffix.
_SITE_TAGS_RE = re.compile(
    r"(?i)https?://\S+|\b(?:t|telegram)\.me[/ ]\S+|@\w+|"
    r"\bwww\.[\w-]+(?:\.co(?=\.\w{2}\W))?\.[a-z]{2,8}\b|"
    r"(?<![\w.])[\w-]+\.(?:com|net|org|xyz|me|in|to|co|cc|info|tv|link|app|online|site|club|work|icu|top|vip|pro|party|fun|cam|lol|sbs|ws|is|download|store|page|click|live|ms|ai)(?=[\s\])])|"
    r"^\W*(?:vegamovies|1xbet|9xmovies|yts|rarbg|psa|bolly4u|desiremovies|hdhub4u|mkvking|katmoviehd|worldfree4u|filmyzilla|skymovieshd|uwatchfree|moviesmod)\b"
)


def extract_hdr_format(stem: str) -> str | None:
    if not stem:
        return None

    # Compound DV + HDR variations
    if re.search(
        r"(?i)(?:\b|_)(?:dv|dovi|dolby\s*vision)[-._\s]+(?:hdr10\+|hdr10p)(?=[^a-zA-Z0-9]|$)",
        stem,
    ):
        return "DV.HDR10+" if "+" in stem else "DV.HDR10P"
    if re.search(
        r"(?i)(?:\b|_)(?:hdr10\+|hdr10p)[-._\s]+(?:dv|dovi|dolby\s*vision)(?=[^a-zA-Z0-9]|$)",
        stem,
    ):
        return "DV.HDR10+" if "+" in stem else "DV.HDR10P"
    if re.search(
        r"(?i)(?:\b|_)(?:dv|dovi|dolby\s*vision)[-._\s]+hdr10(?=[^a-zA-Z0-9]|$)",
        stem,
    ):
        return "DV.HDR10"
    if re.search(
        r"(?i)(?:\b|_)(?:dv|dovi|dolby\s*vision)[-._\s]+hdr(?=[^a-zA-Z0-9]|$)",
        stem,
    ):
        return "DV.HDR"
    if re.search(
        r"(?i)(?:\b|_)hdr[-._\s]+(?:dv|dovi|dolby\s*vision)(?=[^a-zA-Z0-9]|$)",
        stem,
    ):
        return "DV.HDR"

    # Standalone tokens across stem
    has_dv = bool(re.search(r"(?i)(?:\b|_)(?:dv|dovi|dolby\s*vision)(?=[^a-zA-Z0-9]|$)", stem))
    has_hdr10p = bool(re.search(r"(?i)(?:\b|_)(?:hdr10\+|hdr10p)(?=[^a-zA-Z0-9]|$)", stem))
    has_hdr10 = bool(re.search(r"(?i)(?:\b|_)(?:hdr10)(?=[^a-zA-Z0-9]|$)", stem))
    has_hdr = bool(re.search(r"(?i)(?:\b|_)hdr(?=[^a-zA-Z0-9]|$)", stem))
    has_sdr = bool(re.search(r"(?i)(?:\b|_)sdr(?=[^a-zA-Z0-9]|$)", stem))

    if has_dv and has_hdr10p:
        return "DV.HDR10+" if "+" in stem else "DV.HDR10P"
    if has_dv and has_hdr10:
        return "DV.HDR10"
    if has_dv and has_hdr:
        return "DV.HDR"
    if has_dv:
        if re.search(r"(?i)(?:\b|_)dovi(?=[^a-zA-Z0-9]|$)", stem):
            return "DoVi"
        return "DV"
    if has_hdr10p:
        return "HDR10+" if "+" in stem else "HDR10P"
    if has_hdr10:
        return "HDR10"
    if has_hdr:
        return "HDR"
    if has_sdr:
        return "SDR"
    return None


def clean_candidate_title(text: str) -> str:
    text = re.sub(r"\[[^\]]*\]|【[^】]*】", " ", text)
    text = re.sub(r"[\[\](){}【】.\s]+", " ", text)
    return text.strip(" -–_")


def _find_year(stem: str, tech_start: int) -> re.Match | None:
    """Release year: the last plausible year with a title in front of it."""
    limit = datetime.now().year + 1
    years = [
        m
        for m in _YEAR_RE.finditer(stem)
        if int(m.group(0)) <= limit and clean_candidate_title(stem[: m.start()])
    ]
    before = [m for m in years if m.start() < tech_start]
    bracketed = [m for m in before if stem[m.start() - 1] in "(["]
    if bracketed or before:
        return (bracketed or before)[-1]
    return years[0] if years else None


def _find_loose_episode(stem: str) -> re.Match | None:
    limit = datetime.now().year + 1
    found = [m for m in _LOOSE_EPISODE_RE.finditer(stem) if not 1900 <= int(m["start"]) <= limit]
    # "EP05" is a clearer marker than "- 05".
    return min(found, key=lambda m: m["prefix"].startswith("-"), default=None)


def parse_smart_filename(filename: str) -> SmartFilenameContext:
    logical_stem, extension, split_suffix = split_media_filename(filename)
    stem = _SITE_TAGS_RE.sub(" ", logical_stem.replace("_", " "))

    tech = _TECH_RE.search(stem)
    tech_start = tech.start() if tech else len(stem)
    year_match = _find_year(stem, tech_start)

    marker = next((m for rx in _EXPLICIT_EPISODE_RES if (m := rx.search(stem))), None)
    explicit = marker is not None
    is_anime = bool(
        re.search(
            r"(?i)\[(?:subsplease|erai-raws|horriblesubs|judas|subdesu|golumpa|asw|puyasubs|yamekii|anime|crunchyroll)\]",
            stem,
        )
    )
    if not marker and (marker := _find_loose_episode(stem)):
        after = stem[marker.end() :].lstrip(" .-")
        fansub = _FANSUB_RE.match(stem) and (
            not after or after[0] in "[(" or _QUALITY_RE.match(after)
        )
        is_anime = is_anime or bool(fansub)
        # "Mission - 300 (2010)" is a movie, "[Group] Title - 05 (2020)" is not.
        if not is_anime and year_match and year_match.start() > marker.start():
            marker = None

    season = episode_start = episode_end = None
    needs_match = False
    searchable = True
    if marker:
        media_type = SmartMediaType.SINGLE_EPISODE
        season = int(marker["season"]) if explicit else 1
        episode_start = int(marker["start"])
        if marker["end"] and 0 < int(marker["end"]) - episode_start < 200:
            media_type = SmartMediaType.EPISODE_RANGE
            episode_end = int(marker["end"])
        needs_match = not (explicit or is_anime)
    elif marker := _SEASON_RE.search(stem):
        media_type = SmartMediaType.SEASON_PACK
        season = int(next(g for g in marker.groups() if g))
        explicit = True
        needs_match = not (tech or re.search(r"(?i)\bcomplete\b", stem))
        # "Show 2nd Season 05" is one episode, but not written clearly enough.
        searchable = not re.match(r"[\s.]*\d+(?!\w)", stem[marker.end() :])
    else:
        media_type = SmartMediaType.MOVIE
        searchable = bool(year_match or tech)

    if marker:
        title_text = stem[: marker.start()]
        # Only a year in front of the marker is the first-air year.
        if year_match and year_match.start() >= marker.start():
            year_match = None
        if year_match and not re.search(r"\w", stem[year_match.end() : marker.start()]):
            title_text = stem[: year_match.start()]
        tail = stem[marker.end() :]
        release_tags = stem[tech_start:]
    else:
        title_end = min(tech_start, year_match.start()) if year_match else tech_start
        title_text = stem[:title_end]
        tail = release_tags = stem[title_end:]
        if year_match:
            needs_match = not tech and bool(re.search(r"\w", stem[year_match.end() :]))
        else:
            # Without a year, "Movie Hindi 1080p" would search for "Movie Hindi".
            shorter = _TRAILING_LANGUAGES_RE.sub("", title_text)
            if clean_candidate_title(shorter):
                release_tags = title_text[len(shorter) :] + release_tags
                title_text = shorter

    if (
        split_suffix
        or _SAMPLE_RE.search(stem)
        or _EXTRA_RE.search(tail)
        or (media_type == SmartMediaType.MOVIE and _HALF_RE.search(tail))
        or (not explicit and _DATE_RE.search(stem))
        or (episode_start is None and _MULTI_SEASON_RE.search(stem))
    ):
        # Renaming these would hide what they are or break rejoining the parts.
        media_type = SmartMediaType.UNKNOWN

    quality = None
    if q := _QUALITY_RE.search(release_tags):
        q_str = q.group(1).lower()
        quality = "2160p" if q_str == "4k" else q_str
    codec = _CODEC_RE.search(release_tags)
    source = _SOURCE_RE.search(release_tags)
    ott = _OTT_RE.search(stem[tech_start:])
    audio = _LANGUAGE_RE.search(release_tags)

    return SmartFilenameContext(
        original_filename=filename,
        media_extension=extension,
        split_suffix=split_suffix,
        title=clean_candidate_title(title_text),
        year=year_match.group(0) if year_match else None,
        season=season,
        episode_start=episode_start,
        episode_end=episode_end,
        media_type=media_type,
        is_anime=is_anime,
        has_explicit_season=explicit,
        needs_match=needs_match,
        searchable=searchable,
        release_tags=release_tags,
        ott=OTT_ALIASES[ott.group(1).lower()] if ott else None,
        source=source.group(1) if source else None,
        filename_quality=quality,
        filename_codec=normalize_video_codec(codec.group(1)) if codec else None,
        filename_audio=normalize_language(audio.group(1)) if audio else None,
        filename_esubs=bool(re.search(r"(?i)\b(?:esubs?|eng(?:lish)?[\s.]?subs?)\b", release_tags)),
    )


async def probe_smart_media_metadata(
    file_path: str, ctx: SmartFilenameContext
) -> SmartMediaMetadata:
    streams = await get_streams(file_path) or []

    video = next(
        (
            s
            for s in streams
            if s.get("codec_type") == "video"
            and not (s.get("disposition") or {}).get("attached_pic")
        ),
        None,
    )

    audio_language = None
    subtitle_languages = []
    subtitle_flags = []
    audio_count = 0
    subtitle_count = 0
    audio_tracks_detail = []

    for stream in streams:
        codec_type = stream.get("codec_type")
        tags = stream.get("tags") or {}
        language = (tags.get("language") or "").strip()

        if codec_type == "audio":
            audio_count += 1
            lang_norm = normalize_language(language) or "Unknown"
            if not audio_language and language:
                if language.lower() not in {"und", "unknown", "none"}:
                    audio_language = lang_norm

            acodec = (stream.get("codec_name") or "AAC").upper()
            if acodec == "EAC3":
                acodec = "E-AC3"
            ch_num = stream.get("channels") or 2
            ch_str = "5.1" if ch_num == 6 else ("7.1" if ch_num == 8 else "2.0")
            bitrate = None
            bps = tags.get("BPS") or tags.get("bit_rate") or stream.get("bit_rate")
            if bps and str(bps).isdigit():
                bps_val = int(bps) // 1000
                if bps_val > 0:
                    bitrate = f"{bps_val}Kbps"

            audio_tracks_detail.append(
                AudioTrackDetail(
                    index=audio_count,
                    languages=lang_norm,
                    codec=acodec,
                    channels=ch_str,
                    bitrate=bitrate,
                )
            )

        elif codec_type == "subtitle":
            subtitle_count += 1
            disp = stream.get("disposition") or {}
            if disp.get("forced"):
                subtitle_flags.append("Forced")
            if disp.get("hearing_impaired"):
                subtitle_flags.append("SDH")

            if language:
                normalized = normalize_language(language)
                if normalized:
                    subtitle_languages.append(normalized)

    quality = None
    codec = None
    if video:
        with suppress(TypeError, ValueError):
            quality = quality_from_size(int(video.get("width") or 0), int(video.get("height")))
        codec = normalize_video_codec(video.get("codec_name"))

    english = any(lang.lower() in {"english", "en"} for lang in subtitle_languages)

    return SmartMediaMetadata(
        quality=quality or ctx.filename_quality,
        video_codec=codec or ctx.filename_codec,
        audio_language=audio_language or ctx.filename_audio,
        subtitle_languages=tuple(subtitle_languages),
        has_english_subtitle=english or ctx.filename_esubs,
        audio_count=audio_count,
        subtitle_count=subtitle_count,
        audio_tracks_detail=tuple(audio_tracks_detail),
        subtitle_flags=tuple(set(subtitle_flags)),
    )


def clean_component(value: str) -> str:
    value = re.sub(r"[<>:\"/\\|?*]", " ", str(value))
    # Replace en-dash / em-dash / isolated hyphens with space while preserving hyphenated technical tokens (e.g. WEB-DL)
    value = re.sub(r"(?<!\w)[-–—]|[-–—](?!\w)", " ", value)
    value = re.sub(r"[.]+", " ", value)
    value = re.sub(r"\s+", ".", value).strip(".")
    return value


def shorten_words(title: str, max_chars: int) -> str | None:
    title = clean_component(title)
    if len(title) <= max_chars:
        return title
    if max_chars <= 0:
        return None
    if title[max_chars] != "." and "." in title[:max_chars]:
        return title[:max_chars].rpartition(".")[0]
    return title[:max_chars].rstrip(".- ") or None


class SmartFilenameBuilder:
    @staticmethod
    def _identity(ctx: SmartFilenameContext) -> str:
        if ctx.season is None:
            return ""
        if ctx.episode_start is None:
            return f"S{ctx.season:02d}"
        # A bare episode number says nothing about the season; do not invent S01.
        season = f"S{ctx.season:02d}" if ctx.has_explicit_season else ""
        end = f"-E{ctx.episode_end:02d}" if ctx.episode_end is not None else ""
        return f"{season}E{ctx.episode_start:02d}{end}"

    def make_parts(
        self,
        ctx: SmartFilenameContext,
        canonical: CanonicalMetadata | None,
        media: SmartMediaMetadata,
    ) -> SmartNameParts | None:
        if ctx.media_type == SmartMediaType.UNKNOWN or (ctx.needs_match and not canonical):
            return None
        is_movie = ctx.media_type == SmartMediaType.MOVIE
        title = year = None
        if canonical:
            title = canonical.title if is_movie else canonical.series_title or canonical.title
            year = canonical.year
        title = title or ctx.title
        year = year or ctx.year
        if not clean_component(title) or (is_movie and not year):
            return None
        single = ctx.media_type == SmartMediaType.SINGLE_EPISODE
        return SmartNameParts(
            title=title,
            identity="" if is_movie else self._identity(ctx),
            year=year if is_movie else None,
            episode_title=canonical.episode_title if canonical and single else None,
            quality=media.quality or ctx.filename_quality,
            # The release's own tag beats the network the show aired on.
            ott=ctx.ott or (canonical.ott if canonical else None),
            source=ctx.source,
            audio=media.audio_language or ctx.filename_audio,
            codec=ctx.filename_codec or media.video_codec,
            esubs=media.has_english_subtitle or ctx.filename_esubs,
            extension=ctx.media_extension,
            split_suffix=ctx.split_suffix,
        )

    def build_snapshot(
        self,
        original_filename: str,
        ctx: SmartFilenameContext,
        canonical: CanonicalMetadata | None,
        media: SmartMediaMetadata,
    ) -> MetadataSnapshot:
        parts = self.make_parts(ctx, canonical, media)
        title = (
            (canonical.series_title or canonical.title if canonical else None)
            or (parts.title if parts else ctx.title)
            or ""
        )
        ep_title = (canonical.episode_title if canonical else None) or (
            parts.episode_title if parts else ""
        )
        year = str((canonical.year if canonical else None) or ctx.year or "") or None

        _, ext, split_suffix = split_media_filename(original_filename)
        tags = ctx.release_tags

        tech_pattern = re.compile(
            r"(?i)\b("
            r"480p|540p|576p|720p|1080p|1440p|2160p|4320p|4k|"
            r"hevc|h\.?265|h\.?264|x265|x264|avc1?|av1|vp9|vp8|"
            r"10bit|8bit|hdr\d*|hdr10p|hdr10\+|sdr|dovi|dolbyvision|\bdv\b|open\s*matte|remastered|60fps|ds\d*k?|uhd|remux|imax|"
            r"unrated|extended|uncut|untouched|directors\s*cut|theatrical\s*cut|upscaled|"
            r"tv-dl|predvd|s-print|hdts|pre-hd|"
            r"amzn|amazon|nf|netflix|cr|crunchyroll|sm|shemaroo|hs|hotstar|hstar|mxp|crav|snxt|zee5|jc|jiocinema|it|itunes|atv|apple\s*tv|dsnp|disney\+?|hmax|hulu|pcok|peacock|sonyliv|bms|"
            r"ddp\d*\.?\d*|dd\+?\d*\.?\d*|ac3\d*\.?\d*|aac\d*\.?\d*|dts(?:-hd)?(?:\s*ma)?|truehd|opus|flac|mp3|"
            r"hindi|english|tamil|telugu|malayalam|kannada|marathi|bengali|punjabi|japanese|korean|spanish|french|german|chinese|italian|russian|"
            r"dual\s*audio|multi\s*audio|\d+\s*dubs|multi\s*sub|esubs?|engsubs?|msubs?|hc-subs?|sdh|forced"
            r")\b"
        )

        sources = [m.group(1) for m in _SOURCE_RE.finditer(tags)]
        encoders = []
        codecs = []
        bit_depth = None
        hdr = extract_hdr_format(tags)
        flags = []
        explicit_audio_label = None

        for m in tech_pattern.finditer(tags):
            tok = m.group(0).strip(" ._-")
            tok_l = tok.lower()
            if tok_l in {"x265", "x264"}:
                encoders.append(tok)
            elif tok_l in {
                "hevc",
                "h.265",
                "h265",
                "h.264",
                "h264",
                "avc",
                "avc1",
                "av1",
                "vp9",
                "vp8",
            }:
                codecs.append(tok)
            elif tok_l in {"10bit", "8bit"}:
                bit_depth = tok
            elif tok_l in {
                "hdr",
                "hdr10",
                "hdr10p",
                "hdr10+",
                "sdr",
                "dovi",
                "dolbyvision",
                "dv",
            }:
                if not hdr:
                    hdr = tok
            elif tok_l in {
                "ds4k",
                "ds2k",
                "open matte",
                "remastered",
                "60fps",
                "imax",
                "unrated",
                "extended",
                "uncut",
                "untouched",
                "directors cut",
                "theatrical cut",
            }:
                flags.append(tok)
            elif "multi" in tok_l and "audio" in tok_l:
                explicit_audio_label = "MultiAudio"
            elif "dual" in tok_l and "audio" in tok_l:
                explicit_audio_label = "DualAudio"

        if not codecs and media.video_codec:
            codecs.append(media.video_codec)
        quality_val = media.quality or ctx.filename_quality

        if explicit_audio_label:
            audio_sum = explicit_audio_label
        elif media.audio_count >= 3:
            audio_sum = "MultiAudio"
        elif media.audio_count == 2:
            audio_sum = "DualAudio"
        elif media.audio_count == 1:
            audio_sum = media.audio_language or ctx.filename_audio or ""
        else:
            audio_sum = ctx.filename_audio or ""

        if media.subtitle_count >= 2:
            sub_sum = "MSub"
        elif media.has_english_subtitle or ctx.filename_esubs:
            sub_sum = "ESub"
        elif media.subtitle_count == 1:
            sub_sum = "Sub" if media.subtitle_languages else "ESub"
        else:
            sub_sum = ""

        ott_val = ctx.ott or (canonical.ott if canonical else None)

        return MetadataSnapshot(
            original_filename=original_filename,
            title=title,
            year=year,
            season=ctx.season,
            episode_start=ctx.episode_start,
            episode_end=ctx.episode_end,
            episode_title=ep_title or None,
            media_type=ctx.media_type,
            is_anime=ctx.is_anime,
            identity=self._identity(ctx),
            quality=quality_val,
            source_tokens=tuple(dict.fromkeys(sources)),
            encoder_tokens=tuple(dict.fromkeys(encoders)),
            codec_tokens=tuple(dict.fromkeys(codecs)),
            bit_depth=bit_depth,
            hdr=hdr,
            edition_flags=tuple(dict.fromkeys(flags)),
            audio_track_count=media.audio_count,
            audio_summary=audio_sum,
            audio_tracks=media.audio_tracks_detail,
            explicit_release_audio_label=explicit_audio_label,
            subtitle_track_count=media.subtitle_count,
            subtitle_summary=sub_sum,
            subtitle_languages=media.subtitle_languages,
            subtitle_flags=media.subtitle_flags,
            ott=ott_val,
            extension=ext or ctx.media_extension or ".mkv",
            split_suffix=split_suffix or ctx.split_suffix or "",
        )

    def render_v2(
        self,
        snapshot: MetadataSnapshot,
        prefix: str = "",
        suffix: str = "",
    ) -> str:
        clean_prefix = re.sub(r"<.*?>", "", prefix or "").replace(r"\s", " ")
        clean_suffix = re.sub(r"<.*?>", "", suffix or "").replace(r"\s", " ")

        values = []
        if snapshot.title:
            values.append(clean_component(snapshot.title))

        if snapshot.identity:
            values.append(snapshot.identity)

        if snapshot.year and snapshot.media_type == SmartMediaType.MOVIE:
            values.append(clean_component(snapshot.year))

        if snapshot.episode_title:
            values.append(clean_component(snapshot.episode_title))

        if snapshot.quality:
            values.append(clean_component(snapshot.quality))
        if snapshot.ott:
            values.append(clean_component(snapshot.ott))

        for src in snapshot.source_tokens:
            values.append(clean_component(src))
        if snapshot.hdr:
            values.append(clean_component(snapshot.hdr))
        if snapshot.bit_depth:
            values.append(clean_component(snapshot.bit_depth))

        for flag in snapshot.edition_flags:
            values.append(clean_component(flag))
        for enc in snapshot.encoder_tokens:
            values.append(clean_component(enc))
        for cod in snapshot.codec_tokens:
            values.append(clean_component(cod))

        if snapshot.audio_summary:
            values.append(clean_component(snapshot.audio_summary))
        if snapshot.subtitle_summary:
            values.append(clean_component(snapshot.subtitle_summary))

        seen = set()
        final_values = []
        for v in values:
            if v and v.lower() not in seen:
                seen.add(v.lower())
                final_values.append(v)

        stem = ".".join(final_values)
        res = apply_split_suffix(
            f"{clean_prefix}{stem}{clean_suffix}{snapshot.extension}", snapshot.split_suffix
        )
        CaptionValidator.validate(res, snapshot, is_v1=False)
        return res

    def render_v1(
        self,
        snapshot: MetadataSnapshot,
        prefix: str = "",
        suffix: str = "",
    ) -> str:
        clean_prefix = re.sub(r"<.*?>", "", prefix or "").replace(r"\s", " ")
        clean_suffix = re.sub(r"<.*?>", "", suffix or "").replace(r"\s", " ")

        values = []
        if snapshot.title:
            values.append(clean_component(snapshot.title))

        if snapshot.identity:
            values.append(snapshot.identity)

        if snapshot.year and snapshot.media_type == SmartMediaType.MOVIE:
            values.append(clean_component(snapshot.year))

        if snapshot.episode_title:
            values.append(clean_component(snapshot.episode_title))

        if snapshot.quality:
            values.append(clean_component(snapshot.quality))
        if snapshot.ott:
            values.append(clean_component(snapshot.ott))

        for src in snapshot.source_tokens:
            values.append(clean_component(src))
        if snapshot.hdr:
            values.append(clean_component(snapshot.hdr))
        if snapshot.bit_depth:
            values.append(clean_component(snapshot.bit_depth))

        for flag in snapshot.edition_flags:
            values.append(clean_component(flag))
        for enc in snapshot.encoder_tokens:
            values.append(clean_component(enc))
        for cod in snapshot.codec_tokens:
            values.append(clean_component(cod))

        if snapshot.audio_tracks:
            track_strs = []
            for trk in snapshot.audio_tracks:
                parts = [trk.languages, trk.codec, trk.channels]
                if trk.bitrate:
                    parts.append(f"~.{trk.bitrate}")
                track_strs.append(".".join(p for p in parts if p))
            rendered_tracks = f"[{' .+. '.join(track_strs)}]"
            values.append(rendered_tracks)
        elif snapshot.audio_summary:
            values.append(clean_component(snapshot.audio_summary))

        if snapshot.subtitle_summary:
            values.append(clean_component(snapshot.subtitle_summary))

        seen = set()
        final_values = []
        for v in values:
            if v and v.lower() not in seen:
                seen.add(v.lower())
                final_values.append(v)

        stem = ".".join(final_values)
        res = apply_split_suffix(
            f"{clean_prefix}{stem}{clean_suffix}{snapshot.extension}", snapshot.split_suffix
        )
        CaptionValidator.validate(res, snapshot, is_v1=True)
        return res


class CaptionValidator:
    @staticmethod
    def validate(caption: str, snapshot: MetadataSnapshot, is_v1: bool = False) -> bool:
        if not caption or not snapshot.title:
            return False

        for tok in snapshot.source_tokens:
            tok_c = clean_component(tok).lower()
            if tok_c and tok_c not in caption.lower():
                LOGGER.warning(
                    f"CaptionValidator Warning: Source token '{tok}' missing from caption '{caption}'"
                )

        for tok in snapshot.encoder_tokens:
            tok_c = clean_component(tok).lower()
            if tok_c and tok_c not in caption.lower():
                LOGGER.warning(
                    f"CaptionValidator Warning: Encoder token '{tok}' missing from caption '{caption}'"
                )

        for tok in snapshot.codec_tokens:
            tok_c = clean_component(tok).lower()
            if tok_c and tok_c not in caption.lower():
                LOGGER.warning(
                    f"CaptionValidator Warning: Codec token '{tok}' missing from caption '{caption}'"
                )

        if snapshot.hdr:
            hdr_c = clean_component(snapshot.hdr).lower()
            if hdr_c and hdr_c not in caption.lower():
                LOGGER.warning(
                    f"CaptionValidator Warning: HDR token '{snapshot.hdr}' missing from caption '{caption}'"
                )

        if snapshot.split_suffix and not caption.endswith(snapshot.split_suffix):
            LOGGER.warning(
                f"CaptionValidator Warning: Split suffix '{snapshot.split_suffix}' missing from end of caption '{caption}'"
            )

        return True


TV_REDUCTION_ORDER = (
    "episode_title",
    "esubs",
    "ott",
    "audio",
    "source",
    "codec",
)

MOVIE_REDUCTION_ORDER = (
    "esubs",
    "ott",
    "audio",
    "source",
    "codec",
)


class SmartNameFitter:
    def fit(
        self,
        parts: SmartNameParts,
        media_type: SmartMediaType,
        prefix: str = "",
        suffix: str = "",
    ) -> str | None:
        """File name that leaves room for the affixes the uploader adds."""
        clean_prefix = re.sub(r"<.*?>", "", prefix or "").replace(r"\s", " ")
        clean_suffix = re.sub(r"<.*?>", "", suffix or "").replace(r"\s", " ")

        affix_overhead = len(clean_prefix) + len(clean_suffix)
        max_length = 60 - affix_overhead

        def render():
            title_c = clean_component(parts.title)
            values = [title_c]
            if parts.identity:
                values.append(clean_component(parts.identity))
            if parts.year:
                values.append(clean_component(parts.year))
            if parts.episode_title:
                values.append(clean_component(parts.episode_title))
            if parts.quality:
                values.append(clean_component(parts.quality))
            if parts.ott:
                values.append(clean_component(parts.ott))
            if parts.source:
                values.append(clean_component(parts.source))
            if parts.audio:
                values.append(clean_component(parts.audio))
            if parts.codec:
                values.append(clean_component(parts.codec))
            if parts.esubs:
                values.append("ESubs")

            base = ".".join(v for v in values if v)
            return f"{base}{parts.extension}{parts.split_suffix}"

        candidate = render()
        if len(candidate) <= max_length:
            return candidate

        reduction_order = (
            TV_REDUCTION_ORDER if media_type != SmartMediaType.MOVIE else MOVIE_REDUCTION_ORDER
        )

        for field in reduction_order:
            if field == "esubs":
                parts.esubs = False
            else:
                setattr(parts, field, None)

            candidate = render()
            if len(candidate) <= max_length:
                return candidate

        fixed_parts = []
        if parts.identity:
            fixed_parts.append(clean_component(parts.identity))
        if parts.year:
            fixed_parts.append(clean_component(parts.year))
        if parts.quality:
            fixed_parts.append(clean_component(parts.quality))
        fixed_str = ".".join(fixed_parts)
        if fixed_str:
            fixed_str = f".{fixed_str}"

        non_title_overhead = len(
            f"{fixed_str}{parts.extension}{parts.split_suffix}"
        )
        title_budget = max_length - non_title_overhead

        shortened = shorten_words(parts.title, title_budget)
        if shortened:
            parts.title = shortened
            candidate = render()
            if len(candidate) <= max_length:
                return candidate

        return None


class SmartAutoRename:
    def __init__(self, resolver: CanonicalMetadataResolver | None = None):
        self.resolver = resolver or CanonicalMetadataResolver()
        self.builder = SmartFilenameBuilder()
        self.fitter = SmartNameFitter()

    async def rename(
        self,
        file_path: str,
        prefix: str = "",
        suffix: str = "",
        media_id: str | None = None,
    ) -> str:
        new_path, _ = await self.rename_get_meta(
            file_path, prefix=prefix, suffix=suffix, media_id=media_id
        )
        return new_path

    async def rename_get_meta(
        self,
        file_path: str,
        prefix: str = "",
        suffix: str = "",
        media_id: str | None = None,
    ) -> tuple[str, dict]:
        filename = ospath.basename(file_path)
        meta = {}

        if not await is_video_media(file_path):
            LOGGER.info(f"Smart Autorename skipped (non-video media): {filename}")
            return file_path, meta

        ctx = parse_smart_filename(filename)
        if ctx.media_type == SmartMediaType.UNKNOWN or not (ctx.searchable or media_id):
            LOGGER.info(f"Smart Autorename skipped (no clear movie or episode name): {filename}")
            return file_path, meta

        media = await probe_smart_media_metadata(file_path, ctx)

        canonical = None
        if media_id:
            canonical = await self.resolver.resolve_by_id(
                raw_id=media_id,
                media_type=ctx.media_type.value,
                season=ctx.season,
                episode=ctx.episode_start,
            )
            if canonical and canonical.series_title and ctx.media_type == SmartMediaType.MOVIE:
                LOGGER.info(f"Smart Autorename skipped (no episode number): {filename}")
                return file_path, meta
            if canonical and not canonical.series_title:
                ctx.media_type = SmartMediaType.MOVIE
                ctx.season = ctx.episode_start = ctx.episode_end = None
        if not canonical and ctx.title and ctx.searchable:
            if (
                ctx.media_type in (SmartMediaType.SINGLE_EPISODE, SmartMediaType.EPISODE_RANGE)
                and ctx.season is not None
                and ctx.episode_start is not None
            ):
                canonical = await self.resolver.resolve_episode(
                    series_title=ctx.title,
                    season=ctx.season,
                    episode=ctx.episode_start,
                    year=ctx.year,
                    is_anime=ctx.is_anime,
                )
            else:
                canonical = await self.resolver.resolve_title(
                    title=ctx.title,
                    year=ctx.year,
                    media_type=ctx.media_type.value,
                    is_anime=ctx.is_anime,
                )

        # An absolute number ("One Piece - 1085") becomes the provider's SxxExx;
        # a season written in the name is never overridden.
        if (
            canonical
            and not ctx.has_explicit_season
            and ctx.episode_start is not None
            and canonical.season is not None
            and canonical.episode is not None
        ):
            if (
                ctx.media_type == SmartMediaType.EPISODE_RANGE
                and ctx.episode_end is not None
                and ctx.episode_start is not None
            ):
                ep_diff = ctx.episode_end - ctx.episode_start
                ctx.episode_start = canonical.episode
                ctx.episode_end = canonical.episode + ep_diff
            else:
                ctx.episode_start = canonical.episode
            ctx.season = canonical.season
            ctx.has_explicit_season = True

        parts = self.builder.make_parts(ctx, canonical, media)

        if not parts:
            LOGGER.warning(
                f"Smart Autorename skipped: required metadata unavailable for {filename}"
            )
            return file_path, meta

        snapshot = self.builder.build_snapshot(filename, ctx, canonical, media)
        smart_caption_v1_val = self.builder.render_v1(snapshot, prefix=prefix, suffix=suffix)
        smart_caption_v2_val = self.builder.render_v2(snapshot, prefix=prefix, suffix=suffix)

        meta = {
            "show_name": snapshot.title or "",
            "season": f"{snapshot.season:02d}" if snapshot.season is not None else "",
            "episode": f"{snapshot.episode_start:02d}"
            if snapshot.episode_start is not None
            else "",
            "title": snapshot.episode_title or "",
            "year": str(snapshot.year or ""),
            "source": snapshot.ott or (snapshot.source_tokens[0] if snapshot.source_tokens else ""),
            "codec": ", ".join(snapshot.codec_tokens)
            if snapshot.codec_tokens
            else (parts.codec or ""),
            "encoder": ", ".join(snapshot.encoder_tokens) if snapshot.encoder_tokens else "",
            "quality": snapshot.quality or parts.quality or "",
            "bit_depth": snapshot.bit_depth or "",
            "hdr": snapshot.hdr or "",
            "audio_summary": snapshot.audio_summary or "",
            "subtitle": snapshot.subtitle_summary or "",
            "split_suffix": snapshot.split_suffix or "",
            "smartcaption": smart_caption_v2_val,
            "smartcaptionv1": smart_caption_v1_val,
            "smartcaptionv2": smart_caption_v2_val,
        }

        new_name = self.fitter.fit(
            parts,
            media_type=ctx.media_type,
            prefix=prefix,
            suffix=suffix,
        )

        if not new_name:
            LOGGER.warning(f"Smart Autorename skipped (affixes leave no room): {filename}")
            return file_path, meta

        new_path = ospath.join(ospath.dirname(file_path), new_name)
        if new_path != file_path:
            if await aiopath.exists(new_path):
                LOGGER.warning(f"Smart Autorename skipped ({new_name} already exists): {filename}")
                return file_path, {}

            LOGGER.info(f"Smart Autorename: {filename} -> {new_name}")
            await rename(file_path, new_path)

        return new_path, meta


async def is_video_media(file_path: str) -> bool:
    doc_type = await get_document_type(file_path)
    if doc_type and isinstance(doc_type, (tuple, list)) and doc_type[0]:
        return True
    stem, ext, split = split_media_filename(ospath.basename(file_path))
    return ext in {
        ".mkv",
        ".mp4",
        ".avi",
        ".webm",
        ".flv",
        ".mov",
        ".m4v",
        ".3gp",
        ".ts",
        ".m2ts",
        ".wmv",
        ".asf",
        ".divx",
        ".ogv",
        ".vob",
        ".mpg",
        ".mpeg",
    }


async def resolve_listener_media_id(listener, up_path: str) -> None:
    """Resolve the -id override into listener.file_details["media_id_info"]."""
    from .smart_autorename_providers import parse_media_id_override

    if not (listener.is_leech and listener.media_id):
        return
    try:
        if not parse_media_id_override(listener.media_id):
            return
        prefer_tv = await aiopath.isdir(up_path)
        if not prefer_tv:
            ctx_probe = parse_smart_filename(ospath.basename(up_path))
            prefer_tv = ctx_probe.media_type in (
                SmartMediaType.SINGLE_EPISODE,
                SmartMediaType.EPISODE_RANGE,
                SmartMediaType.SEASON_PACK,
            )
        resolved_info = await CanonicalMetadataResolver().resolve_media_id_info(
            listener.media_id, prefer_tv=prefer_tv
        )
        if resolved_info:
            listener.file_details["media_id_info"] = resolved_info
    except Exception as exc:
        LOGGER.warning(f"Media ID resolution failed for '{listener.media_id}': {exc}")


async def apply_listener_smart_autorename(
    listener, up_path: str, prefix: str, suffix: str
) -> str:
    """Rename a leech file or folder tree in place and return its path.

    A file that cannot be renamed keeps its name; it never stops the task.
    """
    from .bot_utils import sync_to_async

    renamer = SmartAutoRename()
    is_file = await aiopath.isfile(up_path)
    if is_file:
        paths = [up_path]
    else:
        tree = await sync_to_async(list, os_walk(up_path))
        paths = [ospath.join(root, name) for root, _, files in tree for name in sorted(files)]
    orig_names = listener.file_details.setdefault("orig_filenames", {})
    metadata = listener.file_details.setdefault("smart_metadata", {})
    for path in paths:
        if listener.is_cancelled:
            break
        old_name = ospath.basename(path)
        try:
            new_path, meta = await renamer.rename_get_meta(
                path, prefix=prefix, suffix=suffix, media_id=listener.media_id or None
            )
        except Exception as exc:
            LOGGER.warning(f"Smart Autorename skipped for {old_name}: {exc}")
            continue
        new_name = ospath.basename(new_path)
        if new_name != old_name:
            orig_names[new_name] = old_name
        if meta:
            metadata[new_name] = meta
        if is_file:
            up_path = new_path
            listener.name = new_name
    return up_path


def apply_split_suffix(caption: str, s_suf: str) -> str:
    if not s_suf or caption.endswith(s_suf):
        return caption
    if s_suf.startswith(".part") and re.search(
        rf"{_MEDIA_EXT_PATTERN}$", s_suf, flags=re.IGNORECASE
    ):
        ext_match = re.search(rf"({_MEDIA_EXT_PATTERN})$", caption, flags=re.IGNORECASE)
        if ext_match:
            ext = ext_match.group(1)
            if s_suf.lower().endswith(ext.lower()):
                return f"{caption[: -len(ext)]}{s_suf}"
    return f"{caption}{s_suf}"


def smart_caption_context(file_details: dict, name: str) -> dict:
    """Caption fields for an uploaded file, including split parts of renamed files."""
    # A split chunk (.mkv.001 or .part003.mkv) inherits its parent file's data.
    _, _, split_suffix = split_media_filename(name)
    parent = name
    if split_suffix:
        parent = name[: -len(split_suffix)]
        if split_suffix.lower().startswith(".part") and not re.search(
            rf"(?i){_MEDIA_EXT_PATTERN}$", parent
        ):
            parent += ospath.splitext(split_suffix)[1]

    originals = file_details.get("orig_filenames", {})
    display_orig = originals.get(name) or originals.get(parent) or name
    metadata = file_details.get("smart_metadata", {})
    smart_meta = metadata.get(name) or metadata.get(parent) or {}
    smartcaption = smart_meta.get("smartcaption") or display_orig
    return {
        "display_orig": display_orig,
        "smart_meta": smart_meta,
        "smartcaption": apply_split_suffix(smartcaption, split_suffix),
        "smartcaptionv1": apply_split_suffix(
            smart_meta.get("smartcaptionv1") or smartcaption, split_suffix
        ),
        "smartcaptionv2": apply_split_suffix(
            smart_meta.get("smartcaptionv2") or smartcaption, split_suffix
        ),
    }
