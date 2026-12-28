"""Validated stream-copy timelines with continuous, original-format subtitles."""

import asyncio
import hashlib
import json
import os
import re
import shutil
import struct
import tempfile
from collections import Counter
from contextlib import suppress
from decimal import Decimal, InvalidOperation
from pathlib import Path
from secrets import token_hex

from langcodes import Language
from langcodes import find as find_language

from .merge_fonts import namespace_font
from .merge_order import episode_sort_key
from .merge_subtitles import (
    clip_document,
    conform_document,
    join_documents,
    read_document,
    rename_fonts,
    repair_srt,
)

_HDR_TRANSFERS = {"smpte2084", "arib-std-b67"}
_SUBTITLE_ROLES = {"forced", "signs", "sdh", "cc", "hi"}
# Subtitle codecs Matroska stores as they are; others are converted or left out.
_MATROSKA_SUBTITLES = {"subrip", "ass", "webvtt", "hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle"}


def _mkvmerge_binary():
    found = shutil.which("mkvmerge")
    if found:
        return found
    if os.name == "nt":
        candidate = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "MKVToolNix" / "mkvmerge.exe"
        if candidate.is_file():
            return str(candidate)
    return None


def _mkvextract_binary(mkvmerge):
    sibling = Path(mkvmerge).with_name("mkvextract.exe" if os.name == "nt" else "mkvextract")
    return str(sibling) if sibling.is_file() else shutil.which("mkvextract")


def _font_names(data, *, offset=0):
    """Read only the SFNT name table needed to detect conflicting font identity."""
    if data[:4] == b"ttcf" and offset == 0:
        if len(data) < 12:
            raise ValueError("A font attachment has an invalid TTC header.")
        count = struct.unpack_from(">I", data, 8)[0]
        directory_end = 12 + count * 4
        if not 1 <= count <= 256 or directory_end > len(data):
            raise ValueError("A font attachment has an invalid TTC face directory.")
        names = set()
        for index in range(count):
            face = struct.unpack_from(">I", data, 12 + index * 4)[0]
            if face < directory_end:
                raise ValueError("A font attachment has an invalid TTC face offset.")
            names.update(_font_names(data, offset=face))
        return names
    if offset + 12 > len(data):
        raise ValueError("A font attachment has an invalid SFNT header.")
    table_count = struct.unpack_from(">H", data, offset + 4)[0]
    if table_count > 256:
        raise ValueError("A font attachment has too many tables.")
    name_offset = None
    for index in range(table_count):
        record = offset + 12 + 16 * index
        if record + 16 > len(data):
            raise ValueError("A font attachment has a truncated table directory.")
        tag, _, table_offset, table_length = struct.unpack_from(">4sIII", data, record)
        if tag == b"name":
            if table_offset + table_length > len(data):
                raise ValueError("A font attachment has an invalid name table.")
            name_offset = table_offset
            break
    if name_offset is None or name_offset + 6 > len(data):
        raise ValueError("A font attachment has no readable name table.")
    _, count, string_offset = struct.unpack_from(">HHH", data, name_offset)
    if count > 2048:
        raise ValueError("A font attachment has too many name records.")
    names = {1: set(), 2: set(), 6: set(), 16: set(), 17: set()}
    for index in range(count):
        record = name_offset + 6 + 12 * index
        if record + 12 > len(data):
            raise ValueError("A font attachment has truncated name records.")
        platform, _, _, name_id, length, relative = struct.unpack_from(">HHHHHH", data, record)
        if name_id not in names or length > 4096:
            continue
        start = name_offset + string_offset + relative
        if start + length > len(data):
            raise ValueError("A font attachment has an invalid name string.")
        encoding = "utf-16-be" if platform in {0, 3} else "mac-roman"
        value = data[start:start + length].decode(encoding, errors="replace").strip().casefold()
        if value:
            names[name_id].add(value)
    family = names[16] or names[1]
    style = names[17] or names[2] or {"regular"}
    if not family and not names[6]:
        raise ValueError("A font attachment has no usable family or PostScript name.")
    return {("family-style", f, s) for f in family for s in style} | {
        ("postscript", value) for value in names[6]
    }


def _note(listener, text):
    """Remember something the user must be told once the merge completes."""
    notes = getattr(listener, "merge_notes", None)
    if notes is None:
        notes = listener.merge_notes = []
    if text not in notes:
        notes.append(text)


def _progress(listener, low, high, *, path=None, total=0, log=None, seconds=0):
    """Report a stage from its output size, or from an FFmpeg progress file."""
    report = getattr(listener, "merge_progress", None)
    if report is None:
        return None

    def update():
        done = 0
        with suppress(OSError, ValueError, IndexError):
            if log:
                with open(log, "rb") as file_:
                    file_.seek(max(0, os.path.getsize(log) - 2048))
                    done = int(file_.read().rsplit(b"out_time_us=", 1)[1].split()[0]) / 1_000_000 / float(seconds)
            else:
                done = os.path.getsize(path) / total
        report(low + (high - low) * min(1, max(0, done)))

    return update


