import re
from asyncio import wait_for
from dataclasses import dataclass
from difflib import SequenceMatcher
from logging import getLogger
from unicodedata import combining, normalize
from urllib.parse import quote

from bot.core.config_manager import Config

from .bot_utils import sync_to_async
from .http_client import get_client

LOGGER = getLogger(__name__)


def _normalize_title(text: str) -> str:
    norm = "".join(c for c in normalize("NFKD", text.lower()) if not combining(c))
    norm = re.sub(r"[^\w\s]", "", norm.replace("&", " and ")).strip()
    return re.sub(r"\s+", " ", norm)


def _extract_main_title(text: str) -> str:
    head = re.split(r"\s*:\s*|\s+[-–—]\s+", text.strip(), maxsplit=1)[0]
    return _normalize_title(head)


_SEQ_WORD_MAP = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "i": 1,
    "ii": 2,
    "iii": 3,
    "iv": 4,
    "v": 5,
    "vi": 6,
    "vii": 7,
    "viii": 8,
    "ix": 9,
    "x": 10,
}

_PART_SEQ_RE = re.compile(
    r"(?i)\b(?:part|vol(?:ume)?|chapter|book)\s+(\d{1,2}|one|two|three|four|five|six|seven|eight|nine|ten|i{1,3}|iv|vi{0,3}|ix|x)\b"
)
_TRAIL_NUM_SEQ_RE = re.compile(r"\s(\d{1,2})\s*$")
_TRAIL_ROMAN_SEQ_RE = re.compile(r"(?i)\s(ii|iii|iv|vi|vii|viii|ix)\s*$|\s+(I)\s*$")
_PART_ONE_TAIL_RE = re.compile(r"(?i)(?:\s*[:\-–—]\s*|\s+)part\s+(?:one|1|i)\s*$")


def _extract_sequel_num(text: str) -> int | None:
    """Extract small sequel/part number (1..15) if explicitly present."""
    if m := _PART_SEQ_RE.search(text):
        tok = m.group(1).lower()
        val = int(tok) if tok.isdigit() else _SEQ_WORD_MAP.get(tok)
        if val and 1 <= val <= 15:
            return val
    if m := _TRAIL_NUM_SEQ_RE.search(text.strip()):
        val = int(m.group(1))
        if 1 <= val <= 15:
            return val
    if m := _TRAIL_ROMAN_SEQ_RE.search(text.strip()):
        tok = (m.group(1) or m.group(2) or "").lower()
        return _SEQ_WORD_MAP.get(tok)
    return None


def _strip_part_one_tail(text: str) -> str | None:
    stripped = _PART_ONE_TAIL_RE.sub("", text.strip()).strip(" :-–—")
    if stripped and stripped != text.strip():
        return stripped
    return None


def _title_numbers(text: str) -> list[str]:
    numbers = re.findall(r"\d+", text)
    if not numbers and (sequel := _extract_sequel_num(text)):
        numbers = [str(sequel)]
    return numbers


def title_match_score(
    query: str,
    res_title: str,
    year: str | None = None,
    res_year: str | None = None,
) -> tuple[int, int, float]:
    """Score a candidate title; tier 0 means "do not use it".

    A wrong title is worse than none, so anything looser than an equal title
    must be confirmed by the year or be a near-typo.
    """
    none = (0, 0, 0.0)
    q_norm = _normalize_title(query or "")
    r_norm = _normalize_title(res_title or "")
    if not q_norm or not r_norm:
        return none

    q_seq = _extract_sequel_num(query)
    r_seq = _extract_sequel_num(res_title)
    if q_seq is not None and r_seq is not None and q_seq != r_seq:
        return none

    year_bonus = 0
    q_year, r_year = str(year or "")[:4], str(res_year or "")[:4]
    if q_year.isdigit() and r_year.isdigit():
        # Release names and databases often disagree by one year.
        diff = abs(int(q_year) - int(r_year))
        if diff > 1:
            return none
        year_bonus = 2 - diff

    ratio = SequenceMatcher(None, q_norm, r_norm).ratio()
    # "Spider Man" and "Spider-Man", "S W A T" and "S.W.A.T." are equal.
    if q_norm.replace(" ", "") == r_norm.replace(" ", ""):
        return (4, year_bonus, ratio)

    same_year = year_bonus == 2
    if same_year and q_norm == _extract_main_title(res_title):
        return (3, year_bonus, ratio)

    base = _strip_part_one_tail(query)
    if base and _normalize_title(base) == r_norm:
        return (2, year_bonus, ratio)
    if same_year and len(q_norm) >= 3 and r_norm.startswith(f"{q_norm} "):
        return (2, year_bonus, ratio)

    if (
        len(q_norm) >= 8
        and ratio >= (0.8 if same_year else 0.92)
        and _title_numbers(query) == _title_numbers(res_title)
    ):
        return (1, year_bonus, ratio)
    return none


