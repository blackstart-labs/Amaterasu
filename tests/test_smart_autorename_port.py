"""Smart Auto Rename, TMDb thumbnail, binary split and nested extraction ports."""

from os import path as ospath
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.core.config_manager import Config
from bot.helper import common
from bot.helper.ext_utils import smart_autorename as smart
from bot.helper.ext_utils import smart_autorename_providers as providers
from bot.helper.ext_utils import tmdb_utils
from bot.helper.ext_utils.bot_utils import arg_parser
from bot.helper.ext_utils.smart_autorename import (
    SmartFilenameBuilder,
    SmartMediaMetadata,
    SmartMediaType,
    parse_smart_filename,
    smart_caption_context,
    split_media_filename,
)
from bot.helper.ext_utils.split_parts import part_key, part_series, split_trims
from bot.helper.mirror_leech_utils.upload_utils import telegram_uploader as uploader


@pytest.mark.parametrize(
    ("name", "media_type", "title", "season", "start", "end"),
    [
        ("The.Matrix.1999.1080p.BluRay.x264-GRP.mkv", SmartMediaType.MOVIE, "The Matrix", None, None, None),
        ("Breaking.Bad.S01E02.720p.WEB-DL.mkv", SmartMediaType.SINGLE_EPISODE, "Breaking Bad", 1, 2, None),
        ("Show.Name.S02E01-E04.1080p.mkv", SmartMediaType.EPISODE_RANGE, "Show Name", 2, 1, 4),
        ("Show.Name.S03.Complete.1080p.WEB-DL.mkv", SmartMediaType.SEASON_PACK, "Show Name", 3, None, None),
    ],
)
def test_filename_classification(name, media_type, title, season, start, end):
    ctx = parse_smart_filename(name)
    assert ctx.media_type == media_type
    assert ctx.title == title
    assert ctx.season == season
    assert ctx.episode_start == start
    assert ctx.episode_end == end


def test_movie_year_and_renderers():
    name = "The.Matrix.1999.1080p.BluRay.x264-GRP.mkv"
    ctx = parse_smart_filename(name)
    assert ctx.year == "1999"
    builder = SmartFilenameBuilder()
    snapshot = builder.build_snapshot(name, ctx, None, SmartMediaMetadata())
    assert builder.render_v1(snapshot) == "The.Matrix.1999.1080p.BluRay.x264.mkv"
    assert builder.render_v2(snapshot) == "The.Matrix.1999.1080p.BluRay.x264.mkv"
    season = parse_smart_filename("Show.Name.S03.Complete.1080p.WEB-DL.mkv")
    snap = builder.build_snapshot("x.mkv", season, None, SmartMediaMetadata())
    assert builder.render_v2(snap).startswith("Show.Name.S03")


def test_split_media_filename_handles_both_split_styles():
    assert split_media_filename("Movie.2020.mkv.001") == ("Movie.2020", ".mkv", ".001")
    assert split_media_filename("Movie.2020.part002.mkv") == ("Movie.2020", ".mkv", ".part002.mkv")
    assert split_media_filename("Movie.2020.mkv") == ("Movie.2020", ".mkv", "")


def test_caption_context_inherits_parent_metadata_for_binary_parts():
    details = {
        "orig_filenames": {"M (2020).mkv": "Movie.2020.1080p.mkv"},
        "smart_metadata": {"M (2020).mkv": {"smartcaption": "M (2020) 1080p.mkv", "year": "2020"}},
    }
    ctx = smart_caption_context(details, "M (2020).mkv.002")
    assert ctx["display_orig"] == "Movie.2020.1080p.mkv"
    assert ctx["smart_meta"]["year"] == "2020"
    assert ctx["smartcaption"] == "M (2020) 1080p.mkv.002"
    ctx = smart_caption_context(details, "M (2020).part003.mkv")
    assert ctx["display_orig"] == "Movie.2020.1080p.mkv"
    assert ctx["smartcaption"] == "M (2020) 1080p.part003.mkv"


