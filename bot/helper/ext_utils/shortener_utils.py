from base64 import b64encode
from random import choice, random
from asyncio import sleep as asleep, to_thread
from urllib.parse import quote

from cloudscraper import create_scraper
from niquests.packages.urllib3 import disable_warnings

from ... import LOGGER, shortener_dict
from ...core.config_manager import Config


async def short_url(longurl, attempt=0):
    if not shortener_dict and not Config.PROTECTED_API:
        return longurl
    if attempt >= 4:
        return longurl

    request = create_scraper().request

    async def cget(*args, **kwargs):
        # A blocking call: on the event loop it froze the whole bot.
        return await to_thread(request, *args, timeout=20, **kwargs)

    disable_warnings()
    try:
        if Config.PROTECTED_API:
            res = (await cget("GET", Config.PROTECTED_API, params={"url": longurl})).json()
            if res.get("status") == "success":
                return res["url"]
            raise Exception(f"Protected API Error: {res}")

        _shortener, _shortener_api = choice(list(shortener_dict.items()))
        if "shorte.st" in _shortener:
            headers = {"public-api-token": _shortener_api}
            data = {"urlToShorten": quote(longurl)}
            return (await cget(
                "PUT", "https://api.shorte.st/v1/data/url", headers=headers, data=data
            )).json()["shortenedUrl"]
        elif "linkvertise" in _shortener:
            url = quote(b64encode(longurl.encode("utf-8")))
            linkvertise = [
                f"https://link-to.net/{_shortener_api}/{random() * 1000}/dynamic?r={url}",
                f"https://up-to-down.net/{_shortener_api}/{random() * 1000}/dynamic?r={url}",
                f"https://direct-link.net/{_shortener_api}/{random() * 1000}/dynamic?r={url}",
                f"https://file-link.net/{_shortener_api}/{random() * 1000}/dynamic?r={url}",
            ]
            return choice(linkvertise)
        elif "bitly.com" in _shortener:
            headers = {"Authorization": f"Bearer {_shortener_api}"}
            return (await cget(
                "POST",
                "https://api-ssl.bit.ly/v4/shorten",
                json={"long_url": longurl},
                headers=headers,
            )).json()["link"]
        elif "ouo.io" in _shortener:
            return (await cget(
                "GET", f"http://ouo.io/api/{_shortener_api}?s={longurl}"
            )).text
        elif "cutt.ly" in _shortener:
            return (await cget(
                "GET",
                f"http://cutt.ly/api/api.php?key={_shortener_api}&short={longurl}",
            )).json()["url"]["shortLink"]
        else:
            res = (await cget(
                "GET",
                f"https://{_shortener}/api?api={_shortener_api}&url={quote(longurl)}",
            )).json()
            shorted = res["shortenedUrl"]
            if not shorted:
                shrtco_res = (await cget(
                    "GET", f"https://api.shrtco.de/v2/shorten?url={quote(longurl)}"
                )).json()
                shrtco_link = shrtco_res["result"]["full_short_link"]
                res = (await cget(
                    "GET",
                    f"https://{_shortener}/api?api={_shortener_api}&url={shrtco_link}",
                )).json()
                shorted = res["shortenedUrl"]
            if not shorted:
                shorted = longurl
            return shorted
    except Exception as e:
        LOGGER.error(e)
        await asleep(0.8)
        attempt += 1
        return await short_url(longurl, attempt)