_IMDB_ID_RE = re.compile(r"(?i)\b(tt\d{5,10})\b")
_TMDB_URL_RE = re.compile(r"(?i)(?:themoviedb\.org/|tmdb:)(?:(movie|tv)/)?(\d+)")
_TMDB_KIND_ID_RE = re.compile(r"(?i)^(movie|tv)[/:](\d+)$")


def parse_media_id_override(raw_id: str | None) -> dict | None:
    """Parse an IMDb/TMDb ID or URL into normalized override info."""
    if not raw_id:
        return None
    text = str(raw_id).strip()
    if not text:
        return None

    if m_imdb := _IMDB_ID_RE.search(text):
        imdb_id = f"tt{m_imdb.group(1)[2:]}"
        imdb_url = f"https://www.imdb.com/title/{imdb_id}/"
        return {
            "provider": "imdb",
            "imdb_id": imdb_id,
            "imdb_url": imdb_url,
            "tmdb_id": None,
            "tmdb_url": None,
            "media_kind": None,
            "label": "IMDB",
            "url": imdb_url,
        }

    m_tmdb = _TMDB_URL_RE.search(text) or _TMDB_KIND_ID_RE.match(text)
    if m_tmdb:
        kind = m_tmdb.group(1).lower() if m_tmdb.group(1) else None
        tmdb_id = m_tmdb.group(2)
        url_kind = kind or "movie"
        tmdb_url = f"https://www.themoviedb.org/{url_kind}/{tmdb_id}"
        return {
            "provider": "tmdb",
            "imdb_id": None,
            "imdb_url": None,
            "tmdb_id": tmdb_id,
            "tmdb_url": tmdb_url,
            "media_kind": kind,
            "label": "TMDB",
            "url": tmdb_url,
        }

    return None


def select_best_candidate(query: str, items: list, get_titles, get_year, year: str | None = None):
    """Return (item, score) of the best match; item is None without one.

    get_titles returns every known title of an item (localized, original, ...).
    """
    best = None
    best_score = (0, 0, 0.0)
    for item in items:
        res_year = get_year(item)
        score = max(
            (title_match_score(query, t, year, res_year) for t in get_titles(item) if t),
            default=(0, 0, 0.0),
        )
        # Results come by relevance, so the first of equals wins.
        if score[0] and score > best_score:
            best, best_score = item, score
    return best, best_score


_SERIES_TYPES = ("single_episode", "episode_range", "season_pack")


def _real_episode_title(title: str | None) -> str | None:
    """Drop placeholders such as "Episode 5" that databases use for unnamed episodes."""
    if not title or re.match(r"(?i)^(?:episode|ep\.?)\s*#?[\d.]+$", title.strip()):
        return None
    return title.strip()


@dataclass
class CanonicalMetadata:
    title: str | None = None
    year: str | None = None
    series_title: str | None = None
    episode_title: str | None = None
    provider: str | None = None
    provider_id: str | None = None
    ott: str | None = None
    season: int | None = None
    episode: int | None = None
    match: tuple[int, int, float] = (0, 0, 0.0)