def test_caption_context_without_smart_rename_keeps_file_name():
    # Files the renamer skipped (documents, subtitles) must not get a made-up caption.
    for name in ("notes.txt", "Invoice 2023 final.pdf", "Movie.2020.1080p.en.srt", "a.mkv.001"):
        ctx = smart_caption_context({}, name)
        assert ctx["smartcaption"] == name
        assert ctx["smart_meta"] == {}


def test_part_naming_helpers():
    assert part_key("Movie.part001.mkv") == ("Movie", 1, ".mkv")
    assert part_key("Movie.mkv.001") is None
    names = ["Movie.part001.mkv", "Movie.part002.mkv", "Movie.part004.mkv"]
    assert [k[1] for k in part_series(names)] == [1, 2, 4]
    assert split_trims(names) == [0, 3, 0]
    assert part_series(["Movie.part001.mkv"]) is None
    assert part_series(["A.part001.mkv", "B.part002.mkv"]) is None
    assert part_series(["A.part001.mkv", "A.part001.mkv"]) is None
    assert split_trims(["A.part002.mkv", "A.part001.mkv"]) is None


def test_parse_media_id_override():
    imdb = providers.parse_media_id_override("https://www.imdb.com/title/tt11912196/")
    assert imdb["imdb_id"] == "tt11912196"
    assert imdb["url"] == "https://www.imdb.com/title/tt11912196/"
    tmdb = providers.parse_media_id_override("https://www.themoviedb.org/tv/12345")
    assert (tmdb["tmdb_id"], tmdb["media_kind"]) == ("12345", "tv")
    assert providers.parse_media_id_override("hello") is None
    assert providers.parse_media_id_override("") is None


def test_ssar_and_id_flags_parse():
    args = {"link": "", "-ssar": False, "-id": "", "-n": ""}
    arg_parser(["-id", "tt0133093", "https://example.com/a.mkv", "-ssar"], args)
    assert args["-ssar"] is True
    assert args["-id"] == "tt0133093"
    assert args["link"] == "https://example.com/a.mkv"


class _Resp:
    def __init__(self, data, status=200):
        self._data = data
        self.status_code = status

    def json(self):
        return self._data


class _Client:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    async def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        for suffix, data in self.routes.items():
            if url.endswith(suffix):
                return _Resp(data)
        return _Resp({}, 404)


@pytest.mark.asyncio
async def test_tmdb_provider_parses_search_results(monkeypatch):
    client = _Client(
        {
            "/search/movie": {
                "results": [
                    {"id": 1, "title": "The Matrix Reloaded", "release_date": "2003-05-15"},
                    {"id": 603, "title": "The Matrix", "release_date": "1999-03-30"},
                ]
            }
        }
    )
    monkeypatch.setattr(providers, "get_client", AsyncMock(return_value=client))
    monkeypatch.setattr(Config, "TMDB_ACCESS_TOKEN", "k" * 32)
    meta = await providers.TMDbProvider().find_title("The Matrix", "1999", "movie")
    assert (meta.title, meta.year, meta.provider_id) == ("The Matrix", "1999", "603")
    assert client.calls[0][1]["params"]["api_key"] == "k" * 32


@pytest.mark.asyncio
async def test_tmdb_provider_is_skipped_without_token(monkeypatch):
    client = _Client({})
    monkeypatch.setattr(providers, "get_client", AsyncMock(return_value=client))
    monkeypatch.setattr(Config, "TMDB_ACCESS_TOKEN", "")
    assert await providers.TMDbProvider().find_title("The Matrix") is None
    assert client.calls == []


@pytest.mark.asyncio
async def test_kitsu_provider_exact_match(monkeypatch):
    client = _Client(
        {
            "/anime": {
                "data": [
                    {"id": "11", "attributes": {"canonicalTitle": "Naruto", "startDate": "2002-10-03"}}
                ]
            }
        }
    )
    monkeypatch.setattr(providers, "get_client", AsyncMock(return_value=client))
    meta = await providers.KitsuProvider().find_title("naruto", media_type="single_episode")
    assert (meta.title, meta.year, meta.provider, meta.series_title) == (
        "Naruto",
        "2002",
        "kitsu",
        "Naruto",
    )