async def _run(arguments, listener, *, timeout=12 * 60 * 60, progress=None):
    if listener.is_cancelled:
        return -1, "Merge was cancelled."
    process = await asyncio.create_subprocess_exec(
        *map(str, arguments),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    listener.subproc = process
    communication = asyncio.create_task(process.communicate())
    elapsed = 0
    try:
        while not communication.done():
            if listener.is_cancelled:
                process.terminate()
                try:
                    await asyncio.wait_for(asyncio.shield(communication), 5)
                except TimeoutError:
                    process.kill()
                    await communication
                return -1, "Merge was cancelled."
            if elapsed >= timeout:
                process.kill()
                await communication
                return -1, "Merge processing timed out."
            try:
                await asyncio.wait_for(asyncio.shield(communication), 1)
            except TimeoutError:
                elapsed += 1
                if progress:
                    progress()
        stdout, stderr = await communication
        # Inspection commands write their machine-readable payload to stdout.
        # Tools may also emit harmless warnings on stderr while succeeding;
        # returning that warning or truncating a large payload would corrupt
        # otherwise valid JSON or framemd5 output. Bound only error diagnostics.
        # MKVToolNix exits 1 on warnings (e.g. regenerated duplicate track UIDs).
        # The finished artifact still has to pass every preservation check.
        warning = process.returncode == 1 and Path(str(arguments[0])).stem.casefold() in {"mkvmerge", "mkvextract"}
        if process.returncode == 0 or warning:
            return 0, stdout.decode(errors="replace").strip()
        diagnostic = (stderr or stdout).decode(errors="replace")[-16000:].strip()
        return process.returncode, diagnostic
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
        if not communication.done():
            await communication
        if listener.subproc is process:
            listener.subproc = None


async def _json_command(arguments, listener):
    # Listing packets reads the whole file, which can take long on a slow disk.
    code, output = await _run(arguments, listener, timeout=3 * 60 * 60)
    if code:
        raise ValueError(output or f"Media inspection failed (exit {code}).")
    try:
        return json.loads(output)
    except json.JSONDecodeError as error:
        raise ValueError("Media inspection returned invalid JSON.") from error


def _tracks(identity, kind):
    return [track for track in identity.get("tracks", []) if track.get("type") == kind]


def _av_identity(layout, *, allow_video_headers=False):
    fields = (
        "codec_id", "codec_private_data", "pixel_dimensions",
        "display_dimensions", "audio_sampling_frequency", "audio_channels",
    )
    def value(track, field):
        properties = track.get("properties") or {}
        codec = str(properties.get("codec_id") or "")
        if field == "codec_private_data":
            if allow_video_headers and codec in {"V_MPEG4/ISO/AVC", "V_MPEGH/ISO/HEVC", "V_AV1"}:
                return None
            # These headers also hold per-file details such as checksums and encoder delay.
            if codec in {"A_FLAC", "A_OPUS"} or codec.startswith("A_AAC"):
                return None
        return properties.get(field)

    return [(track.get("type"), tuple(value(track, field) for field in fields)) for track in layout]


def _same_format(first, second):
    """Compare what both files report; MP4 leaves out several Matroska properties."""
    return all(
        left == right or left is None or right is None
        for (_, before), (_, after) in zip(
            _av_identity(first, allow_video_headers=True), _av_identity(second, allow_video_headers=True), strict=True)
        for left, right in zip(before, after, strict=True)
    )


def _av_streams(probe):
    return [stream for stream in probe.get("streams") or []
            if stream.get("codec_type") in {"video", "audio"}
            and not (stream.get("disposition") or {}).get("attached_pic")]


def _tag(stream, key):
    value = str((stream.get("tags") or {}).get(key) or "")
    return "" if key == "language" and value.casefold() == "und" else value


def pair_streams(wanted, available):
    """Pair each wanted track with one of the same type, by language and title before position."""
    rest = list(available)
    pairs = [None] * len(wanted)
    for keys in (("language", "title"), ("language",), ()):
        for index, stream in enumerate(wanted):
            if pairs[index] is None:
                pairs[index] = next((
                    item for item in rest if item.get("codec_type") == stream.get("codec_type")
                    and all(_tag(item, key) == _tag(stream, key) for key in keys)
                ), None)
                if pairs[index] is not None:
                    rest.remove(pairs[index])
    return pairs, rest


def aligned_streams(reference, probe):
    """A/V streams of one item in the first item's track order."""
    pairs, rest = pair_streams(_av_streams(reference), _av_streams(probe))
    return [stream for stream in pairs if stream] + rest


def comparable_probes(probes):
    """Pair up tracks and fill missing SDR colour labels before comparing items."""
    items = [[dict(stream) for stream in aligned_streams(probes[0], probe)] for probe in probes]
    for streams in zip(*items, strict=False):
        # An unlabelled video next to an HDR one is a real difference.
        if {stream.get("color_transfer") for stream in streams} & _HDR_TRANSFERS:
            continue
        for field in ("color_space", "color_transfer", "color_primaries"):
            label = next((stream[field] for stream in streams if stream.get(field) not in {None, "unknown", "unspecified"}), None)
            for stream in streams:
                if stream.get(field) in {None, "unknown", "unspecified"}:
                    stream[field] = label
    return [{"streams": streams} for streams in items]


def _note_languages(listener, tracks):
    for position, streams in enumerate(tracks, 1):
        languages = list(dict.fromkeys(filter(None, (_tag(stream, "language") for stream in streams if stream))))
        if len(languages) > 1:
            _note(listener, f"Audio track {position} changes language between videos ({', '.join(languages)}).")


def _chapter_timestamp(value):
    try:
        result = Decimal(str(value))
        if not result.is_finite():
            raise ValueError("The A/V timeline has a non-finite timestamp.")
        return result
    except (InvalidOperation, TypeError) as error:
        raise ValueError("The A/V timeline has an invalid chapter timestamp.") from error


def _origin(probe):
    starts = []
    for stream in probe.get("streams") or []:
        if stream.get("codec_type") not in {"video", "audio"}:
            continue
        if (stream.get("disposition") or {}).get("attached_pic"):
            continue
        if stream.get("start_time") is not None:
            starts.append(_chapter_timestamp(stream["start_time"]))
    return min(starts) if starts else Decimal(0)


def _video_span(probe):
    video = next(
        (stream for stream in probe.get("streams") or []
         if stream.get("codec_type") == "video"
         and not (stream.get("disposition") or {}).get("attached_pic")),
        None,
    )
    if video is None:
        raise ValueError("A selected item has no playable video stream.")
    value = video.get("duration")
    absolute_end = value is None
    if value is None and (video.get("tags") or {}).get("DURATION"):
        clock = str(video["tags"]["DURATION"]).split(":")
        if len(clock) == 3:
            value = sum(_chapter_timestamp(part) * scale for part, scale in zip(clock, (3600, 60, 1), strict=True))
    if value is None:
        value = (probe.get("format") or {}).get("duration")
    duration = _chapter_timestamp(value)
    if absolute_end:
        duration -= _video_origin(probe)
    if duration <= 0:
        raise ValueError("A selected item has no finite video duration.")
    return duration


def _video_origin(probe):
    video = next((stream for stream in probe.get("streams") or []
                  if stream.get("codec_type") == "video"
                  and not (stream.get("disposition") or {}).get("attached_pic")), {})
    return _chapter_timestamp(video.get("start_time") or 0)


def _chapter_name(path):
    name = Path(path).stem
    return re.sub(r"^\d{1,8}\s+-\s+", "", name).replace("\r", " ").replace("\n", " ")[:200]


def _sidecar_video(sidecar, videos):
    """The one video a subtitle file names, or None when that is not certain."""
    path = Path(sidecar)
    stem = path.stem.casefold()
    exact = [video for video in videos if Path(video).stem.casefold() == stem]
    if exact:
        return exact[0] if len(exact) == 1 else None
    # Season packs keep subtitles in a folder named after the video.
    folders = [video for video in videos if Path(video).stem.casefold() == path.parent.name.casefold()]
    if len(folders) == 1:
        return folders[0]
    named = []
    for video in videos:
        name = Path(video).stem.casefold()
        label = stem[len(name):]
        if stem.startswith(name) and label[0] in "._- [(" and not re.search(
            r"(?:^|[^a-z])(?:part|pt|cd|disc|ep?)[ ._-]*\d", label
        ):
            named.append(video)
    if named:
        longest = max(len(Path(video).stem) for video in named)
        named = [video for video in named if len(Path(video).stem) == longest]
        return named[0] if len(named) == 1 else None
    episode = episode_sort_key(path.name)[:3]
    same = [video for video in videos if episode[0] == 0 and episode_sort_key(Path(video).name)[:3] == episode]
    return same[0] if len(same) == 1 else None


def associate_sidecars(videos, sidecars):
    """Return ({video: [subtitle files]}, [files that match no single video])."""
    selected = {}
    unmatched = []
    known = {str(Path(sidecar)).casefold() for sidecar in sidecars}
    for sidecar in sidecars:
        path = Path(sidecar)
        suffix = path.suffix.casefold()
        if suffix == ".sub" and str(path.with_suffix(".idx")).casefold() in known:
            continue
        video = None
        if suffix != ".idx" or str(path.with_suffix(".sub")).casefold() in known:
            # Nearest folder first, so equal names in other sources cannot win.
            for folder in path.parents:
                nearby = [item for item in videos if folder in Path(item).parents]
                if nearby and (video := _sidecar_video(sidecar, nearby)):
                    break
        if video:
            selected.setdefault(video, []).append(sidecar)
        else:
            unmatched.append(sidecar)
    return selected, unmatched


def _language_code(word):
    """IETF code for a subtitle filename word such as en, jpn, pt-BR or English."""
    if re.fullmatch(r"[a-z]{2,3}(?:-(?:[a-z]{2}|[a-z]{4}|\d{3}))?", word):
        language = Language.get(word)
        # Longer codes are mostly rare languages that look like ordinary words.
        if language.is_valid() and len(language.language or "") == 2:
            return word
    elif re.fullmatch(r"[a-z]{4,}", word) and word not in _SUBTITLE_ROLES:
        with suppress(LookupError):
            return find_language(word).to_tag()
    return None


def _sidecar_tags(video, sidecar):
    stem, name = Path(sidecar).stem.casefold(), Path(video).stem.casefold()
    label = stem[len(name):] if stem.startswith(name) else stem
    label = re.sub(r"\b(zh|pt|es|en|fr|sr)_(?=[a-z]{2}\b|[a-z]{4}\b)", r"\1-", label)
    words = [word for word in re.split(r"[._\s\[\]()]+", label) if word]
    words = [part for word in words for part in ([word] if _language_code(word) else word.split("-")) if part][-4:]
    # "hi" means hearing impaired only after another language; alone it is Hindi.
    languages = [code for word in words if (word == "hi" or word not in _SUBTITLE_ROLES) and (code := _language_code(word))]
    language = next((code for code in languages if code != "hi"), languages[0] if languages else None)
    roles = {word for word in words if word in _SUBTITLE_ROLES and not (word == "hi" and language == "hi")}
    return language, "forced" in roles, bool(roles & {"sdh", "cc", "hi"}), "signs" in roles


def validate_merge_encode_profile(profile):
    """Reject profile features the single-timeline command cannot honor."""
    if not isinstance(profile, dict):
        return "A merge encode profile is required."
    if profile.get("container") not in (None, "auto", "mkv"):
        return "Merge encoding outputs MKV. Choose Auto or MKV in the profile."
    # shortcut: 5fish runs for individual encodes, add it here when timeline encoding is verified.
    if profile.get("svtav1_variant") == "5fish":
        return "SVT-AV1 (5fish · Anime) is available for individual encodes only."
    video = profile.get("video_params") or {}
    if (
        profile.get("subtitle_mode", "copy") != "copy"
        or profile.get("video_codec") == "copy"
        or profile.get("audio_codec") == "copy"
        or any(profile.get(key) for key in ("cover_image", "rename", "metadata", "disposition"))
        or video.get("extra_params")
    ):
        return (
            "This merge encode profile requests copy, burn-in, subtitle exclusion, "
            "metadata, or extra processing that cannot be preserved safely."
        )
    if any(video.get(key) is not None for key in ("fast_decode", "keyint_seconds")):
        return "Fast-decode and keyframe interval profile settings are not supported for one continuous merge."
    if video.get("fps_mode", "vfr") not in {"vfr", "auto"}:
        return "This merge encode profile requests an unsupported frame-rate mode."
    if profile.get("video_codec") not in {"libx264", "libx265"} and (
        video.get("level") or video.get("profile") not in (None, 0, "0")
    ):
        return "This merge encode profile requests a codec level or profile this timeline encoder cannot honor."
    return ""


def _write_chapters(path, starts, files):
    lines = []
    for index, (start, file_) in enumerate(zip(starts, files, strict=True), 1):
        milliseconds = int((start * 1000).to_integral_value())
        hours, remainder = divmod(milliseconds, 3_600_000)
        minutes, remainder = divmod(remainder, 60_000)
        seconds, millis = divmod(remainder, 1000)
        lines.append(f"CHAPTER{index:02d}={hours:02d}:{minutes:02d}:{seconds:02d}.{millis:03d}")
        lines.append(f"CHAPTER{index:02d}NAME={_chapter_name(file_)}")
    Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")


async def _concat_av(files, probes, target, working, listener):
    """Try native FFmpeg concat only for matching, zero-origin A/V layouts."""
    layouts = []
    durations = []
    fields = ("index", "codec_type", "codec_name", "profile", "level", "width", "height",
              "pix_fmt", "sample_fmt", "sample_rate", "channels", "channel_layout",
              "time_base", "r_frame_rate", "extradata_hash")
    for file_, probe in zip(files, probes, strict=True):
        format_ = probe.get("format") or {}
        streams = [stream for stream in probe.get("streams") or []
                   if stream.get("codec_type") in {"video", "audio"}]
        # Unproven headers and shifted origins keep the existing MKVToolNix path.
        if (any(char in str(file_) for char in "\r\n") or not streams
            or format_.get("start_time") is None or format_.get("duration") is None
            # Opus pre-skip can hide negative packet times behind a zero stream start.
            or any(stream.get("codec_name") == "opus" or not stream.get("extradata_hash")
                   or (stream.get("disposition") or {}).get("attached_pic")
                   for stream in streams)
            or _origin(probe) != 0 or _chapter_timestamp(format_.get("start_time")) != 0):
            return False
        duration = _chapter_timestamp(format_.get("duration"))
        if duration <= 0:
            return False
        ends = []
        for stream in streams:
            origin = _chapter_timestamp(stream.get("start_time") or 0)
            tags = stream.get("tags") or {}
            if stream.get("duration") is not None:
                end = origin + _chapter_timestamp(stream["duration"])
            elif tags.get("DURATION"):
                parts = tags["DURATION"].split(":")
                if len(parts) != 3:
                    return False
                end = sum(_chapter_timestamp(part) * scale for part, scale in zip(parts, (3600, 60, 1), strict=True))
                if tags.get("_STATISTICS_WRITING_APP"):
                    end += origin
            else:
                return False
            ends.append(end)
        # A subtitle tail or inaccurate container duration must not insert A/V gaps.
        if abs(max(ends) - duration) > Decimal("0.002"):
            return False
        durations.append(duration)
        layouts.append([
            # A FLAC header holds a checksum of its own file, so it always differs.
            (tuple(None if field == "extradata_hash" and stream.get("codec_name") == "flac" else stream.get(field)
                   for field in fields),
             tuple((stream.get("tags") or {}).get(key) for key in ("language", "title")),
             stream.get("disposition"), stream.get("side_data_list"))
            for stream in streams
        ])
    if any(layout != layouts[0] for layout in layouts[1:]):
        return False

    manifest = Path(working) / "timeline.ffconcat"
    manifest.write_text("ffconcat version 1.0\n" + "".join(
        "file 'file:" + Path(file_).resolve().as_posix().replace("'", "'\\''") + f"'\nduration {duration:f}\n"
        for file_, duration in zip(files, durations, strict=True)
    ), encoding="utf-8")
    metadata = Path(working) / "timeline.ffmetadata"
    chapters = [";FFMETADATA1"]
    start = Decimal(0)
    for duration in durations:
        end = start + duration
        chapters.append(f"[CHAPTER]\nTIMEBASE=1/1000000\nSTART={int(start * 1000000)}\nEND={int(end * 1000000)}")
        start = end
    metadata.write_text("\n".join(chapters) + "\n", encoding="utf-8")
    command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-xerror", "-nostdin", "-y", "-copyts",
               "-f", "concat", "-safe", "0", "-protocol_whitelist", "file", "-auto_convert", "0",
               "-i", str(manifest), "-i", files[0], "-f", "ffmetadata", "-i", str(metadata)]
    for stream in probes[0]["streams"]:
        if stream.get("codec_type") in {"video", "audio"}:
            command += ["-map", f"0:{stream['index']}"]
    # The concat demuxer does not forward source-level metadata.
    command += ["-c", "copy", "-map_metadata", "1", "-map_chapters", "2", "-default_mode", "passthrough",
                "-avoid_negative_ts", "disabled"]
    for position, stream in enumerate(stream for stream in probes[0]["streams"]
                                      if stream.get("codec_type") in {"video", "audio"}):
        flags = "+".join(key for key, value in (stream.get("disposition") or {}).items() if value)
        command += [f"-disposition:{position}", flags or "0"]
    command.append(target)
    code, _ = await _run(command, listener)
    if listener.is_cancelled:
        raise ValueError("Merge was cancelled.")
    if code:
        return False
    try:
        result = await _json_command(
            ["ffprobe", "-v", "error", "-show_streams", "-show_chapters", "-show_format", "-show_data_hash", "sha256", "-of", "json", target], listener,
        )
        duration = _chapter_timestamp((result.get("format") or {}).get("duration"))
    except (OSError, ValueError):
        return False
    actual = result.get("streams") or []
    original = [stream for stream in probes[0]["streams"] if stream.get("codec_type") in {"video", "audio"}]
    preserved = ("codec_type", "codec_name", "width", "height", "sample_rate", "channels", "extradata_hash", "disposition")
    return (len(actual) == len(original)
            and abs(duration - sum(durations)) <= Decimal("0.003")
            and all(all(before.get(field) == after.get(field) for field in preserved)
                    and all((before.get("tags") or {}).get(key) == (after.get("tags") or {}).get(key)
                            for key in ("language", "title"))
                    and abs(_chapter_timestamp(before.get("start_time") or 0)
                            - _chapter_timestamp(after.get("start_time") or 0)) <= Decimal("0.003")
                    for before, after in zip(original, actual, strict=True)))


