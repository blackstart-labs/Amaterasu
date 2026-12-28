"""Merges that differ only in harmless ways must work, and anything left out must be reported."""

import asyncio
import json
import re
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from bot.helper.ext_utils.merge_media import (
    _color_filters,
    _decode_text,
    _display_size,
    _mkvmerge_binary,
    _sidecar_tags,
    associate_sidecars,
    comparable_probes,
    merge_copy,
    merge_encode,
)
from bot.helper.ext_utils.merge_order import sample_files
from bot.helper.ext_utils.merge_subtitles import clip_document, conform_document, join_documents, read_document, repair_srt

needs_tools = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe") and _mkvmerge_binary()),
    reason="FFmpeg and MKVToolNix are required",
)
SRT = "1\n00:00:00,300 --> 00:00:00,700\n{}\n"
PROFILE = {"video_codec": "libx264", "audio_codec": "aac", "video_params": {"preset": "ultrafast"}}


def _ffmpeg(*args):
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-y", *map(str, args)], check=True, capture_output=True)


def _probe(path):
    return json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-show_data_hash", "sha256", "-show_streams", "-show_format", "-show_chapters",
        "-of", "json", str(path)]))


def _video(path, *extra, audio=("stereo",), size="160x90", rate=24, subtitle=None):
    command = ["-f", "lavfi", "-i", f"testsrc2=s={size}:r={rate}:d=1"]
    for layout in audio:
        command += ["-f", "lavfi", "-i", f"sine=r=48000:d=1,aformat=channel_layouts={layout}"]
    if subtitle:
        command += ["-i", subtitle]
    for index in range(1 + len(audio) + bool(subtitle)):
        command += ["-map", index]
    _ffmpeg(*command, "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", *extra, path)
    return str(path)


async def _merge(tmp_path, files, sidecars=(), profile=None):
    listener = SimpleNamespace(is_cancelled=False, subproc=None, merge_notes=[], progress=[])
    listener.merge_progress = listener.progress.append
    chosen, _ = associate_sidecars(files, list(map(str, sidecars)))
    output = str(tmp_path / "merged.mkv")
    probes = [_probe(path) for path in files]
    if profile:
        result, error = await merge_encode(listener, files, output, probes, profile, sidecars=chosen)
    else:
        result, error = await merge_copy(listener, files, output, probes, sidecars=chosen)
    assert result, error
    info = _probe(result)
    assert len(info["chapters"]) == len(files)
    return info, listener


def _subtitles(tmp_path):
    return subprocess.check_output(
        ["ffmpeg", "-v", "error", "-copyts", "-i", str(tmp_path / "merged.mkv"), "-map", "0:s:0", "-f", "srt", "-"]).decode()


def _kinds(info, kind):
    return [stream for stream in info["streams"] if stream["codec_type"] == kind]


@needs_tools
@pytest.mark.asyncio
async def test_mp4_and_mkv_with_different_headers_rates_and_track_order_join(tmp_path):
    def tags(first, second):
        return ["-metadata:s:a:0", f"language={first}", "-metadata:s:a:1", f"language={second}"]

    files = [
        _video(tmp_path / "1.mp4", *tags("jpn", "eng"), "-level", "3.0", audio=("mono", "stereo")),
        _video(tmp_path / "2.mkv", *tags("eng", "jpn"), "-level", "4.1", audio=("stereo", "mono"), rate=30),
    ]
    info, _ = await _merge(tmp_path, files)
    assert [(stream["tags"]["language"], stream["channels"]) for stream in _kinds(info, "audio")] == [("jpn", 1), ("eng", 2)]
    frames = subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "v", "-count_packets",
                                      "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", str(tmp_path / "merged.mkv")])
    assert int(frames.split(b",")[0]) == 54


@needs_tools
@pytest.mark.asyncio
async def test_mp4_chapters_timecode_and_subtitles_do_not_stop_a_merge(tmp_path):
    (tmp_path / "chapters.txt").write_text(";FFMETADATA1\n[CHAPTER]\nTIMEBASE=1/1\nSTART=0\nEND=1\ntitle=A\n")
    files = []
    for name in ("one", "two"):
        subtitle = tmp_path / f"{name}.txt.srt"
        subtitle.write_text(SRT.format(name))
        files.append(_video(tmp_path / f"{name}.mp4", "-c:s", "mov_text", "-timecode", "01:00:00:00", subtitle=subtitle))
    chaptered = tmp_path / "three.mp4"
    _ffmpeg("-i", files[0], "-i", tmp_path / "chapters.txt", "-map", "0:v", "-map", "0:a", "-map_metadata", "1", "-c", "copy", chaptered)
    info, listener = await _merge(tmp_path, [*files, str(chaptered)])
    assert [stream["codec_name"] for stream in _kinds(info, "subtitle")] == ["subrip"]
    assert re.findall(r"^(one|two)$", _subtitles(tmp_path), re.M) == ["one", "two"]
    assert not listener.merge_notes