class _JsonApi:
    """GET with a per-task cache and a breaker for unreachable services.

    One resolver serves every file of a task: without the breaker a dead
    service would cost its full timeout again for each episode of a season.
    """

    NAME = ""
    TIMEOUT = 10
    MAX_FAILURES = 2

    def __init__(self):
        self._responses: dict = {}
        self._failures = 0

    async def _get_json(self, url: str, params: dict | None = None, headers: dict | None = None):
        key = (url, tuple(sorted((params or {}).items())))
        if key in self._responses:
            return self._responses[key]
        if self._failures >= self.MAX_FAILURES:
            return None
        try:
            client = await get_client()
            resp = await wait_for(
                client.get(url=url, params=params, headers=headers, timeout=self.TIMEOUT),
                self.TIMEOUT,
            )
            status = resp.status_code
            data = resp.json() if status == 200 else None
        except Exception as exc:
            self._failures += 1
            LOGGER.warning(f"{self.NAME} Smart Rename request failed: {str(exc) or repr(exc)}")
            return None
        if status in (401, 403):
            LOGGER.warning(f"{self.NAME} refused the request (HTTP {status}), skipping it")
            self._failures = self.MAX_FAILURES
            return None
        if status == 429 or status >= 500:
            self._failures += 1
            LOGGER.warning(f"{self.NAME} returned HTTP {status}")
            return None
        self._failures = 0
        if len(self._responses) >= 50:
            self._responses.clear()
        self._responses[key] = data
        return data


class KitsuProvider(_JsonApi):
    NAME = "Kitsu"
    KITSU_BASE = "https://kitsu.io/api/edge"

    async def _request(self, path: str, params: dict | None = None):
        return await self._get_json(
            f"{self.KITSU_BASE}{path}", params, {"Accept": "application/vnd.api+json"}
        )

    async def find_title(
        self,
        title: str,
        year: str | None = None,
        media_type: str | None = None,
    ) -> CanonicalMetadata | None:
        data = await self._request("/anime", {"filter[text]": title, "page[limit]": "5"})

        def _year(item):
            return (item["attributes"].get("startDate") or "")[:4] or None

        def _titles(item):
            attrs = item["attributes"]
            return [attrs.get("canonicalTitle"), *(attrs.get("titles") or {}).values()]

        item, score = select_best_candidate(
            title, (data or {}).get("data") or [], _titles, _year, year
        )
        if not item:
            return None
        name = next(t for t in _titles(item) if t)
        return CanonicalMetadata(
            title=name,
            year=_year(item) or year,
            series_title=name if media_type in _SERIES_TYPES else None,
            provider="kitsu",
            provider_id=str(item.get("id")),
            match=score,
        )

    async def find_episode(
        self,
        series_title: str,
        season: int,
        episode: int,
        year: str | None = None,
    ) -> CanonicalMetadata | None:
        meta = await self.find_title(series_title, year=year, media_type="single_episode")
        # Kitsu lists every season as its own title, so this entry only knows
        # the episodes of the first one.
        if not meta or season != 1:
            return meta
        data = await self._request(
            f"/anime/{meta.provider_id}/episodes",
            {"filter[number]": str(episode)},
        )
        if data and data.get("data"):
            attrs = data["data"][0].get("attributes", {})
            titles = attrs.get("titles") or {}
            meta.episode_title = _real_episode_title(
                attrs.get("canonicalTitle")
                or titles.get("en_us")
                or titles.get("en")
                or titles.get("en_jp")
            )
        return meta