async def _attachment_records(extractor, file_, attachments, working, listener, *, retain=False):
    records = []
    for index, attachment in enumerate(attachments):
        target = os.path.join(working, f"attachment-{token_hex(8)}-{index}")
        code, diagnostic = await _run(
            [extractor, file_, "attachments", f"{attachment['id']}:{target}"],
            listener,
            timeout=120,
        )
        if code:
            raise ValueError(f"Could not inspect a source attachment: {diagnostic or code}")
        content = Path(target).read_bytes()
        name = str(attachment.get("file_name") or "")
        mime = str(attachment.get("content_type") or "")
        digest = hashlib.sha256(content).hexdigest()
        font = name.casefold().endswith((".ttf", ".otf", ".ttc", ".otc")) or mime.casefold().startswith("font/")
        font_names = set()
        if font:
            # An unreadable font is still copied; it just cannot be compared by name.
            with suppress(ValueError, struct.error):
                font_names = _font_names(content)
        records.append({
            "id": attachment["id"], "name": name, "mime": mime,
            "hash": digest, "font_names": font_names, "path": target,
        })
        if not retain:
            os.remove(target)
    return records


async def _select_attachments(executable, files, identities, working, listener):
    # MKVToolNix presents MP4 attached pictures as image attachments. Keep
    # subtitle dependencies, but omit source artwork from the merged artifact.
    kept_attachments = [
        [
            attachment for attachment in info.get("attachments") or []
            if int(attachment.get("size") or 0) <= 64 * 1024 * 1024
            and not str(attachment.get("content_type") or "").casefold().startswith("image/")
            and not str(attachment.get("file_name") or "").casefold().endswith(
                (".jpg", ".jpeg", ".png", ".webp", ".avif", ".gif", ".bmp")
            )
        ]
        for info in identities
    ]
    if any(int(attachment.get("size") or 0) > 64 * 1024 * 1024
           for info in identities for attachment in info.get("attachments") or []):
        _note(listener, "An attachment larger than 64 MB was left out.")
    if not any(kept_attachments):
        return [[] for _ in files], [], [], {}
    extractor = _mkvextract_binary(executable)
    if not extractor:
        raise ValueError("MKVToolNix (mkvextract) is required to verify subtitle font attachments.")
    selected = []
    expected = []
    seen_hashes = set()
    names = {}
    font_names = {}
    records_by_file = []
    for file_, attachments in zip(files, kept_attachments, strict=True):
        records_by_file.append(await _attachment_records(
            extractor, file_, attachments, working, listener, retain=True,
        ))
    conflicts = False
    for records in records_by_file:
        for record in records:
            for font_name in record["font_names"]:
                if font_name in font_names and font_names[font_name] != record["hash"]:
                    conflicts = True
                font_names[font_name] = record["hash"]
            folded_name = record["name"].casefold()
            if record["font_names"] and folded_name in names and names[folded_name] != record["hash"]:
                conflicts = True
            names[folded_name] = record["hash"]
    names = {}
    extra = []
    font_maps = {}
    for index, records in enumerate(records_by_file, 1):
        prefix = f"Merge{index}_{token_hex(4)}_"
        ids = []
        for record in records:
            renamed = conflicts and bool(record["font_names"])
            if renamed:
                try:
                    data, aliases = namespace_font(Path(record["path"]).read_bytes(), prefix)
                except ValueError:
                    renamed = False
                    _note(listener, f"The font {record['name']} in item {index} could not be renamed, "
                                    "so some subtitles may use another item's version of it.")
            if renamed:
                Path(record["path"]).write_bytes(data)
                font_maps.setdefault(index, {}).update(aliases)
                record = dict(record, name=f"{prefix}{record['hash'][:8]}-{record['name']}",
                              hash=hashlib.sha256(data).hexdigest(), font_names=_font_names(data),
                              mime="font/otf" if data[:4] == b"OTTO" else "font/ttf")
            if record["hash"] in seen_hashes:
                continue
            folded_name = record["name"].casefold()
            if folded_name in names and names[folded_name] != record["hash"]:
                renamed = True
                record = dict(record, name=f"{prefix}{record['name']}")
                folded_name = record["name"].casefold()
            names[folded_name] = record["hash"]
            seen_hashes.add(record["hash"])
            expected.append(record)
            if renamed:
                extra.append(record)
            else:
                ids.append(record["id"])
        selected.append(ids)
    return selected, expected, extra, font_maps


async def _validate_attachments(executable, candidate, expected, working, listener):
    identity = await _json_command([executable, "-J", candidate], listener)
    actual = identity.get("attachments") or []
    if len(actual) != len(expected):
        raise ValueError(f"Merged output has {len(actual)} attachments; expected {len(expected)}.")
    if not expected:
        return
    extractor = _mkvextract_binary(executable)
    records = await _attachment_records(extractor, candidate, actual, working, listener)
    def signature(record):
        return record["name"], record["mime"], record["hash"]
    if Counter(map(signature, records)) != Counter(map(signature, expected)):
        raise ValueError("Merged output changed an attachment or font dependency.")


async def _subtitle_evidence(path, listener):
    return await _json_command(
        [
            "ffprobe", "-v", "error", "-select_streams", "s",
            "-show_streams", "-show_packets", "-show_data_hash", "sha256",
            "-show_entries", "stream=index,codec_name,extradata_hash:packet=stream_index,pts_time,duration_time,data_hash",
            "-of", "json", path,
        ],
        listener,
    )