@needs_tools
@pytest.mark.asyncio
async def test_messy_sidecars_are_repaired_clipped_or_reported(tmp_path):
    files = [_video(tmp_path / f"Show.S01E0{number}.mkv") for number in (1, 2, 3)]
    first = tmp_path / "Show.S01E01.English.srt"
    first.write_bytes(
        "1\r\n00:00:00,200 --> 00:00:00,400\r\nà la plage\r\n\r\nsecond line\r\n\r\n2\r\n00:00:00,600 --> 00:00:00,500\r\nbackwards"
        "\r\n\r\n3\r\n00:00:05,000 --> 00:00:09,000\r\ntoo late\r\n".encode("cp1252"))
    second = tmp_path / "Subs" / "Show.S01E02" / "2_English.srt"
    second.parent.mkdir(parents=True)
    second.write_text(SRT.format("next"))
    empty = tmp_path / "Show.S01E03.en.srt"
    empty.write_text("")
    info, listener = await _merge(tmp_path, files, [first, second, empty])
    assert [stream["tags"]["language"] for stream in _kinds(info, "subtitle")] == ["eng"]
    text = _subtitles(tmp_path)
    assert "à la plage\nsecond line" in text and "next" in text
    assert "too late" not in text and "backwards" not in text
    assert listener.merge_notes == ["Subtitle file Show.S01E03.en.srt was left out: it contains no subtitles."]


@needs_tools
@pytest.mark.asyncio
async def test_unreadable_font_and_equal_attachment_names_are_kept(tmp_path):
    files = []
    for number in (1, 2):
        folder = tmp_path / str(number)
        folder.mkdir()
        (folder / "x.ttf").write_bytes(b"not a font" * (20 + number))
        files.append(_video(folder / "video.mkv", "-attach", folder / "x.ttf", "-metadata:s:t:0", "mimetype=font/ttf"))
    info, _ = await _merge(tmp_path, files)
    names = [stream["tags"]["filename"] for stream in _kinds(info, "attachment")]
    assert len(set(names)) == 2 and all(name.endswith("x.ttf") for name in names)


@needs_tools
@pytest.mark.asyncio
async def test_encode_joins_different_audio_shapes_and_rates(tmp_path):
    files = [
        _video(tmp_path / "1.mkv", "-metadata:s:a:0", "language=jpn", audio=("5.1", "stereo"), size="90x160"),
        _video(tmp_path / "2.mkv", audio=(), rate=30, size="320x180"),
        _video(tmp_path / "3.mkv", "-metadata:s:a:0", "language=eng"),
    ]
    info, listener = await _merge(tmp_path, files, profile=PROFILE)
    video = _kinds(info, "video")[0]
    assert (video["width"], video["height"]) == (320, 180)
    assert [stream["channels"] for stream in _kinds(info, "audio")] == [6, 2]
    assert any("Item 2 has no audio" in note for note in listener.merge_notes)
    assert any("Item 3 has no audio track" in note for note in listener.merge_notes)
    assert float(info["format"]["duration"]) == pytest.approx(3, abs=0.15)
    assert listener.progress == sorted(listener.progress)


def test_sidecars_find_their_video_by_name_folder_or_episode():
    videos = ["/d/Show.S01E01.1080p.mkv", "/d/Show.S01E02.1080p.mkv", "/d/Show.S01E02.1080p.Part2.mkv"]
    sidecars = {
        "/d/Show.S01E01.1080p.pt-BR.srt": videos[0],
        "/d/Subs/Show.S01E01.1080p.srt": videos[0],
        "/d/Subs/Show.S01E01.1080p/2_English.srt": videos[0],
        "/d/show.s01e01.web.ass": videos[0],
        "/d/Show.S01E02.1080p.Part2.en.srt": videos[2],
        "/d/Show.S01E02.1080p.Part3.srt": None,
        "/d/extras.srt": None,
        "/d/Show.S01E01.1080p.idx": None,
    }
    selected, unmatched = associate_sidecars(videos, list(sidecars))
    found = {side: video for video, sides in selected.items() for side in sides}
    assert {side: found.get(side) for side in sidecars} == sidecars
    assert unmatched == [side for side, video in sidecars.items() if video is None]