class CinemetaProvider(_JsonApi):
    NAME = "Cinemeta"
    CINEMETA_BASE = "https://v3-cinemeta.strem.io"

    async def _request(self, path: str):
        return await self._get_json(f"{self.CINEMETA_BASE}{path}")

    @staticmethod
    def _year(item):
        return str(item.get("releaseInfo") or item.get("year") or "")[:4] or None

    @staticmethod
    def _set_episode(result: CanonicalMetadata, videos: list, season: int, episode: int):
        video = next(
            (v for v in videos if v.get("season") == season and v.get("episode") == episode),
            None,
        )
        if not video and season == 1:
            # Absolute numbering ("One Piece - 1085") counts across the regular
            # seasons; season 0 holds the specials.
            regular = [v for v in videos if v.get("season")]
            if 0 < episode <= len(regular):
                video = regular[episode - 1]
        if video:
            result.season = video.get("season")
            result.episode = video.get("episode")
            result.episode_title = _real_episode_title(video.get("title") or video.get("name"))

    async def find_title(
        self,
        title: str,
        year: str | None = None,
        media_type: str | None = None,
    ) -> CanonicalMetadata | None:
        stype = "movie" if media_type == "movie" else "series"
        queries = [title]
        if base := _strip_part_one_tail(title):
            queries.append(base)
        for query in queries:
            data = await self._request(
                f"/catalog/{stype}/top/search={quote(query.strip(), safe='')}.json"
            )
            item, score = select_best_candidate(
                title,
                (data or {}).get("metas") or [],
                lambda it: [it.get("name")],
                self._year,
                year,
            )
            if item:
                return CanonicalMetadata(
                    title=item["name"],
                    year=self._year(item) or year,
                    series_title=item["name"] if media_type in _SERIES_TYPES else None,
                    provider="cinemeta",
                    provider_id=item.get("id"),
                    match=score,
                )
        return None

    async def find_episode(
        self,
        series_title: str,
        season: int,
        episode: int,
        year: str | None = None,
    ) -> CanonicalMetadata | None:
        meta = await self.find_title(series_title, year=year, media_type="single_episode")
        if meta and meta.provider_id:
            detail = await self._request(f"/meta/series/{meta.provider_id}.json")
            videos = ((detail or {}).get("meta") or {}).get("videos") or []
            self._set_episode(meta, videos, season, episode)
        return meta

    async def get_by_imdb_id(
        self,
        imdb_id: str,
        media_type: str | None = None,
        season: int | None = None,
        episode: int | None = None,
    ) -> CanonicalMetadata | None:
        # Series first: the movie endpoint answers a series id with an unrelated
        # movie, while the series endpoint is empty for movies.
        for stype in ("series", "movie"):
            detail = await self._request(f"/meta/{stype}/{imdb_id}.json")
            meta = (detail or {}).get("meta") or {}
            if not meta.get("name"):
                continue
            name = meta["name"]
            result = CanonicalMetadata(
                title=name,
                year=self._year(meta),
                series_title=name if stype == "series" else None,
                provider="cinemeta",
                provider_id=imdb_id,
            )
            if stype == "series" and season is not None and episode is not None:
                self._set_episode(result, meta.get("videos") or [], season, episode)
            return result
        return None


class TVDBProvider:
    """Uses Cinemeta TVDB catalogue and lookup endpoints as TVDB proxy."""

    def __init__(self, cinemeta: CinemetaProvider | None = None):
        self.cinemeta = cinemeta or CinemetaProvider()

    async def find_title(self, title, year=None, media_type=None) -> CanonicalMetadata | None:
        res = await self.cinemeta.find_title(title, year=year, media_type=media_type)
        if res:
            res.provider = "tvdb"
        return res

    async def find_episode(
        self, series_title, season, episode, year=None
    ) -> CanonicalMetadata | None:
        res = await self.cinemeta.find_episode(series_title, season, episode, year=year)
        if res:
            res.provider = "tvdb"
        return res