def _decode_text(data):
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", errors="replace")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        from charset_normalizer import from_bytes

        # Timing lines are plain ASCII and only blur the guess.
        lines = b"\n".join(line for line in data.splitlines() if not line.isascii())
        # The Latin code pages share most bytes, so tell them apart by the letters they give.
        for encoding, letters in (
            ("cp1252", "àáâãäåæçèéêëìíîïñòóôõöøùúûüýÿœß"),
            ("cp1254", "çğıi̇öşüâîû"),
            ("cp1250", "ąćęłńóśźżáčďéěíňřšťúůýžäöüőűôĺľŕăâîşţđß"),
        ):
            accented = [char for char in lines.decode(encoding, errors="replace").casefold() if not char.isascii()]
            if set(accented) <= set(letters + "¿¡«»°ªº‘’“”„…–—·\xa0") and len(accented) < sum(map(bytes.isalpha, (lines[i:i + 1] for i in range(len(lines))))):
                return data.decode(encoding, errors="replace")
        guess = from_bytes(lines, cp_isolation=[
            "cp1251", "cp1253", "cp1255", "cp1256", "cp1258", "gb18030", "big5", "cp932", "cp949", "cp874"]).best()
        guess = guess and data.decode(guess.encoding, errors="replace")
        return guess or data.decode("cp1252", errors="replace")


async def _prepare_sidecar(sidecar, working, listener, frame_rate=None):
    target = os.path.join(working, f"sidecar-{token_hex(8)}.mkv")
    suffix = Path(sidecar).suffix.casefold()
    with open(sidecar, "rb") as file_:
        binary_sub = suffix == ".sub" and b"\0" in file_.read(4096)
    if suffix in {".srt", ".ass", ".ssa", ".vtt", ".smi"} or suffix == ".sub" and not binary_sub:
        if os.path.getsize(sidecar) > 64 * 1024 * 1024:
            raise ValueError("it is too large for a text subtitle")
        text = _decode_text(Path(sidecar).read_bytes()).replace("\r\n", "\n").replace("\r", "\n")
        if suffix == ".srt":
            text = repair_srt(text)
        sidecar = os.path.join(working, f"text-{token_hex(8)}{suffix}")
        Path(sidecar).write_text(text, encoding="utf-8", newline="\n")
    # SAMI and frame-based .sub have no Matroska form, so only those become SRT.
    convert = suffix == ".smi" or suffix == ".sub"
    rate = []
    if convert and not binary_sub and text.lstrip().startswith("{"):
        rate = ["-f", "microdvd", *(["-subfps", frame_rate] if frame_rate else [])]
    code, diagnostic = await _run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", *rate,
         "-i", sidecar, "-map", "0:s", "-c:s", "srt" if convert else "copy", target],
        listener,
        timeout=120,
    )
    if code:
        raise ValueError("FFmpeg could not read it")
    # Matroska stores a .sup picture as one packet instead of several, so packets cannot be compared.
    if convert or suffix == ".sup":
        return target
    before = await _subtitle_evidence(sidecar, listener)
    after = await _subtitle_evidence(target, listener)
    if len(before.get("streams") or []) != len(after.get("streams") or []):
        raise ValueError(f"External subtitle track count changed: {Path(sidecar).name}")
    for original, remuxed in zip(before.get("streams") or [], after.get("streams") or [], strict=True):
        if (original.get("codec_name"), original.get("extradata_hash")) != (
            remuxed.get("codec_name"), remuxed.get("extradata_hash")
        ):
            raise ValueError(f"External subtitle header changed: {Path(sidecar).name}")
    if [
        (packet.get("data_hash"), packet.get("pts_time"))
        for packet in before.get("packets") or []
    ] != [
        (packet.get("data_hash"), packet.get("pts_time"))
        for packet in after.get("packets") or []
    ]:
        raise ValueError(f"External subtitle events changed: {Path(sidecar).name}")
    return target


async def _portable_subtitles(file_, probe, working, listener):
    """Rewrite embedded subtitles mkvmerge cannot copy with their source timing."""
    streams = [stream for stream in probe.get("streams") or [] if stream.get("codec_type") == "subtitle"]
    # mkvmerge restarts MPEG timestamps at zero, unlike FFmpeg.
    if not streams or ("mpeg" not in str((probe.get("format") or {}).get("format_name") or "")
                       and all(stream.get("codec_name") in _MATROSKA_SUBTITLES for stream in streams)):
        return None
    target = os.path.join(working, f"subtitles-{token_hex(8)}.mkv")
    command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-copyts", "-i", file_]
    kept = 0
    for stream in streams:
        codec = stream.get("codec_name")
        if codec in _MATROSKA_SUBTITLES or codec in {"mov_text", "text"}:
            command += ["-map", f"0:{stream['index']}", f"-c:s:{kept}", "copy" if codec in _MATROSKA_SUBTITLES else "srt"]
            kept += 1
        else:
            _note(listener, f"The {codec or 'unknown'} subtitles in {Path(file_).name} cannot be stored in MKV and were left out.")
    if kept:
        code, diagnostic = await _run([*command, "-map_chapters", "-1", "-avoid_negative_ts", "disabled", target], listener)
        if not code:
            return target
        if listener.is_cancelled:
            raise ValueError(diagnostic)
        _note(listener, f"The subtitles in {Path(file_).name} could not be read and were left out.")
    return ""


def _packets_by_stream(evidence):
    packets = {}
    for packet in evidence.get("packets") or []:
        packets.setdefault(packet.get("stream_index"), []).append(packet)
    return packets


