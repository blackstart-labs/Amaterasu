from asyncio import Lock, sleep

from ... import LOGGER
from ...core.config_manager import Config
from .http_client import get_client
from .smart_autorename_providers import TMDbProvider, select_best_candidate

TMDB_SEARCH_URL = "https://api.themoviedb.org/3/search/multi"
TMDB_IMAGE_URL = "https://image.tmdb.org/t/p/original"

_poster_cache = {}
_tmdb_lock = Lock()


def _pick_image(images, as_doc):
    backdrops = images.get("backdrops", [])
    posters = images.get("posters", [])
    en_backdrops = [i for i in backdrops if i.get("iso_639_1") == "en"]
    no_lang_backdrops = [i for i in backdrops if i.get("iso_639_1") is None]
    en_posters = [i for i in posters if i.get("iso_639_1") == "en"]
    no_lang_posters = [i for i in posters if i.get("iso_639_1") is None]

    if as_doc:
        order = [en_posters, no_lang_posters, posters, en_backdrops, no_lang_backdrops]
    else:
        order = [en_backdrops, no_lang_backdrops, backdrops, en_posters, posters]

    for group in order:
        if group:
            return group[0]["file_path"]
    return None


def _tmdb_token():
    return str(Config.TMDB_ACCESS_TOKEN or "").strip()


async def get_tmdb_poster_link(title, year=None, as_doc=False, kind=None):
    """Poster URL, "" when TMDb has no match, None when the lookup failed."""
    token = _tmdb_token()
    if not token:
        return None

    headers = {"accept": "application/json"}
    params = {
        "query": title,
        "include_adult": "false",
        "language": "en-US",
        "page": "1",
    }
    if len(token) < 50:
        params["api_key"] = token
    else:
        headers["Authorization"] = f"Bearer {token}"

    for attempt in range(3):
        try:
            client = await get_client()
            resp = await client.get(timeout=15, url=TMDB_SEARCH_URL, params=params, headers=headers)
            if resp.status_code == 401:
                LOGGER.warning("TMDb authentication failed, check TMDB_ACCESS_TOKEN")
                return None
            if resp.status_code == 429 or resp.status_code >= 500:
                await sleep(2)
                continue
            if resp.status_code != 200:
                LOGGER.warning(f"TMDb returned {resp.status_code} for '{title}'")
                return None

            results = [
                r
                for r in resp.json().get("results", [])
                if r.get("media_type") != "person" and (not kind or r.get("media_type") == kind)
            ]
            first, _ = select_best_candidate(
                title, results, TMDbProvider._titles, TMDbProvider._year, year
            )
            if not first:
                LOGGER.info(f"No TMDb results for '{title}'")
                return ""

            media_type = first.get("media_type", "movie")

            img_params = {"include_image_language": "en,null"}
            if len(token) < 50:
                img_params["api_key"] = token
            img_resp = await client.get(
                timeout=15,
                url=f"https://api.themoviedb.org/3/{media_type}/{first['id']}/images",
                params=img_params,
                headers=headers,
            )
            if img_resp.status_code == 200:
                path = _pick_image(img_resp.json(), as_doc)
                if path:
                    return f"{TMDB_IMAGE_URL}{path}"

            backdrop = first.get("backdrop_path")
            poster = first.get("poster_path")
            fallback = (poster or backdrop) if as_doc else (backdrop or poster)
            if fallback:
                return f"{TMDB_IMAGE_URL}{fallback}"
            return ""
        except Exception as e:
            LOGGER.warning(f"TMDb request failed ({attempt + 1}/3): {e}")
            await sleep(1)
    return None


async def get_auto_thumbnail(filename, as_doc=False):
    from .media_utils import download_image_thumb
    from .smart_autorename import SmartMediaType, parse_smart_filename

    if not _tmdb_token():
        return None

    ctx = parse_smart_filename(filename)
    if not ctx.title:
        return None
    kind = None
    if ctx.season is not None:
        kind = "tv"
    elif ctx.media_type == SmartMediaType.MOVIE and ctx.year:
        kind = "movie"

    key = (ctx.title, ctx.year, as_doc, kind)
    async with _tmdb_lock:
        poster_url = _poster_cache.get(key)
        if poster_url is None:
            poster_url = await get_tmdb_poster_link(ctx.title, ctx.year, as_doc, kind)
            if poster_url is None:
                return None
            if len(_poster_cache) > 200:
                _poster_cache.clear()
            _poster_cache[key] = poster_url
            if poster_url:
                LOGGER.info(f"Auto thumbnail for '{ctx.title}': {poster_url}")
    if not poster_url:
        return None

    return await download_image_thumb(poster_url) or None