class IMDbProvider:
    # imdbio is blocking and sets no timeout of its own.
    TIMEOUT = 20

    def __init__(self):
        self._down = False

    async def _call(self, func, *args):
        if self._down:
            return None
        try:
            return await wait_for(sync_to_async(func, *args), self.TIMEOUT)
        except Exception as exc:
            # Blocked or unreachable: every further call would cost as much.
            self._down = True
            LOGGER.warning(f"IMDb Smart Rename lookup failed: {str(exc) or repr(exc)}")
            return None

    async def find_title(
        self,
        title: str,
        year: str | None = None,
        media_type: str | None = None,
    ) -> CanonicalMetadata | None:
        from imdbio import search_title

        if media_type == "movie":
            kinds = {"movie", "tvMovie", "video"}
        else:
            kinds = {"tvSeries", "tvMiniSeries"}
        found = await self._call(search_title, title.strip().lower())
        item, score = select_best_candidate(
            title,
            [t for t in getattr(found, "titles", None) or [] if t.kind in kinds],
            lambda it: [it.title_localized, it.title],
            lambda it: it.year,
            year,
        )
        if not item:
            return None
        name = item.title_localized or item.title
        return CanonicalMetadata(
            title=name,
            year=str(item.year) if item.year else None,
            series_title=name if media_type in _SERIES_TYPES else None,
            provider="imdb",
            provider_id=f"tt{item.id}",
            match=score,
        )

    async def _episode_title(self, imdb_id: str, season: int, episode: int) -> str | None:
        from imdbio import get_season_episodes

        listing = await self._call(get_season_episodes, imdb_id, season)
        return next(
            (
                _real_episode_title(ep.title)
                for ep in getattr(listing, "episodes", None) or []
                if ep.episode == episode
            ),
            None,
        )

    async def find_episode(
        self,
        series_title: str,
        season: int,
        episode: int,
        year: str | None = None,
    ) -> CanonicalMetadata | None:
        meta = await self.find_title(series_title, year=year, media_type="single_episode")
        if meta:
            meta.episode_title = await self._episode_title(meta.provider_id, season, episode)
        return meta

    async def get_by_imdb_id(
        self,
        imdb_id: str,
        media_type: str | None = None,
        season: int | None = None,
        episode: int | None = None,
    ) -> CanonicalMetadata | None:
        from imdbio import get_movie

        item = await self._call(get_movie, imdb_id)
        if not item or not item.title:
            return None
        is_series = item.is_series()
        ep_title = None
        if is_series and season is not None and episode is not None:
            ep_title = await self._episode_title(imdb_id, season, episode)
        return CanonicalMetadata(
            title=item.title,
            year=str(item.year) if item.year else None,
            series_title=item.title if is_series else None,
            episode_title=ep_title,
            provider="imdb",
            provider_id=imdb_id,
        )


TMDB_API_BASE = "https://api.themoviedb.org/3"