async def _text_packet_hashes(path, index, listener):
    evidence = await _json_command(
        ["ffprobe", "-v", "error", "-select_streams", str(index), "-show_packets", "-show_data",
         "-show_entries", "packet=data", "-of", "json", path], listener,
    )
    hashes = []
    for packet in evidence.get("packets") or []:
        if "data" not in packet:
            raise ValueError("Subtitle text packet data is unavailable for validation.")
        rows = [row for row in packet["data"].splitlines() if row]
        if any(not re.match(r"^[0-9a-fA-F]{8}: ", row) for row in rows):
            raise ValueError("Subtitle text packet data is unreadable.")
        data = bytes.fromhex("".join(row.split(": ", 1)[1].split("  ", 1)[0] for row in rows))
        # Text muxers use platform line endings; retain every other byte.
        hashes.append(hashlib.sha256(data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")).digest())
    return hashes


async def _validate_subtitles(inputs, candidate, listener):
    # inputs are (subtitle-bearing path, timeline offset, original item number)
    sources = [await _subtitle_evidence(path, listener) for path, _, _ in inputs]
    result = await _subtitle_evidence(candidate, listener)
    expected = [
        (item_number, stream, offset, source_index)
        for source_index, (source, (_, offset, item_number)) in enumerate(zip(sources, inputs, strict=True))
        for stream in source.get("streams") or []
    ]
    actual = result.get("streams") or []
    if len(actual) != len(expected):
        raise ValueError(f"Merged output has {len(actual)} subtitle tracks; expected {len(expected)}.")
    source_packets = [_packets_by_stream(source) for source in sources]
    output_packets = _packets_by_stream(result)
    for (item_number, original, offset, source_index), merged in zip(expected, actual, strict=True):
        if (original.get("codec_name"), original.get("extradata_hash")) != (
            merged.get("codec_name"), merged.get("extradata_hash")
        ):
            raise ValueError(f"Subtitle format or rendering header changed for item {item_number}.")
        before = source_packets[source_index].get(original.get("index"), [])
        after = output_packets.get(merged.get("index"), [])
        if len(before) != len(after):
            raise ValueError(f"Subtitle event count changed for item {item_number}.")
        if [packet.get("data_hash") for packet in before] != [packet.get("data_hash") for packet in after]:
            if original.get("codec_name") not in {"subrip", "webvtt", "text"}:
                raise ValueError(f"Subtitle event content changed for item {item_number}.")
            before_text = await _text_packet_hashes(inputs[source_index][0], original["index"], listener)
            after_text = await _text_packet_hashes(candidate, merged["index"], listener)
            if len(before_text) != len(before) or before_text != after_text:
                raise ValueError(f"Subtitle event content changed for item {item_number}.")
        for source_packet, result_packet in zip(before, after, strict=True):
            source_pts = _chapter_timestamp(source_packet.get("pts_time"))
            result_pts = _chapter_timestamp(result_packet.get("pts_time"))
            if abs(result_pts - source_pts - offset) > Decimal("0.003"):
                raise ValueError(f"Subtitle event timing changed for item {item_number}.")
            if source_packet.get("duration_time") is not None:
                before_duration = _chapter_timestamp(source_packet["duration_time"])
                after_duration = _chapter_timestamp(result_packet.get("duration_time"))
                if abs(before_duration - after_duration) > Decimal("0.003"):
                    raise ValueError(f"Subtitle event duration changed for item {item_number}.")


async def _validate_playback(candidate, probe, listener):
    """Decode bounded samples within each A/V track's own playable timeline."""
    fallback_end = _chapter_timestamp((probe.get("format") or {}).get("duration")) + max(Decimal(0), _origin(probe))
    for stream in probe.get("streams") or []:
        kind = stream.get("codec_type")
        if kind not in {"video", "audio"} or (stream.get("disposition") or {}).get("attached_pic"):
            continue
        origin = _chapter_timestamp(stream.get("start_time") or 0)
        start, end = max(Decimal(0), origin), fallback_end
        tags = stream.get("tags") or {}
        if stream.get("duration") is not None:
            end = origin + _chapter_timestamp(stream["duration"])
        elif tags.get("_STATISTICS_WRITING_APP") and tags.get("DURATION"):
            # MKVToolNix statistics give a span, not an absolute end timestamp.
            end = origin + sum(_chapter_timestamp(part) * scale for part, scale in zip(
                tags["DURATION"].split(":"), (3600, 60, 1), strict=True))
        if end <= start:
            raise ValueError(f"The merged {kind} track {stream['index'] + 1} has no playable duration.")
        points = {start, (start + end) / 2, max(start, end - Decimal("0.6"))}
        for point in sorted(points):
            command = [
                # A damaged spot in a source must not reject the merge; no frames at all does.
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
                "-seek_timestamp", "1", "-ss", format(point, "f"), "-i", candidate,
                "-map", f"0:{stream['index']}",
                "-vf" if kind == "video" else "-af", "setpts=PTS-STARTPTS" if kind == "video" else "asetpts=PTS-STARTPTS",
                "-t", "0.4", "-f", "framemd5", "pipe:1",
            ]
            # Start the sample at the next actual frame when a track has a gap.
            code, output = await _run(command, listener, timeout=90)
            frames = [line.split(",", 1)[0].strip() for line in output.splitlines()
                      if line and not line.startswith("#") and "," in line]
            if code or "0" not in frames:
                detail = output[-1200:] if code else "No frames were decoded."
                raise ValueError(
                    f"The merged output could not decode {kind} track {stream['index'] + 1} near {point:.2f}s. {detail}"
                )


async def _video_frames(path, indexes, listener):
    command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-i", path]
    for index in indexes:
        command += ["-map", f"0:{index}"]
    command += ["-an", "-c:v", "rawvideo", "-fps_mode", "passthrough", "-f", "framemd5", "pipe:1"]
    code, diagnostic = await _run(command, listener, timeout=float("inf"))
    if code:
        raise ValueError(f"Video header compatibility verification failed: {diagnostic or code}")
    frames = {}
    for line in diagnostic.splitlines():
        fields = [value.strip() for value in line.split(",")]
        if len(fields) == 6 and fields[0].isdigit():
            frames.setdefault(int(fields[0]), []).append((fields[-2], fields[-1]))
    if not frames:
        raise ValueError("Video header compatibility verification decoded no frames.")
    return frames


async def _join_subtitle_tracks(executable, candidate, working, listener, font_maps=None, ends=()):
    """Combine text lanes; tracks that would look different when joined stay separate."""
    identity = await _json_command([executable, "-J", candidate], listener)
    evidence = await _subtitle_evidence(candidate, listener)
    tracks = _tracks(identity, "subtitles")
    groups = []
    font_maps = font_maps or {}
    lane_positions = Counter()
    packets = _packets_by_stream(evidence)
    extraction = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-copyts", "-i", candidate]
    text_paths = {}
    for index, stream in enumerate(evidence.get("streams") or []):
        codec = stream.get("codec_name")
        if codec in {"ass", "subrip", "webvtt"}:
            text_paths[index] = os.path.join(working, f"text-{index}.{'ass' if codec == 'ass' else 'srt'}")
            extraction += ["-map", f"0:{stream['index']}", "-c:s", "srt" if codec == "webvtt" else "copy", text_paths[index]]
    if text_paths:
        code, diagnostic = await _run(extraction, listener)
        if code:
            raise ValueError(f"Subtitle extraction failed: {diagnostic or code}")
    indexed_tracks = list(enumerate(zip(tracks, evidence.get("streams") or [], strict=True)))
    # Match each episode's default dialogue before alternate same-language tracks.
    indexed_tracks.sort(key=lambda item: not (item[1][0].get("properties") or {}).get("default_track"))
    for index, (track, stream) in indexed_tracks:
        properties = track.get("properties") or {}
        title = re.sub(r"^Episode \d+ - ", "", properties.get("track_name") or "")
        item_number = re.match(r"Episode (\d+)", properties.get("track_name") or "")
        item_number = int(item_number[1]) if item_number else index
        codec = stream.get("codec_name")
        # WebVTT cannot be joined as it is, so a track spanning several videos becomes SRT.
        codec = "subrip" if codec == "webvtt" else codec
        document = None
        changed = False
        if index in text_paths:
            try:
                document = read_document(Path(text_paths[index]).read_text(encoding="utf-8-sig"), codec)
                if codec == "ass":
                    join_documents([document])
            except ValueError:
                # Preserve unusual ASS sections/layouts as their original track.
                document = None
            if document is not None and len(document["events"]) != len(packets.get(stream["index"], [])):
                document = None
            if document is None and font_maps.get(item_number) and codec == "ass":
                _note(listener, f"Subtitles in item {item_number} could not be updated to their own fonts and may look different.")
            if document is not None:
                changed = codec == "ass" and bool(font_maps.get(item_number)) and rename_fonts(document, font_maps[item_number])
                if 0 < item_number <= len(ends):
                    clipped = clip_document(document, ends[item_number - 1])
                    changed |= clipped and stream.get("codec_name") != "webvtt"
        role = (properties.get("language") or "und",) + tuple(bool(properties.get(key)) for key in (
            "forced_track", "hearing_impaired", "visual_impaired", "text_descriptions", "commentary",
        ))
        position_key = (item_number, codec, role)
        lane = (codec, role, lane_positions[position_key])
        lane_positions[position_key] += 1
        matches = []
        for group in groups:
            if document and group["documents"] and group["lane"] == lane and item_number not in group["items"]:
                conformed = conform_document(document, group["documents"][0])
                if conformed:
                    matches.append((group, conformed))
        match = next((item for item in matches if item[0]["title"] == title), None) or next(iter(matches), None)
        if match:
            group, document = match
        else:
            group = {"lane": lane, "tracks": [], "documents": [], "items": set(),
                     "properties": properties, "title": title, "codec": codec, "changed": False}
            groups.append(group)
        group["tracks"].append((track, stream))
        group["items"].add(item_number)
        group["changed"] |= changed
        if document:
            group["documents"].append(document)
    lanes = Counter(group["lane"] for group in groups if group["codec"] in {"ass", "subrip"})
    for lane, count in lanes.items():
        if count > 1:
            _note(listener, f"The {lane[1][0]} subtitles use different styling rules between videos, "
                            f"so they are {count} separate tracks instead of one.")
    if not any(len(group["tracks"]) > 1 or group["changed"] for group in groups):
        return candidate, len(tracks), len(tracks)

    if shutil.disk_usage(working).free < os.path.getsize(candidate) + 64 * 1024**2:
        raise ValueError("Not enough free disk space to assemble continuous subtitle tracks.")

    result = os.path.join(working, "continuous-subtitles.mkv")
    command = [executable, "--quiet", "--engage", "keep_whitespaces_in_text_subtitles",
               "-o", result, "--no-subtitles", candidate]
    validation_inputs = []
    independent = 0
    default_index = next((i for i, group in enumerate(groups)
                          if group["properties"].get("default_track") and not group["properties"].get("forced_track")),
                         next((i for i, group in enumerate(groups) if not group["properties"].get("forced_track")), 0))
    for index, group in enumerate(groups):
        target = os.path.join(working, f"lane-{index}.mkv")
        if len(group["tracks"]) > 1 or group["changed"]:
            text = join_documents(group["documents"])
            text_path = os.path.join(working, f"lane-{index}.{'ass' if group['codec'] == 'ass' else 'srt'}")
            Path(text_path).write_text(text, encoding="utf-8")
            code, diagnostic = await _run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                 "-i", text_path, "-map", "0:s", "-c:s", "copy", target], listener,
            )
            if code:
                raise ValueError(f"Continuous subtitle mux failed: {diagnostic or code}")
            checked = os.path.join(working, f"checked-{index}.{Path(text_path).suffix.lstrip('.')}")
            code, diagnostic = await _run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-copyts",
                 "-i", target, "-map", "0:s", "-c:s", "copy", checked], listener,
            )
            if code or read_document(Path(checked).read_text(encoding="utf-8-sig"), group["codec"]) != read_document(text, group["codec"]):
                raise ValueError("Continuous subtitle mux changed events, timing or ASS styles.")
        else:
            independent += 1
            track, stream = group["tracks"][0]
            code, diagnostic = await _run(
                [executable, "--quiet", "--engage", "keep_whitespaces_in_text_subtitles",
                 "-o", target, "--no-video", "--no-audio",
                 "--no-attachments", "--no-chapters", "--no-global-tags",
                 "--subtitle-tracks", str(track["id"]), candidate], listener,
            )
            if code:
                raise ValueError(f"Independent subtitle mux failed: {diagnostic or code}")
            before = dict(evidence, streams=[stream], packets=packets.get(stream["index"], []))
            after = await _subtitle_evidence(target, listener)
            original = before["packets"]
            remuxed = after.get("packets") or []
            if [(p.get("data_hash"), p.get("pts_time"), p.get("duration_time")) for p in original] != [
                (p.get("data_hash"), p.get("pts_time"), p.get("duration_time")) for p in remuxed
            ] or stream.get("extradata_hash") != after["streams"][0].get("extradata_hash"):
                raise ValueError("An independent subtitle track changed during muxing.")
        prepared = await _json_command([executable, "-J", target], listener)
        track_id = _tracks(prepared, "subtitles")[0]["id"]
        command += ["--no-video", "--no-audio", "--no-attachments", "--no-chapters", "--no-global-tags"]
        properties = group["properties"]
        command += ["--language", f"{track_id}:{properties.get('language_ietf') or properties.get('language') or 'und'}",
                    "--track-name", f"{track_id}:{group['title']}" if len(group["tracks"]) > 1 else f"{track_id}:{properties.get('track_name') or group['title']}",
                    "--default-track-flag", f"{track_id}:{'yes' if index == default_index else 'no'}"]
        for property_, option in (("forced_track", "--forced-display-flag"),
                                  ("hearing_impaired", "--hearing-impaired-flag"),
                                  ("visual_impaired", "--visual-impaired-flag"),
                                  ("text_descriptions", "--text-descriptions-flag"),
                                  ("original", "--original-flag"), ("commentary", "--commentary-flag")):
            if properties.get(property_) is not None:
                command += [option, f"{track_id}:{'yes' if properties[property_] else 'no'}"]
        command.append(target)
        validation_inputs.append((target, Decimal(0), index + 1))
    code, diagnostic = await _run(command, listener)
    if code:
        raise ValueError(f"Continuous subtitle assembly failed: {diagnostic or code}")
    await _validate_subtitles(validation_inputs, result, listener)
    return result, len(groups), independent