@pytest.mark.asyncio
async def test_tmdb_poster_link_prefers_backdrop_for_media(monkeypatch):
    client = _Client(
        {
            "/search/multi": {"results": [{"id": 603, "title": "The Matrix", "media_type": "movie", "release_date": "1999-03-30"}]},
            "/movie/603/images": {
                "backdrops": [{"iso_639_1": None, "file_path": "/b.jpg"}],
                "posters": [{"iso_639_1": "en", "file_path": "/p.jpg"}],
            },
        }
    )
    monkeypatch.setattr(tmdb_utils, "get_client", AsyncMock(return_value=client))
    monkeypatch.setattr(Config, "TMDB_ACCESS_TOKEN", "k" * 32)
    assert await tmdb_utils.get_tmdb_poster_link("The Matrix", "1999") == f"{tmdb_utils.TMDB_IMAGE_URL}/b.jpg"
    assert await tmdb_utils.get_tmdb_poster_link("The Matrix", "1999", as_doc=True) == f"{tmdb_utils.TMDB_IMAGE_URL}/p.jpg"


class _FakeSevenZ:
    """Writes the configured children of an archive into the destination."""

    children = {}
    calls = []

    def __init__(self, listener):
        pass

    async def extract(self, f_path, dest, pswd):
        type(self).calls.append(ospath.basename(f_path))
        made = type(self).children.get(ospath.basename(f_path))
        if made is None:
            return 2
        import os

        os.makedirs(dest, exist_ok=True)
        for child in made(ospath.basename(f_path)):
            with open(ospath.join(dest, child), "w") as handle:
                handle.write("x")
        return 0


def _extract_listener(task_dir, is_file=True):
    return SimpleNamespace(
        extract=True,
        is_file=is_file,
        up_dir="",
        dir=str(task_dir),
        name="task",
        mid=987654,
        message=None,
        is_cancelled=False,
        proceed_count=0,
        subname="",
        on_download_error=AsyncMock(),
    )


@pytest.fixture
def fake_extract(monkeypatch):
    _FakeSevenZ.calls = []
    monkeypatch.setattr(common, "SevenZ", _FakeSevenZ)
    monkeypatch.setattr(common, "SevenZStatus", lambda *args: None)

    async def run_inline(func, *args, **kwargs):
        return func(*args, **kwargs)

    monkeypatch.setattr(common, "sync_to_async", run_inline)
    sent = AsyncMock()
    monkeypatch.setattr(common, "send_message", sent)
    yield sent
    common.task_dict.pop(987654, None)


@pytest.mark.asyncio
async def test_nested_archives_are_extracted_in_one_task(tmp_path, fake_extract):
    _FakeSevenZ.children = {
        "outer.rar": lambda _n: ["inner.zip"],
        "inner.zip": lambda _n: ["movie.mkv"],
    }
    (tmp_path / "outer.rar").write_text("x")
    listener = _extract_listener(tmp_path)
    result = await common.TaskConfig.proceed_extract(listener, str(tmp_path / "outer.rar"), "gid")
    assert result == str(tmp_path / "outer")
    assert sorted(p.name for p in (tmp_path / "outer").iterdir()) == ["movie.mkv"]
    assert not (tmp_path / "outer.rar").exists()
    assert _FakeSevenZ.calls == ["outer.rar", "inner.zip"]


@pytest.mark.asyncio
async def test_endless_nested_archive_is_capped(tmp_path, fake_extract):
    def deeper(name):
        return [f"n{int(name[1:-4]) + 1}.zip"]

    _FakeSevenZ.children = {f"n{i}.zip": deeper for i in range(50)}
    (tmp_path / "n0.zip").write_text("x")
    listener = _extract_listener(tmp_path)
    await common.TaskConfig.proceed_extract(listener, str(tmp_path / "n0.zip"), "gid")
    assert len(_FakeSevenZ.calls) == common.MAX_EXTRACT_PASSES