@pytest.mark.parametrize("name,expected", [
    ("V.en.srt", ("en", False, False, False)),
    ("V.English.SDH.srt", ("en", False, True, False)),
    ("V.pt-BR.forced.srt", ("pt-br", True, False, False)),
    ("V.hi.srt", ("hi", False, False, False)),
    ("V.en.hi.srt", ("en", False, True, False)),
    ("V.web.srt", (None, False, False, False)),
    ("V.eng.signs.ass", ("eng", False, False, True)),
    ("V.srt", (None, False, False, False)),
])
def test_sidecar_language_and_role(name, expected):
    assert _sidecar_tags("/d/V.mkv", f"/d/{name}") == expected


@pytest.mark.parametrize("text,encoding", [
    ("Voilà, c'est déjà l'été", "cp1252"), ("Cześć, jak się masz? Łódź", "cp1250"), ("Привет, как дела сегодня", "cp1251"),
    ("Şimdi gidiyoruz, değil mi?", "cp1254"), ("こんにちは、元気ですか", "cp932"), ("Café", "utf-16"), ("Café", "utf-8-sig"),
])
def test_subtitle_text_encodings(text, encoding):
    document = SRT.format(text)
    assert _decode_text(document.encode(encoding)) == document


def test_srt_keeps_numeric_captions_and_drops_unshowable_ones():
    text = repair_srt("1\n00:00:01,000 --> 00:00:02,000\n42\n\n2\n00:00:03,000 --> 00:00:03,000\nnever\n3\n00:00:04.5 --> 00:00:05.5\nlast")
    assert [event[3] for event in read_document(text, "subrip")["events"]] == ["42", "last"]
    with pytest.raises(ValueError, match="no subtitles"):
        repair_srt("")
    document = read_document(text, "subrip")
    assert clip_document(document, 5) and document["events"][-1][1] == 5
    assert not clip_document(document, 0)


def _ass(width, height, scale, text, wrap=0):
    size = f"{20 * scale:g}"
    return read_document(f"""[Script Info]
PlayResX: {width}
PlayResY: {height}
ScaledBorderAndShadow: yes
WrapStyle: {wrap}
[V4+ Styles]
Format: Name, Fontname, Fontsize, Spacing, Outline, Shadow, MarginL, MarginR, MarginV
Style: Default,Arial,{size},0,{2 * scale:g},0,{10 * scale:g},{10 * scale:g},{10 * scale:g}
[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:00.00,0:00:01.00,Default,,0,0,0,,{text}
""", "ass")


def test_ass_scripts_of_another_resolution_are_rescaled_to_join():
    small = _ass(640, 360, 1, r"{\pos(100,50)\fs20\fs+5\fscx90\clip(m 0 0 l 10 20)}Hi{\p1}m 0 0 l 5 5{\p0}", wrap=2)
    base = _ass(1920, 1080, 3, "Base")
    scaled = conform_document(small, base)
    assert scaled["styles"] == base["styles"]
    assert scaled["events"][0]["Text"] == (
        r"{\q2}{\pos(300,150)\fs60\fs+5\fscx90\clip(m 0 0 l 30 60)}Hi{\p1}m 0 0 l 15 15{\p0}")
    assert "PlayResX: 1920" in join_documents([base, scaled])
    reverse = _ass(1920, 1080, 3, "Base")
    reverse["key"] = (tuple((key, "reverse" if key == "collisions" else value) for key, value in reverse["key"][0]), *reverse["key"][1:])
    assert conform_document(reverse, base) is None


def test_ass_unknown_styles_fall_back_like_a_player():
    document = _ass(640, 360, 1, r"{\rGone}Hi")
    document["events"][0]["Style"] = "Missing"
    text = join_documents([document])
    assert ",Part1_Default," in text and r"{\r}Hi" in text


def test_missing_color_labels_match_but_hdr_must_be_labelled():
    def probe(transfer):
        return {"streams": [{"codec_type": "video", "color_transfer": transfer}]}

    def labels(*transfers):
        return [item["streams"][0]["color_transfer"] for item in comparable_probes(list(map(probe, transfers)))]

    assert labels(None, "bt709", "unknown") == ["bt709"] * 3
    assert labels(None, "smpte2084") == [None, "smpte2084"]
    with pytest.raises(ValueError, match="HDR"):
        _color_filters([{"color_transfer": "smpte2084"}, {}])
    assert _color_filters([{"color_space": "bt709"}] * 2) == [("", "")] * 2


def test_display_size_uses_rotation_and_pixel_shape():
    assert _display_size({"width": 1920, "height": 1080, "side_data_list": [{"rotation": -90}]}) == (1080, 1920)
    assert _display_size({"width": 720, "height": 576, "sample_aspect_ratio": "64:45"}) == (1024, 576)