async def merge_copy(
    listener, files, output_file, probes, *, sidecars=None,
    av_override=None, starts_override=None,
):
    """Return (published artifact, error) after copy, independent subtitle mux and validation."""
    executable = _mkvmerge_binary()
    if not executable:
        return False, "MKVToolNix (mkvmerge) is required for preservation-safe merge."
    if os.path.exists(output_file):
        return False, "The requested merge output already exists; choose another name."
    if len(files) < 2 or len(probes) != len(files):
        return False, "Merge requires at least two inputs with one probe per input."
    sidecars = sidecars or {}
    try:
        if any(stream.get("codec_type") == "data" and stream.get("codec_tag_string") not in {"tmcd", "text"}
               for probe in probes for stream in probe.get("streams") or []):
            _note(listener, "Data streams such as camera or GPS data were left out.")
        identities = [
            await _json_command([executable, "-J", file_], listener)
            for file_ in files
        ]
        av_layout = [
            [track for track in info.get("tracks", [])
             if track.get("type") in {"video", "audio"}]
            for info in identities
        ]
        if not av_layout or not av_layout[0]:
            raise ValueError("The selected inputs have no playable A/V tracks.")
        av_streams = [aligned_streams(probes[0], probe) for probe in probes]
        if not av_override:
            for index, (layout, streams, probe) in enumerate(zip(av_layout, av_streams, probes, strict=True)):
                if len(layout) != len(streams):
                    raise ValueError(f"Item {index + 1} has a video or audio format that cannot be stored in MKV without encoding.")
                order = [stream["index"] for stream in _av_streams(probe)]
                av_layout[index] = [layout[order.index(stream["index"])] for stream in streams]
            _note_languages(listener, [tracks for tracks in zip(*av_streams, strict=False)
                                       if tracks[0]["codec_type"] == "audio"])
        source_size = sum(os.path.getsize(file_) for file_ in files)
        first = 90 if av_override else 0
        step = (100 - first) / 100
        kinds = [track["type"] for track in av_layout[0]]
        if not av_override and ("video" not in kinds or any(
            [track["type"] for track in layout] != kinds
            or not _same_format(av_layout[0], layout)
            for layout in av_layout[1:]
        )):
            raise ValueError("The selected A/V track layouts cannot be appended without loss. "
                             "Use --merge -en to convert the videos to one format.")
        with tempfile.TemporaryDirectory(prefix="merge-", dir=os.path.dirname(output_file)) as working:
            av_file = av_override or os.path.join(working, "timeline.mkv")
            chapters_file = os.path.join(working, "chapters.txt")
            candidate = os.path.join(working, f"candidate-{token_hex(6)}.mkv")
            attachment_ids, expected_attachments, extra_attachments, font_maps = await _select_attachments(
                executable, files, identities, working, listener
            )
            if not av_override:
                append_files = files
                append_layouts = av_layout
                probe_headers = [tuple(stream.get("extradata_hash") for stream in streams if stream["codec_type"] == "video")
                                 for streams in av_streams]
                changed_headers = (any(_av_identity(layout) != _av_identity(av_layout[0]) for layout in av_layout[1:])
                                   or any(headers != probe_headers[0] for headers in probe_headers[1:]))
                if changed_headers:
                    append_files = []
                    append_layouts = []
                    for index, (file_, streams) in enumerate(zip(files, av_streams, strict=True)):
                        prepared = os.path.join(working, f"headers-{index}.mkv")
                        command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-copyts", "-i", file_]
                        for stream in streams:
                            command += ["-map", f"0:{stream['index']}"]
                        command += ["-c", "copy", "-map_chapters", "-1", "-avoid_negative_ts", "disabled"]
                        for position, stream in enumerate(streams):
                            flags = "+".join(key for key, value in (stream.get("disposition") or {}).items() if value)
                            command += [f"-disposition:{position}", flags or "0"]
                        for position, stream in enumerate(stream for stream in streams if stream["codec_type"] == "video"):
                            filter_ = {"h264": "h264_mp4toannexb", "hevc": "hevc_mp4toannexb"}.get(stream.get("codec_name"))
                            if filter_:
                                command += [f"-bsf:v:{position}", filter_]
                        command.append(prepared)
                        code, diagnostic = await _run(command, listener)
                        if code:
                            raise ValueError(f"Could not preserve item {index + 1} video headers: {diagnostic or code}")
                        prepared_info = await _json_command([executable, "-J", prepared], listener)
                        append_files.append(prepared)
                        append_layouts.append([track for track in prepared_info["tracks"] if track["type"] in {"video", "audio"}])
                mapping = [
                    f"{index}:{track['id']}:{index - 1}:{append_layouts[index - 1][track_position]['id']}"
                    for index, layout in enumerate(append_layouts) if index
                    for track_position, track in enumerate(layout)
                ]
                command = [executable, "--quiet", "--generate-chapters", "when-appending"]
                if mapping:
                    command += ["--append-to", ",".join(mapping)]
                command += ["-o", av_file]
                for index, file_ in enumerate(append_files):
                    if index:
                        command.append("+")
                    command += ["--no-subtitles", "--no-attachments", "--no-chapters", "--no-global-tags"]
                    for track, stream in zip(append_layouts[index], av_streams[index], strict=True):
                        if "default" in (stream.get("disposition") or {}):
                            command += ["--default-track-flag", f"{track['id']}:{'yes' if stream['disposition']['default'] else 'no'}"]
                    command.append(file_)
                concatenated = not changed_headers and await _concat_av(files, probes, av_file, working, listener)
                if not concatenated:
                    code, diagnostic = await _run(
                        command, listener, progress=_progress(listener, 0, 45, path=av_file, total=source_size))
                    if "Appending tracks of this type" in diagnostic:
                        raise ValueError("These videos have an audio or video format, such as FLAC, that can only be joined "
                                         "when the files match exactly. Use --merge -en to convert the videos to one format.")
                    if code:
                        raise ValueError(f"A/V append failed: {diagnostic or f'exit {code}'}")
                if changed_headers:
                    for prepared in append_files:
                        os.remove(prepared)
            av_probe = await _json_command(
                ["ffprobe", "-v", "error", "-show_streams", "-show_chapters", "-show_format", "-show_data_hash", "sha256", "-of", "json", av_file],
                listener,
            )
            if av_override:
                if starts_override is None or len(starts_override) != len(files):
                    raise ValueError("The encoded timeline has no complete source boundaries.")
                starts = [_chapter_timestamp(value) for value in starts_override]
            else:
                chapters = av_probe.get("chapters") or []
                if len(chapters) != len(files):
                    raise ValueError("The A/V intermediate did not retain one boundary per selected video.")
                starts = [_chapter_timestamp(chapter["start_time"]) for chapter in chapters]
            expected_duration = _chapter_timestamp((av_probe.get("format") or {}).get("duration"))
            timeline_end = expected_duration + max(Decimal(0), _origin(av_probe))
            # A valid source can begin after zero; only invalid order/bounds fail.
            if starts[0] < 0:
                raise ValueError(f"The first episode boundary is negative ({starts[0]:.3f}s).")
            for number, (left, right) in enumerate(zip(starts, starts[1:], strict=False), 2):
                if right <= left:
                    raise ValueError(
                        f"Episode {number} boundary ({right:.3f}s) must follow the previous boundary ({left:.3f}s)."
                    )
            if starts[-1] >= timeline_end:
                raise ValueError(
                    f"Episode {len(starts)} boundary ({starts[-1]:.3f}s) is outside the A/V timeline ending at {timeline_end:.3f}s."
                )
            kinds = [stream["codec_type"] for stream in av_probe.get("streams") or []
                     if stream.get("codec_type") in {"video", "audio"}]
            _write_chapters(chapters_file, starts, files)

            # Preserve text whitespace without bypassing audio/video packetizers.
            command = [executable, "--quiet", "--engage", "keep_whitespaces_in_text_subtitles",
                       "-o", candidate, "--chapters", chapters_file,
                       "--no-subtitles", "--no-attachments", "--no-chapters", "--no-global-tags", av_file]
            subtitle_count = 0
            subtitle_inputs = []
            for index, (file_, info, probe) in enumerate(zip(files, identities, probes, strict=True)):
                subtitles = _tracks(info, "subtitles")
                subtitle_file = file_
                portable = await _portable_subtitles(file_, probe, working, listener)
                if portable is not None:
                    if attachment_ids[index]:
                        command += ["--no-video", "--no-audio", "--no-subtitles", "--no-chapters", "--no-global-tags",
                                    "--attachments", ",".join(map(str, attachment_ids[index])), file_]
                        attachment_ids[index] = []
                    subtitle_file = portable
                    subtitles = _tracks(await _json_command([executable, "-J", portable], listener), "subtitles") if portable else []
                if subtitles or attachment_ids[index]:
                    command += ["--no-video", "--no-audio", "--no-chapters", "--no-global-tags"]
                    if attachment_ids[index]:
                        command += ["--attachments", ",".join(map(str, attachment_ids[index]))]
                    else:
                        command.append("--no-attachments")
                    if subtitles:
                        command += ["--subtitle-tracks", ",".join(str(track["id"]) for track in subtitles)]
                        origin = _video_origin(probe) if av_override else _origin(probe)
                        subtitle_inputs.append((subtitle_file, starts[index] - origin, index + 1))
                    else:
                        command.append("--no-subtitles")
                    for track in subtitles:
                        track_id = track["id"]
                        offset_ms = int(((starts[index] - origin) * 1000).to_integral_value())
                        command += ["--sync", f"{track_id}:{offset_ms}"]
                        original_title = (track.get("properties") or {}).get("track_name")
                        label = f"Episode {index + 1:02d} - {original_title or track.get('codec', 'subtitle')}"
                        command += ["--track-name", f"{track_id}:{label}"]
                        has_default = any((item.get("properties") or {}).get("default_track") for item in subtitles)
                        source_default = (track.get("properties") or {}).get("default_track") or (not has_default and subtitle_count == 0)
                        command += ["--default-track-flag", f"{track_id}:{'yes' if source_default else 'no'}"]
                        subtitle_count += 1
                    command.append(subtitle_file)
                for sidecar in sidecars.get(file_, []):
                    rate = next((stream.get("avg_frame_rate") for stream in av_streams[index]
                                 if stream["codec_type"] == "video"), None)
                    try:
                        prepared = await _prepare_sidecar(sidecar, working, listener, rate)
                        side_info = await _json_command([executable, "-J", prepared], listener)
                        side_tracks = _tracks(side_info, "subtitles")
                        if not side_tracks:
                            raise ValueError("it contains no subtitles")
                    except (OSError, ValueError) as error:
                        if listener.is_cancelled:
                            raise
                        _note(listener, f"Subtitle file {Path(sidecar).name} was left out: {error}.")
                        continue
                    language, forced, hearing_impaired, signs = _sidecar_tags(file_, sidecar)
                    command += ["--no-video", "--no-audio", "--no-attachments", "--no-chapters", "--no-global-tags",
                                 "--subtitle-tracks", ",".join(str(track["id"]) for track in side_tracks)]
                    for track in side_tracks:
                        track_id = track["id"]
                        offset_ms = int((starts[index] * 1000).to_integral_value())
                        command += ["--sync", f"{track_id}:{offset_ms}"]
                        if language:
                            command += ["--language", f"{track_id}:{language}"]
                        if forced:
                            command += ["--forced-display-flag", f"{track_id}:yes"]
                        if hearing_impaired:
                            command += ["--hearing-impaired-flag", f"{track_id}:yes"]
                        label = f"{track.get('codec', 'subtitles')}{' signs' if signs else ''}"
                        command += ["--track-name", f"{track_id}:Episode {index + 1:02d} - {label}"]
                        command += ["--default-track-flag", f"{track_id}:{'yes' if subtitle_count == 0 else 'no'}"]
                        subtitle_count += 1
                    command.append(prepared)
                    subtitle_inputs.append((prepared, starts[index], index + 1))
            for attachment in extra_attachments:
                command += ["--attachment-name", attachment["name"],
                            "--attachment-mime-type", attachment["mime"], "--attach-file", attachment["path"]]
            code, diagnostic = await _run(command, listener, progress=_progress(
                listener, first + 45 * step, first + 85 * step, path=candidate, total=os.path.getsize(av_file)))
            if code:
                raise ValueError(f"Final Matroska assembly failed: {diagnostic or f'exit {code}'}")
            await _validate_subtitles(subtitle_inputs, candidate, listener)
            if not av_override:
                os.remove(av_file)
            candidate, subtitle_count, independent_count = await _join_subtitle_tracks(
                executable, candidate, working, listener, font_maps, [*starts[1:], timeline_end]
            )
            final_probe = await _json_command(
                ["ffprobe", "-v", "error", "-show_streams", "-show_chapters", "-show_format", "-show_data_hash", "sha256", "-of", "json", candidate],
                listener,
            )
            if len(final_probe.get("chapters") or []) != len(files):
                raise ValueError("The merged output did not retain every chapter.")
            if [stream.get("codec_type") for stream in final_probe.get("streams") or [] if stream.get("codec_type") in {"video", "audio"}] != kinds:
                raise ValueError("The merged output changed the selected A/V track layout.")
            actual_duration = _chapter_timestamp((final_probe.get("format") or {}).get("duration"))
            # Image subtitles may stay on screen past the last frame.
            longer = actual_duration - expected_duration
            if longer < Decimal("-0.05") or (longer > Decimal("0.05") and not subtitle_count):
                raise ValueError("Final mux duration differs from the validated A/V timeline.")
            actual_av = [
                stream for stream in final_probe.get("streams") or []
                if stream.get("codec_type") in {"video", "audio"}
            ]
            original_av = [
                stream for stream in av_probe.get("streams") or []
                if stream.get("codec_type") in {"video", "audio"}
            ]
            rewritten_header = False
            for original, merged in zip(original_av, actual_av, strict=True):
                if original["codec_type"] == "video":
                    rewritten_header |= original.get("extradata_hash") != merged.get("extradata_hash")
                for field in ("codec_name", "width", "height", "sample_rate", "channels", "disposition"):
                    if original.get(field) is not None and original.get(field) != merged.get(field):
                        raise ValueError(f"The merged A/V track changed {field}.")
            await _validate_attachments(
                executable, candidate, expected_attachments, working, listener
            )
            await _validate_playback(candidate, final_probe, listener)
            if rewritten_header or (not av_override and changed_headers):
                # Differing codec headers are accepted only with identical decoded pictures.
                expected_frames = {}
                sources = [(av_file, original_av)] if av_override else list(zip(files, av_streams, strict=True))
                for number, (file_, streams) in enumerate(sources, 1):
                    indexes = [stream["index"] for stream in streams if stream["codec_type"] == "video"]
                    for position, frames in (await _video_frames(file_, indexes, listener)).items():
                        expected_frames.setdefault(position, []).extend(frames)
                    if report := _progress(listener, first + 85 * step, first + 92 * step, path=candidate,
                                           total=os.path.getsize(candidate) * len(sources) / number):
                        report()
                indexes = [stream["index"] for stream in actual_av if stream["codec_type"] == "video"]
                if await _video_frames(candidate, indexes, listener) != expected_frames:
                    raise ValueError("The appended video did not preserve every source frame across codec-header changes. Use an explicit merge encode profile.")
            if listener.is_cancelled:
                raise ValueError("Merge was cancelled before publication.")
            # The candidate and published artifact are on one filesystem. A
            # hard link atomically refuses to replace an unrelated output.
            try:
                os.link(candidate, output_file)
            except FileExistsError:
                raise
            except OSError:
                # Some mounted volumes have no hard links.
                if os.path.exists(output_file):
                    raise
                os.rename(candidate, output_file)
            listener.merge_subtitle_count = subtitle_count
            listener.merge_subtitle_summary = (
                f"{subtitle_count} selectable subtitle tracks. Compatible tracks continue across episodes. "
                + (f"{independent_count} tracks cover individual parts or use separate formats/settings."
                   if independent_count else "")
                if subtitle_count else "No subtitle tracks found."
            )
            return output_file, ""
    except asyncio.CancelledError:
        listener.is_cancelled = True
        return False, "Merge was cancelled."
    except (OSError, ValueError, InvalidOperation) as error:
        return False, str(error)