@pytest.mark.asyncio
async def test_failed_nested_archive_is_kept_and_not_retried(tmp_path, fake_extract):
    _FakeSevenZ.children = {"outer.zip": lambda _n: ["broken.zip", "a.mkv"]}
    (tmp_path / "outer.zip").write_text("x")
    listener = _extract_listener(tmp_path)
    result = await common.TaskConfig.proceed_extract(listener, str(tmp_path / "outer.zip"), "gid")
    assert result == str(tmp_path / "outer")
    assert (tmp_path / "outer" / "broken.zip").exists()
    assert _FakeSevenZ.calls == ["outer.zip", "broken.zip"]
    fake_extract.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_outer_archive_still_uploads_original(tmp_path, fake_extract):
    _FakeSevenZ.children = {}
    (tmp_path / "bad.zip").write_text("x")
    listener = _extract_listener(tmp_path)
    result = await common.TaskConfig.proceed_extract(listener, str(tmp_path / "bad.zip"), "gid")
    assert result == str(tmp_path / "bad.zip")
    assert (tmp_path / "bad.zip").exists()
    assert _FakeSevenZ.calls == ["bad.zip"]


@pytest.mark.parametrize(
    ("name", "title", "year"),
    [
        ("2012.2009.1080p.BluRay.mkv", "2012", "2009"),
        ("1917 (2019) 1080p.mkv", "1917", "2019"),
        ("Blade.Runner.2049.2017.2160p.mkv", "Blade Runner 2049", "2017"),
        ("Blade Runner 2049 1080p.mkv", "Blade Runner 2049", None),
        ("300.2006.720p.mkv", "300", "2006"),
        ("Wonder.Woman.1984.2020.1080p.mkv", "Wonder Woman 1984", "2020"),
        ("Mad.Max.Fury.Road.2015.1080p.mkv", "Mad Max Fury Road", "2015"),
        ("The.Italian.Job.2003.mkv", "The Italian Job", "2003"),
        ("Catch.Me.If.You.Can.2002.1080p.mkv", "Catch Me If You Can", "2002"),
        ("Once.Upon.a.Time.in.Hollywood.2019.mkv", "Once Upon a Time in Hollywood", "2019"),
        ("(500) Days of Summer (2009).mkv", "500 Days of Summer", "2009"),
        ("WALL.E.2008.1080p.mkv", "WALL E", "2008"),
        ("Mission - 300 (2010).mkv", "Mission - 300", "2010"),
        ("Movie - 2020 - 1080p.mkv", "Movie", "2020"),
        ("Movie.2020.DDP5.1x264.mkv", "Movie", "2020"),
        ("Movie Hindi 1080p WEB-DL.mkv", "Movie", None),
        ("@MoviesHub_The_Matrix_1999_1080p.mkv", "The Matrix", "1999"),
        ("www.1TamilMV.com - Leo (2023) Tamil 1080p.mkv", "Leo", "2023"),
        ("কালবেলা (2022) 1080p.mkv", "কালবেলা", "2022"),
    ],
)
def test_movie_titles(name, title, year):
    ctx = parse_smart_filename(name)
    assert (ctx.media_type, ctx.title, ctx.year) == (SmartMediaType.MOVIE, title, year)


@pytest.mark.parametrize(
    ("name", "title", "identity"),
    [
        ("Show.S01E01E02.1080p.mkv", "Show", "S01E01-E02"),
        ("Show.S01E05-1080p.mkv", "Show", "S01E05"),
        ("Show.S01.E05.1080p.mkv", "Show", "S01E05"),
        ("Friends 1x05 The One.mkv", "Friends", "S01E05"),
        ("Show.Season.1.Episode.5.1080p.mkv", "Show", "S01E05"),
        ("Stranger_Things_S04E01_1080p.mkv", "Stranger Things", "S04E01"),
        ("Made.in.Abyss.S01E02.mkv", "Made in Abyss", "S01E02"),
        ("Apple.Never.Falls.S01E01.mkv", "Apple Never Falls", "S01E01"),
        ("Doctor.Who.2005.S01E01.mkv", "Doctor Who", "S01E01"),
        ("[SubsPlease] Spy x Family S2 - 05 (1080p) [ABCD1234].mkv", "Spy x Family", "S02E05"),
        ("[Erai-raws] Jujutsu Kaisen 2nd Season - 05 [1080p].mkv", "Jujutsu Kaisen", "S02E05"),
        ("[SubsPlease] One Piece - 1085 (1080p) [ABCD1234].mkv", "One Piece", "E1085"),
        ("[Group] Title - 05v2 (720p).mkv", "Title", "E05"),
        ("[Group] Title - 01-12 (1080p).mkv", "Title", "E01-E12"),
    ],
)
def test_episode_names(name, title, identity):
    ctx = parse_smart_filename(name)
    parts = SmartFilenameBuilder().make_parts(ctx, None, SmartMediaMetadata())
    assert (parts.title, parts.identity) == (title, identity)