class TMDbProvider(_JsonApi):
    NAME = "TMDb"

    @staticmethod
    def _titles(item):
        return [item.get(k) for k in ("title", "name", "original_title", "original_name")]

    @staticmethod
    def _year(item):
        return (item.get("release_date") or item.get("first_air_date") or "")[:4] or None

    async def _request(self, path: str, params: dict | None = None):
        token = str(Config.TMDB_ACCESS_TOKEN or "").strip()
        if not token:
            return None

        params = dict(params or {})
        headers = {"accept": "application/json"}

        if len(token) < 50:
            params["api_key"] = token
        else:
            headers["Authorization"] = f"Bearer {token}"

        return await self._get_json(f"{TMDB_API_BASE}{path}", params, headers)

    async def find_title(
        self,
        title: str,
        year: str | None = None,
        media_type: str | None = None,
    ) -> CanonicalMetadata | None:
        if not str(Config.TMDB_ACCESS_TOKEN or "").strip():
            return None

        endpoint = (
            "/search/movie"
            if media_type == "movie"
            else "/search/tv"
            if media_type in _SERIES_TYPES
            else "/search/multi"
        )
        # No year filter: it is exact, and the scoring allows for one year off.
        params = {"query": title, "include_adult": "false", "language": "en-US"}

        queries = [title]
        if base := _strip_part_one_tail(title):
            queries.append(base)
        item = None
        for query in queries:
            data = await self._request(endpoint, dict(params, query=query))
            item, score = select_best_candidate(
                title,
                [r for r in (data or {}).get("results") or [] if r.get("media_type") != "person"],
                self._titles,
                self._year,
                year,
            )
            if item:
                break
        if not item:
            return None

        disp_title = next(t for t in self._titles(item) if t)

        networks = None
        if item.get("media_type") == "tv" or media_type in _SERIES_TYPES:
            tv_details = await self._request(f"/tv/{item['id']}")
            if tv_details and tv_details.get("networks"):
                nets = [n.get("name") for n in tv_details.get("networks", []) if n.get("name")]
                if nets:
                    networks = nets[0]

        return CanonicalMetadata(
            title=disp_title,
            year=self._year(item),
            series_title=disp_title if media_type in _SERIES_TYPES else None,
            provider="tmdb",
            provider_id=str(item.get("id")),
            ott=networks,
            match=score,
        )

    async def find_episode(
        self,
        series_title: str,
        season: int,
        episode: int,
        year: str | None = None,
    ) -> CanonicalMetadata | None:
        if not str(Config.TMDB_ACCESS_TOKEN or "").strip():
            return None

        data = await self._request(
            "/search/tv",
            {"query": series_title, "include_adult": "false", "language": "en-US"},
        )
        tv_item, score = select_best_candidate(
            series_title, (data or {}).get("results") or [], self._titles, self._year, year
        )
        if not tv_item:
            return None

        tv_id = tv_item["id"]
        ep_data = await self._request(f"/tv/{tv_id}/season/{season}/episode/{episode}")
        return CanonicalMetadata(
            series_title=next(t for t in self._titles(tv_item) if t),
            year=self._year(tv_item),
            episode_title=_real_episode_title((ep_data or {}).get("name")),
            provider="tmdb",
            provider_id=str(tv_id),
            match=score,
        )

    async def get_external_imdb_id(
        self,
        tmdb_id: str,
        media_kind: str | None = None,
        prefer_tv: bool = False,
    ) -> tuple[str | None, str | None]:
        """Resolve TMDb external IMDb ID when TMDB_ACCESS_TOKEN is configured."""
        if not str(Config.TMDB_ACCESS_TOKEN or "").strip():
            return media_kind, None

        kinds = (
            [media_kind]
            if media_kind in ("movie", "tv")
            else (["tv", "movie"] if prefer_tv else ["movie", "tv"])
        )
        for kind in kinds:
            ext_data = await self._request(f"/{kind}/{tmdb_id}/external_ids")
            if ext_data and isinstance(ext_data, dict):
                imdb_val = str(ext_data.get("imdb_id") or "").strip()
                if imdb_val.startswith("tt"):
                    return kind, imdb_val
                if ext_data.get("id") is not None:
                    return kind, None
        return media_kind, None

    async def get_by_id(
        self,
        tmdb_id: str,
        media_kind: str | None = None,
        media_type: str | None = None,
        season: int | None = None,
        episode: int | None = None,
    ) -> CanonicalMetadata | None:
        if not str(Config.TMDB_ACCESS_TOKEN or "").strip():
            return None

        prefer_tv = season is not None or media_type in _SERIES_TYPES
        kinds = (
            [media_kind]
            if media_kind in ("movie", "tv")
            else (["tv", "movie"] if prefer_tv else ["movie", "tv"])
        )

        for kind in kinds:
            data = await self._request(f"/{kind}/{tmdb_id}", {"language": "en-US"})
            if not data or not isinstance(data, dict):
                continue

            disp_title = (
                data.get("name")
                or data.get("title")
                or data.get("original_name")
                or data.get("original_title")
            )
            if not disp_title:
                continue

            rel = data.get("first_air_date") or data.get("release_date") or ""
            disp_year = rel[:4] if len(rel) >= 4 else None
            networks = None
            if kind == "tv" and data.get("networks"):
                nets = [n.get("name") for n in data["networks"] if n.get("name")]
                if nets:
                    networks = nets[0]

            ep_title = None
            if kind == "tv" and season is not None and episode is not None:
                ep_data = await self._request(
                    f"/tv/{tmdb_id}/season/{season}/episode/{episode}",
                    {"language": "en-US"},
                )
                ep_title = _real_episode_title((ep_data or {}).get("name"))

            return CanonicalMetadata(
                title=disp_title,
                year=disp_year,
                series_title=disp_title if kind == "tv" else None,
                episode_title=ep_title,
                provider="tmdb",
                provider_id=str(tmdb_id),
                ott=networks,
            )

        return None

    async def find_by_imdb_id(
        self,
        imdb_id: str,
        media_type: str | None = None,
        season: int | None = None,
        episode: int | None = None,
    ) -> CanonicalMetadata | None:
        if not str(Config.TMDB_ACCESS_TOKEN or "").strip():
            return None

        data = await self._request(
            f"/find/{imdb_id}",
            {"external_source": "imdb_id", "language": "en-US"},
        )
        if not data or not isinstance(data, dict):
            return None

        prefer_tv = season is not None or media_type in _SERIES_TYPES
        tv_results = data.get("tv_results") or []
        movie_results = data.get("movie_results") or []

        if prefer_tv and tv_results:
            return await self.get_by_id(
                str(tv_results[0]["id"]),
                media_kind="tv",
                media_type=media_type,
                season=season,
                episode=episode,
            )
        if not prefer_tv and movie_results:
            return await self.get_by_id(
                str(movie_results[0]["id"]),
                media_kind="movie",
                media_type=media_type,
            )
        if tv_results:
            return await self.get_by_id(
                str(tv_results[0]["id"]),
                media_kind="tv",
                media_type=media_type,
                season=season,
                episode=episode,
            )
        if movie_results:
            return await self.get_by_id(
                str(movie_results[0]["id"]),
                media_kind="movie",
                media_type=media_type,
            )
        return None