def _display_size(stream):
    """Picture size as shown, after pixel shape and phone rotation."""
    width, height = int(stream.get("width") or 0), int(stream.get("height") or 0)
    with suppress(ValueError, ZeroDivisionError):
        across, down = map(int, str(stream.get("sample_aspect_ratio") or "1:1").split(":"))
        width = round(width * across / down) or width
    rotation = next((item["rotation"] for item in stream.get("side_data_list") or []
                     if item.get("rotation") is not None), 0)
    return (height, width) if round(float(rotation)) % 180 else (width, height)


def _color_filters(tracks):
    """Per-item (before, after) filters that bring SDR sources to one colour description."""
    def explicit(track, field):
        value = track.get(field)
        return None if value in {None, "unknown", "unspecified", "reserved", "gbr"} else value

    transfers = {explicit(track, "color_transfer") for track in tracks}
    if transfers & _HDR_TRANSFERS and len(transfers) > 1:
        raise ValueError("Some videos are HDR and others are not, or they use different HDR types. Merge them separately.")
    names = {"bt709": "bt709", "smpte170m": "smpte170m", "bt470bg": "bt470", "smpte240m": "smpte240m",
             "fcc": "fcc", "bt2020nc": "bt2020", "bt2020c": "bt2020"}
    # FFmpeg defaults YUV to limited range; JPEG YUV and RGB are full.
    ranges = [explicit(track, "color_range") or (
        "pc" if str(track.get("pix_fmt") or "").startswith(("yuvj", "rgb", "bgr", "gbr")) else "tv") for track in tracks]
    spaces = [explicit(track, "color_space") for track in tracks]
    found = list(dict.fromkeys(filter(None, spaces)))
    if any(space not in names for space in found) and len(set(spaces)) > 1:
        raise ValueError("The videos use colour formats that cannot be converted to each other.")
    if len(set(spaces)) == 1 and len(set(ranges)) == 1 and len({explicit(track, "color_primaries") for track in tracks} | {None}) <= 2 \
            and len(transfers) == 1:
        return [("", "")] * len(tracks)
    target = found[0] if found else None
    primaries = next(filter(None, (explicit(track, "color_primaries") for track in tracks)), None)
    transfer = next(filter(None, (explicit(track, "color_transfer") for track in tracks)), None)
    after = "".join(f":{key}={value}" for key, value in (
        ("colorspace", target), ("color_primaries", primaries), ("color_trc", transfer)) if value)
    result = []
    for space, range_ in zip(spaces, ranges, strict=True):
        convert = f":in_range={range_}:out_range=tv"
        if target:
            # An unlabelled video is taken to match the others.
            convert += f":in_color_matrix={names[space or target]}:out_color_matrix={names[target]}"
        result.append((convert, f",setparams=range=tv{after}"))
    return result