@pytest.mark.parametrize(
    "name",
    [
        "The.Daily.Show.2024.05.12.1080p.WEB.mkv",
        "WhatsApp Video 2023-05-12 at 10.20.30.mp4",
        "The.Matrix.1999.1080p.sample.mkv",
        "Movie.2020.CD1.avi",
        "Movie.2020.1080p.mkv.001",
        "Show.S01-S03.1080p.mkv",
        "Python Course - 12 - Functions.mp4",
        "Goa Trip 2023 day 2.mp4",
        "Naruto - 12.mkv",
        "S01E05.Pilot.1080p.mkv",
        "video.mp4",
    ],
)
def test_unclear_names_are_not_renamed_without_a_match(name):
    ctx = parse_smart_filename(name)
    assert SmartFilenameBuilder().make_parts(ctx, None, SmartMediaMetadata()) is None


def test_quality_uses_width_for_cropped_films():
    assert smart.quality_from_size(1280, 536) == "720p"
    assert smart.quality_from_size(1920, 800) == "1080p"
    assert smart.quality_from_size(720, 576) == "576p"
    assert smart.quality_from_size(1080, 1920) == "1080p"


@pytest.mark.parametrize(
    ("query", "found", "year", "found_year", "ok"),
    [
        ("Spider Man", "Spider-Man", None, None, True),
        ("Les Miserables", "Les Misérables", "2012", "2012", True),
        ("Avengers", "Avengers: Endgame", None, None, False),
        ("Demon Slayer", "Demon Slayer: Mugen Train", None, "2020", False),
        ("Apollo 13", "Apollo 18", None, None, False),
        ("Iron Man", "Iron Man 2", "2008", "2010", False),
        ("The Dispatch", "The French Dispatch", None, None, False),
        ("Dune", "Dune", "2021", "1984", False),
    ],
)
def test_wrong_titles_are_rejected(query, found, year, found_year, ok):
    assert bool(providers.title_match_score(query, found, year, found_year)[0]) is ok


@pytest.mark.asyncio
async def test_dead_provider_is_not_asked_for_every_episode(monkeypatch):
    calls = []

    class Down:
        async def get(self, url, **kwargs):
            calls.append(url)
            return _Resp({}, 429)

    monkeypatch.setattr(providers, "get_client", AsyncMock(return_value=Down()))
    monkeypatch.setattr(Config, "TMDB_ACCESS_TOKEN", "k" * 32)
    monkeypatch.setattr(
        providers, "sync_to_async", AsyncMock(side_effect=TimeoutError("imdb down"))
    )
    resolver = providers.CanonicalMetadataResolver()
    for episode in range(1, 25):
        assert await resolver.resolve_episode("Show", 1, episode) is None
    assert len(calls) == 4  # two each for TVDB/Cinemeta and TMDb
    assert providers.sync_to_async.await_count == 1


def _video(season, episode, title):
    return {"season": season, "episode": episode, "number": episode, "name": title}