def test_only_release_samples_are_left_out():
    assert sample_files(["Show/E1.mkv", "Show/Sample/e1.mkv", "show-sample.mkv", "sample.mkv", "Free Sample.mkv"]) == {
        "Show/Sample/e1.mkv", "show-sample.mkv", "sample.mkv"}
    assert sample_files(["sample.1.mkv", "sample.2.mkv"]) == set()


@needs_tools
@pytest.mark.asyncio
async def test_long_encode_joins_its_groups_in_sync(tmp_path):
    files = []
    sidecars = []
    for number in range(1, 8):
        # Mixed rates give the groups different video headers.
        files.append(_video(tmp_path / f"{number}.mkv", rate=24 if number < 5 else 30))
        sidecars.append(tmp_path / f"{number}.srt")
        sidecars[-1].write_text(SRT.format(f"line {number}"))
    info, listener = await _merge(tmp_path, files, sidecars, profile=PROFILE)
    starts = [float(chapter["start_time"]) for chapter in info["chapters"]]
    assert starts == pytest.approx([starts[0] + number for number in range(7)], abs=0.06)
    cues = [event[0] for event in read_document(_subtitles(tmp_path), "subrip")["events"]]
    assert list(map(float, cues)) == pytest.approx([start + 0.3 for start in starts], abs=0.002)
    frames = json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-select_streams", "v", "-show_entries", "packet=pts_time", "-of", "json", str(tmp_path / "merged.mkv")]))
    times = [float(packet["pts_time"]) for packet in frames["packets"]]
    assert len(times) == 4 * 24 + 3 * 30
    # Every video still begins on its own chapter mark.
    assert all(min(abs(time - start) for time in times) < 0.003 for start in starts)
    assert listener.progress == sorted(listener.progress)
    assert not list(tmp_path.glob("merge-encode-*"))


@needs_tools
@pytest.mark.asyncio
async def test_bot_merge_step_with_sample_and_separately_sent_subtitle(tmp_path, monkeypatch):
    from bot import task_dict
    from bot.helper.common import TaskConfig
    from bot.helper.ext_utils import bot_utils
    from web import merge_plan_store as plans

    monkeypatch.setattr(bot_utils, "bot_loop", asyncio.get_running_loop())
    monkeypatch.setattr(plans, "_BASE_DIR", str(tmp_path / "plans"))
    root = tmp_path / "Show.S01.1080p"
    for source, name in ((11, "Show.S01E01"), (12, "Show.S01E02")):
        folder = root / f".merge-source-{source}"
        folder.mkdir(parents=True)
        _video(folder / f"{name}.mkv")
    (root / ".merge-source-11" / "Sample").mkdir()
    _video(root / ".merge-source-11" / "Sample" / "show-sample.mkv")
    (root / ".merge-source-13").mkdir()
    (root / ".merge-source-13" / "Show.S01E02.English.srt").write_text(SRT.format("late link"))
    (root / ".merge-source-13" / "other.srt").write_text(SRT.format("unrelated"))
    (tmp_path / "Show.S01.1080p [Merged].mkv").write_bytes(b"existing")

    task = TaskConfig.__new__(TaskConfig)
    errors = []

    async def on_download_error(error, **_):
        errors.append(error)

    task.__dict__.update(
        mid="12", is_file=False, is_ytdlp=False, is_encode=False, merge_plan_id="plan", merge_notes=[], merge_output_name="",
        is_cancelled=False, subproc=None, encode_profile=None, name="x", size=1, on_download_error=on_download_error,
        merge_source_position=1)
    assert plans.create_plan("plan", 1, 1, "t", expected_sources=3)
    for position, source in enumerate(("11", "12", "13"), 1):
        plans.register_source("plan", source, position, f"link {position}")
    await task.set_merge_plan_candidates(["Show.S01E02.mkv", "Sample/show-sample.mkv"])
    assert [item["name"] for item in plans.read_plan("plan")["items"] if not item.get("placeholder")] == ["Show.S01E02.mkv"]
    try:
        result = await task.proceed_merge(str(root), "gid")
    finally:
        task_dict.pop("12", None)
    assert result and not errors, errors
    assert result.endswith("Show.S01.1080p [Merged] (2).mkv")
    info = _probe(result)
    assert len(info["chapters"]) == 2
    assert [stream["tags"]["language"] for stream in _kinds(info, "subtitle")] == ["eng"]
    assert len(task.merge_notes) == 2
    assert "show-sample.mkv" in task.merge_notes[0] and "other.srt" in task.merge_notes[1]