async def merge_encode(listener, files, output_file, probes, profile, *, sidecars=None):
    """Decode an ordered A/V timeline once, then mux untouched subtitles."""
    if len(files) < 2 or len(probes) != len(files):
        return False, "Merge requires at least two inputs with one probe per input."
    problem = validate_merge_encode_profile(profile)
    if problem:
        return False, problem
    video_codec = profile.get("video_codec", "libx264")
    audio_codec = profile.get("audio_codec", "aac")
    video_params = profile.get("video_params") or {}
    audio_params = profile.get("audio_params") or {}
    try:
        video_tracks = []
        for number, probe in enumerate(probes, 1):
            videos = [stream for stream in _av_streams(probe) if stream["codec_type"] == "video"]
            if not videos:
                raise ValueError(f"Item {number} has no playable video stream.")
            if len(videos) > 1:
                _note(listener, f"Item {number} has more than one video track; only the first was encoded.")
            video_tracks.append(videos[0])
        item_audio = [[stream for stream in _av_streams(probe) if stream["codec_type"] == "audio"] for probe in probes]
        output_audio = max(item_audio, key=len)
        audio_count = len(output_audio)
        audio_tracks = []
        for number, tracks in enumerate(item_audio, 1):
            pairs, _ = pair_streams(output_audio, tracks)
            missing = [position for position, stream in enumerate(pairs, 1) if stream is None]
            if missing and tracks:
                # Repeating what the video has beats sudden silence in the selected track.
                pairs = [stream or tracks[0] for stream in pairs]
                _note(listener, f"Item {number} has no audio track {', '.join(map(str, missing))}; its first audio track is used there.")
            elif missing:
                _note(listener, f"Item {number} has no audio, so that part is silent.")
            audio_tracks.append(pairs)
        _note_languages(listener, zip(*audio_tracks, strict=True))
        color = _color_filters(video_tracks)
        pixel_format = str(video_params.get("pix_fmt") or "yuv420p")
        if video_tracks[0].get("color_transfer") in _HDR_TRANSFERS and "10" not in pixel_format:
            if video_codec not in {"libx264", "libx265", "libsvtav1"} or video_params.get("profile") not in (None, ""):
                raise ValueError("These videos are HDR, which needs an encode preset with a 10-bit pixel format.")
            pixel_format = "yuv420p10le"
        sizes = [_display_size(track) for track in video_tracks]
        # The largest source sets the frame, so no video loses detail.
        largest = max(sizes, key=lambda size: size[0] * size[1])
        width, height = int(video_params.get("width") or 0), int(video_params.get("height") or 0)
        if not width and not height:
            width, height = largest
        width = width or round(height * largest[0] / largest[1])
        height = height or round(width * largest[1] / largest[0])
        width, height = width - width % 2, height - height % 2
        if not (16 <= width <= 7680 and 16 <= height <= 4320):
            raise ValueError("The merge encode profile has invalid output dimensions.")
        # Channel counts FFmpeg's encoders accept, per output track.
        supported = [count for count in (1, 2, 6, 8)
                     if count <= {"ac3": 6, "eac3": 6, "libmp3lame": 2}.get(audio_codec, 8)]
        layouts = []
        for position in range(audio_count):
            wanted = int(audio_params.get("channels") or 0) or max(
                int((tracks[position] or {}).get("channels") or 0) for tracks in audio_tracks) or 2
            channels = next((count for count in supported if count >= wanted), supported[-1])
            layouts.append((channels, {1: "mono", 2: "stereo", 6: "5.1", 8: "7.1"}[channels]))
        sample_rate = int(audio_params.get("sample_rate") or (output_audio[0].get("sample_rate") if audio_count else 48000) or 0)
        if not 8000 <= sample_rate <= 192000:
            raise ValueError("The selected encoded audio sample rate is invalid.")
        if audio_codec == "libopus" or (sample_rate > 48000 and audio_codec != "flac"):
            sample_rate = 48000
        spans = [_video_span(probe) for probe in probes]
        starts = [Decimal(0)]
        for span in spans[:-1]:
            starts.append(starts[-1] + span)
        with tempfile.TemporaryDirectory(prefix="merge-encode-", dir=os.path.dirname(output_file)) as working:
            av_file = os.path.join(working, "encoded-timeline.mkv")
            progress_file = os.path.join(working, "progress.txt")
            # Every input of one command stays open, at about 65 MB each for 1080p,
            # so a long list is encoded in groups and joined without re-encoding.
            count = -(-len(files) // 6)
            groups = [range(len(files) * n // count, len(files) * (n + 1) // count) for n in range(count)]
            parts = [av_file] if count == 1 else [os.path.join(working, f"part-{n}.mkv") for n in range(count)]
            total = sum(spans)
            done = Decimal(0)
            for group, part in zip(groups, parts, strict=True):
                seconds = sum(spans[index] for index in group)
                filters = []
                joined = []
                for slot, index in enumerate(group):
                    span, tracks = spans[index], audio_tracks[index]
                    duration = format(span, "f")
                    origin = format(_video_origin(probes[index]), "f")
                    shown_width, shown_height = sizes[index]
                    fit = min(width / shown_width, height / shown_height)
                    fitted = [min(limit, max(2, round(size * fit / 2) * 2))
                              for size, limit in ((shown_width, width), (shown_height, height))]
                    convert, tagged = color[index]
                    video_chain = (
                        f"[{slot}:{video_tracks[index]['index']}]trim=duration={duration},setpts=PTS-STARTPTS,"
                        f"scale={fitted[0]}:{fitted[1]}{convert},"
                        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,format={pixel_format}{tagged}[v{index}]"
                    )
                    filters.append(video_chain)
                    joined.append(f"[v{index}]")
                    for audio_index, stream in enumerate(tracks):
                        layout = layouts[audio_index][1]
                        if stream is None:
                            filters.append(f"anullsrc=r={sample_rate}:cl={layout},atrim=duration={duration}[a{index}_{audio_index}]")
                        else:
                            filters.append(
                                f"[{slot}:{stream['index']}]asetpts=PTS-({origin})/TB,"
                                f"aresample={sample_rate}:async=1:first_pts=0,"
                                f"aformat=channel_layouts={layout},apad=pad_dur={duration},"
                                f"atrim=duration={duration}[a{index}_{audio_index}]"
                            )
                        joined.append(f"[a{index}_{audio_index}]")
                outputs = "[v]" + "".join(f"[a{index}]" for index in range(audio_count))
                filters.append("".join(joined) + f"concat=n={len(group)}:v=1:a={audio_count}{outputs}")
                command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-copyts",
                           "-progress", progress_file]
                for index in group:
                    command += [*(["-threads", "2"] if len(group) > 4 else []), "-i", files[index]]
                command += ["-filter_complex", ";".join(filters), "-map", "[v]"]
                for index in range(audio_count):
                    command += ["-map", f"[a{index}]"]
                command += ["-map_metadata", "-1", "-map_chapters", "-1",
                            "-c:v", video_codec, "-pix_fmt", pixel_format,
                            "-c:a", audio_codec]
                for index, stream in enumerate(output_audio):
                    for key in ("language", "title"):
                        value = (stream.get("tags") or {}).get(key)
                        if value:
                            command += [f"-metadata:s:a:{index}", f"{key}={value}"]
                    flags = "+".join(key for key, value in (stream.get("disposition") or {}).items() if value)
                    command += [f"-disposition:a:{index}", flags or "0", f"-ac:a:{index}", str(layouts[index][0])]
                if video_codec == "mpeg4":
                    command += ["-q:v", str(max(1, min(31, round(float(video_params.get("crf", 24)) / 6))))]
                else:
                    command += ["-crf", str(video_params.get("crf", 23))]
                if video_codec in {"libx264", "libx265", "libsvtav1"}:
                    command += ["-preset", str(video_params.get("preset", "medium"))]
                if video_codec in {"libx264", "libx265"}:
                    if video_params.get("profile"):
                        command += ["-profile:v", str(video_params["profile"])]
                    if video_params.get("level"):
                        command += ["-level:v", str(video_params["level"])]
                if video_codec == "libvpx-vp9":
                    command += ["-b:v", "0"]
                if audio_params.get("bitrate"):
                    command += ["-b:a", str(audio_params["bitrate"])]
                if audio_codec == "libopus" and audio_params.get("vbr") is False:
                    command += ["-vbr", "off"]
                command += ["-ar", str(sample_rate), part]
                # A long season on a small server can encode for days; the task can still be cancelled.
                code, diagnostic = await _run(command, listener, timeout=float("inf"), progress=_progress(
                    listener, 90 * done / total, 90 * (done + seconds) / total, log=progress_file, seconds=seconds))
                if code:
                    raise ValueError(f"Continuous merge encoding failed: {diagnostic or code}")
                done += seconds
            if count > 1:
                part_probes = [await _json_command(
                    ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-show_data_hash", "sha256", "-of", "json", part], listener,
                ) for part in parts]
                report, listener.merge_progress = getattr(listener, "merge_progress", None), None
                try:
                    result, error = await merge_copy(listener, parts, av_file, part_probes)
                finally:
                    listener.merge_progress = report
                if not result:
                    raise ValueError(error)
                for part in parts:
                    os.remove(part)
                joined_probe = await _json_command(["ffprobe", "-v", "error", "-show_chapters", "-of", "json", av_file], listener)
                starts = [
                    _chapter_timestamp(chapter["start_time"]) + starts[index] - starts[group[0]]
                    for group, chapter in zip(groups, joined_probe["chapters"], strict=True) for index in group
                ]
            result, error = await merge_copy(
                listener, files, output_file, probes, sidecars=sidecars,
                av_override=av_file, starts_override=starts,
            )
            return result, error
    except asyncio.CancelledError:
        listener.is_cancelled = True
        return False, "Merge was cancelled."
    except (OSError, ValueError, InvalidOperation) as error:
        return False, str(error)