@pytest.mark.asyncio
async def test_cinemeta_keeps_season_and_ignores_specials(monkeypatch):
    videos = [
        _video(0, 1, "OVA"),
        *(_video(1, n, f"One {n}") for n in range(1, 25)),
        _video(2, 22, "Episode 22"),
    ]
    client = _Client(
        {
            "/top/search=Show.json": {"metas": [{"id": "tt1", "name": "Show"}]},
            "/meta/series/tt1.json": {"meta": {"videos": videos}},
        }
    )
    monkeypatch.setattr(providers, "get_client", AsyncMock(return_value=client))
    cinemeta = providers.CinemetaProvider()
    meta = await cinemeta.find_episode("Show", 2, 22)
    # "Episode 22" is a placeholder; season 1 also has a number 22.
    assert (meta.season, meta.episode, meta.episode_title) == (2, 22, None)
    meta = await cinemeta.find_episode("Show", 1, 25)
    assert (meta.season, meta.episode) == (2, 22)
    assert len(client.calls) == 2  # search and episode list are fetched once


def _renamer_listener(**extra):
    return SimpleNamespace(
        file_details={}, media_id="", is_cancelled=False, name="", **extra
    )


@pytest.fixture
def offline_rename(monkeypatch):
    async def no_match(self, *args, **kwargs):
        return None

    monkeypatch.setattr(providers.CanonicalMetadataResolver, "resolve_title", no_match)
    monkeypatch.setattr(providers.CanonicalMetadataResolver, "resolve_episode", no_match)
    monkeypatch.setattr(smart, "is_video_media", AsyncMock(return_value=True))
    monkeypatch.setattr(
        smart, "probe_smart_media_metadata", AsyncMock(return_value=SmartMediaMetadata())
    )

    async def run_inline(func, *args, **kwargs):
        return func(*args, **kwargs)

    monkeypatch.setattr("bot.helper.ext_utils.bot_utils.sync_to_async", run_inline)


@pytest.mark.asyncio
async def test_two_files_never_overwrite_each_other(tmp_path, offline_rename):
    (tmp_path / "Movie.2020.1080p.Extended-A.mkv").write_text("a")
    (tmp_path / "Movie.2020.1080p.Theatrical-B.mkv").write_text("b")
    listener = _renamer_listener()
    assert await smart.apply_listener_smart_autorename(listener, str(tmp_path), "", "") == str(
        tmp_path
    )
    assert {p.name: p.read_text() for p in tmp_path.iterdir()} == {
        "Movie.2020.1080p.mkv": "a",
        "Movie.2020.1080p.Theatrical-B.mkv": "b",
    }


@pytest.mark.asyncio
async def test_long_affixes_keep_the_name_and_the_task(tmp_path, offline_rename):
    path = tmp_path / "Movie.2020.1080p.mkv"
    path.write_text("a")
    result = await smart.apply_listener_smart_autorename(
        _renamer_listener(), str(path), "x" * 60, ""
    )
    assert result == str(path)
    assert path.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("template", ["", "{smartcaption}"])
async def test_affixes_are_applied_once(tmp_path, offline_rename, template):
    path = tmp_path / "Movie.2020.1080p.x264-GRP.mkv"
    path.write_text("a")
    listener = _renamer_listener(
        user_dict={}, is_leech=True, smart_autorename=True, transmission_mode="bot"
    )
    new_path = await smart.apply_listener_smart_autorename(listener, str(path), "@me ", " end")
    tg = object.__new__(uploader.TelegramUploader)
    tg._listener = listener
    tg._lprefix, tg._lsuffix, tg._lcaption, tg._lfont = "<b>@me</b> ", " end", template, ""
    tg._smart_autorename = True
    tg._split_quality_cache = {}
    tg._reserved_upload_paths = set()
    tg._state_lock = uploader.Lock()
    up_path, caption = await tg._prepare_file(ospath.basename(new_path), str(tmp_path))
    assert ospath.basename(up_path) == "@me Movie.2020.1080p.x264 end.mkv"
    assert caption.count("@me") == 1
    assert caption.count(" end.mkv") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Movie.part001.mkv", "Movie end.part001.mkv"),
        ("Movie.mkv.001", "Movie end.mkv.001"),
        ("Movie.mkv", "Movie end.mkv"),
    ],
)
async def test_suffix_keeps_split_names_joinable(tmp_path, name, expected):
    (tmp_path / name).write_text("a")
    tg = object.__new__(uploader.TelegramUploader)
    tg._listener = _renamer_listener(user_dict={}, is_leech=True)
    tg._lprefix, tg._lsuffix, tg._lcaption, tg._lfont = "", " end", "", ""
    tg._smart_autorename = False
    tg._reserved_upload_paths = set()
    tg._state_lock = uploader.Lock()
    up_path, caption = await tg._prepare_file(name, str(tmp_path))
    assert ospath.basename(up_path) == caption == expected