class CanonicalMetadataResolver:
    def __init__(self):
        self.kitsu = KitsuProvider()
        self.tmdb = TMDbProvider()
        self.imdb = IMDbProvider()
        self.cinemeta = CinemetaProvider()
        self.tvdb = TVDBProvider(self.cinemeta)
        self.cache: dict[tuple, CanonicalMetadata | None] = {}

    def _get_provider_chain(self, media_type: str | None, is_anime: bool = False) -> list:
        has_tmdb = bool(str(Config.TMDB_ACCESS_TOKEN or "").strip())

        tmdb = [self.tmdb] if has_tmdb else []
        if media_type == "movie":
            return [*tmdb, self.imdb, self.cinemeta]
        # TVDB data comes from Cinemeta, so Cinemeta is not asked again.
        return [*([self.kitsu] if is_anime else []), self.tvdb, *tmdb, self.imdb]

    async def resolve_title(
        self,
        title: str,
        year: str | None = None,
        media_type: str | None = None,
        is_anime: bool = False,
    ) -> CanonicalMetadata | None:
        cache_key = (
            title.strip().lower(),
            str(year or ""),
            str(media_type or ""),
            bool(is_anime),
            "title",
        )
        if cache_key in self.cache:
            return self.cache[cache_key]

        providers = self._get_provider_chain(media_type, is_anime)
        res = None
        for provider in providers:
            cand = await provider.find_title(title, year, media_type)
            if cand and (not res or cand.match > res.match):
                res = cand
            if res and res.match[0] >= 3 and (not year or res.match[1] == 2):
                break
        self._remember(cache_key, res)
        return res

    def _remember(self, key: tuple, value: CanonicalMetadata | None):
        if len(self.cache) >= 200:
            self.cache.clear()
        self.cache[key] = value

    async def resolve_episode(
        self,
        series_title: str,
        season: int,
        episode: int,
        year: str | None = None,
        is_anime: bool = False,
    ) -> CanonicalMetadata | None:
        cache_key = (
            series_title.strip().lower(),
            season,
            episode,
            str(year or ""),
            bool(is_anime),
            "episode",
        )
        if cache_key in self.cache:
            return self.cache[cache_key]

        providers = self._get_provider_chain("single_episode", is_anime)
        res = None
        for provider in providers:
            # Kitsu's year keeps "One Piece" the anime, not the live-action remake.
            cand = await provider.find_episode(
                series_title, season, episode, year or (res.year if res else None)
            )
            if not cand:
                continue
            if not res or cand.match[:2] > res.match[:2]:
                res = cand
            elif _normalize_title(res.series_title) == _normalize_title(cand.series_title):
                # Same show: fill in what the better match did not know.
                res.episode_title = res.episode_title or cand.episode_title
                if res.season is None:
                    res.season, res.episode = cand.season, cand.episode
            if res.episode_title and res.season is not None and res.match[0] >= 3:
                break
        self._remember(cache_key, res)
        return res

    async def resolve_media_id_info(
        self, raw_id: str | None, prefer_tv: bool = False
    ) -> dict | None:
        """Parse an ID override and upgrade TMDb -> IMDb link when TMDB_ACCESS_TOKEN is set."""
        info = parse_media_id_override(raw_id)
        if not info:
            return None

        if info["provider"] == "tmdb" and info["tmdb_id"]:
            resolved_kind, imdb_id = await self.tmdb.get_external_imdb_id(
                info["tmdb_id"],
                media_kind=info.get("media_kind"),
                prefer_tv=prefer_tv,
            )
            if resolved_kind and not info.get("media_kind"):
                info["media_kind"] = resolved_kind
                info["tmdb_url"] = f"https://www.themoviedb.org/{resolved_kind}/{info['tmdb_id']}"
                if not imdb_id:
                    info["url"] = info["tmdb_url"]
            if imdb_id:
                info["imdb_id"] = imdb_id
                info["imdb_url"] = f"https://www.imdb.com/title/{imdb_id}/"
                info["label"] = "IMDB"
                info["url"] = info["imdb_url"]

        return info

    async def resolve_by_id(
        self,
        raw_id: str | None,
        media_type: str | None = None,
        season: int | None = None,
        episode: int | None = None,
    ) -> CanonicalMetadata | None:
        """Resolve canonical metadata directly from an explicit IMDb/TMDb ID or URL."""
        prefer_tv = season is not None or media_type in _SERIES_TYPES
        info = await self.resolve_media_id_info(raw_id, prefer_tv=prefer_tv)
        if not info:
            return None

        cache_key = (
            info.get("imdb_id") or "",
            info.get("tmdb_id") or "",
            info.get("media_kind") or "",
            str(media_type or ""),
            season,
            episode,
            "by_id",
        )
        if cache_key in self.cache:
            return self.cache[cache_key]

        res = None
        imdb_id = info.get("imdb_id")
        tmdb_id = info.get("tmdb_id")
        media_kind = info.get("media_kind")

        if imdb_id:
            tmdb_cand = await self.tmdb.find_by_imdb_id(
                imdb_id, media_type=media_type, season=season, episode=episode
            )
            cinemeta_cand = await self.cinemeta.get_by_imdb_id(
                imdb_id, media_type=media_type, season=season, episode=episode
            )
            res = tmdb_cand or cinemeta_cand
            if res and cinemeta_cand and not res.episode_title:
                res.episode_title = cinemeta_cand.episode_title
            if not res:
                res = await self.imdb.get_by_imdb_id(
                    imdb_id, media_type=media_type, season=season, episode=episode
                )
        elif tmdb_id:
            res = await self.tmdb.get_by_id(
                tmdb_id,
                media_kind=media_kind,
                media_type=media_type,
                season=season,
                episode=episode,
            )

        self._remember(cache_key, res)
        return res