@pytest.mark.asyncio
async def test_poster_needs_a_matching_title(monkeypatch):
    client = _Client(
        {"/search/multi": {"results": [{"id": 1, "title": "Another Film", "media_type": "movie"}]}}
    )
    monkeypatch.setattr(tmdb_utils, "get_client", AsyncMock(return_value=client))
    monkeypatch.setattr(Config, "TMDB_ACCESS_TOKEN", "k" * 32)
    monkeypatch.setattr(tmdb_utils, "_poster_cache", {})
    for _ in range(3):
        assert await tmdb_utils.get_auto_thumbnail("Home.Video.2021.1080p.mkv") is None
    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_nested_pass_leaves_programs_and_images_alone(tmp_path, fake_extract):
    _FakeSevenZ.children = {
        "game.zip": lambda _n: ["setup.exe", "disc.iso"],
        "setup.exe": lambda _n: ["junk"],
        "disc.iso": lambda _n: ["junk"],
    }
    (tmp_path / "game.zip").write_text("x")
    listener = _extract_listener(tmp_path)
    await common.TaskConfig.proceed_extract(listener, str(tmp_path / "game.zip"), "gid")
    assert sorted(p.name for p in (tmp_path / "game").iterdir()) == ["disc.iso", "setup.exe"]


@pytest.mark.asyncio
async def test_only_volumes_of_extracted_archives_are_deleted(tmp_path, fake_extract):
    _FakeSevenZ.children = {"good.part1.rar": lambda _n: ["a.mkv"]}
    pack = tmp_path / "pack"
    pack.mkdir()
    for name in ("good.part1.rar", "good.part2.rar", "bad.zip", "film.mkv.001", "film.mkv.002"):
        (pack / name).write_text("x")
    listener = _extract_listener(tmp_path, is_file=False)
    assert await common.TaskConfig.proceed_extract(listener, str(pack), "gid") == str(pack)
    assert sorted(p.name for p in pack.iterdir()) == [
        "a.mkv",
        "bad.zip",
        "film.mkv.001",
        "film.mkv.002",
    ]
    fake_extract.assert_awaited_once()


@pytest.mark.asyncio
async def test_failed_extraction_leaves_no_partial_files(tmp_path, monkeypatch, fake_extract):
    async def partial(self, f_path, dest, pswd):
        import os

        os.makedirs(ospath.join(dest, "sub"), exist_ok=True)
        open(ospath.join(dest, "sub", "movie.mkv"), "w").close()
        return 2

    monkeypatch.setattr(_FakeSevenZ, "extract", partial)
    (tmp_path / "bad.zip").write_text("x")
    listener = _extract_listener(tmp_path)
    await common.TaskConfig.proceed_extract(listener, str(tmp_path / "bad.zip"), "gid")
    assert [p.name for p in tmp_path.rglob("*")] == ["bad.zip"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "series", "expected"),
    [
        ("Apollo - 13.mkv", False, "Real.Title.1995.mkv"),
        ("Show.S01E02.mkv", True, "Real.Title.S01E02.mkv"),
        # A series id cannot tell which episode this is.
        ("Extras 1080p.mkv", True, "Extras 1080p.mkv"),
    ],
)
async def test_media_id_decides_movie_or_series(
    tmp_path, monkeypatch, offline_rename, name, series, expected
):
    monkeypatch.setattr(
        providers.CanonicalMetadataResolver,
        "resolve_by_id",
        AsyncMock(
            return_value=providers.CanonicalMetadata(
                title="Real Title", year="1995", series_title="Real Title" if series else None
            )
        ),
    )
    (tmp_path / name).write_text("a")
    await smart.SmartAutoRename().rename_get_meta(str(tmp_path / name), media_id="tt0112384")
    assert [p.name for p in tmp_path.iterdir()] == [expected]
