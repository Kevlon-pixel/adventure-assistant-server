"""Запросы к открытым источникам: Overpass, Wikidata, русская Википедия.

Ответы разбираются, но правил каталога здесь нет — они в `catalog_rules.py` и
`catalog_build.py`. Любой сбой превращается в `SourceError` с причиной.
"""

import asyncio
import logging
from collections import Counter
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.core.config import Settings
from app.core.types import SourceFailure
from app.services.catalog_rules import strip_disambiguation
from app.services.pacing import Pacer, SourceError

log = logging.getLogger("planner.sources")

# Wikidata, служба её запросов и Википедия — один владелец и общий предел.
WIKIMEDIA = "wikimedia"
WIKIMEDIA_ATTEMPTS = 3
# Пауза после отказа «слишком много запросов», если источник не назвал свою.
DEFAULT_HOLD_S = 30.0


def user_agent(settings: Settings) -> str:
    contact = f" ({settings.source_contact})" if settings.source_contact else ""
    return f"travel-planner-catalog-import/0.2{contact}"


def box_filter(bbox: tuple[float, float, float, float], country: str) -> str:
    """Условие запроса к Wikidata: объекты страны в прямоугольнике (запад, юг, восток, север)."""
    west, south, east, north = bbox
    return f"""
      SERVICE wikibase:box {{
        ?item wdt:P625 ?coord .
        bd:serviceParam wikibase:cornerSouthWest "Point({west} {south})"^^geo:wktLiteral .
        bd:serviceParam wikibase:cornerNorthEast "Point({east} {north})"^^geo:wktLiteral .
      }}
      ?item wdt:P17 wd:{country} ."""


def circle_filter(lat: float, lon: float, radius_km: float) -> str:
    """Условие запроса к Wikidata: объекты в круге."""
    return f"""
      SERVICE wikibase:around {{
        ?item wdt:P625 ?coord .
        bd:serviceParam wikibase:center "Point({lon} {lat})"^^geo:wktLiteral .
        bd:serviceParam wikibase:radius "{radius_km}" .
      }}"""


def _item_ids(claims: list[dict]) -> set[str]:
    """Записи Wikidata, на которые ссылается свойство."""
    values = [claim.get("mainsnak", {}).get("datavalue", {}).get("value") for claim in claims]
    return {value["id"] for value in values if isinstance(value, dict) and "id" in value}


class Sources:
    def __init__(self, http: httpx.AsyncClient, settings: Settings, pacer: Pacer) -> None:
        self._http = http
        self._settings = settings
        self._pacer = pacer
        rate = (
            settings.wikimedia_rate_per_min
            if settings.source_contact
            else settings.wikimedia_anonymous_rate_per_min
        )
        self._wikimedia_interval_s = 60 / rate
        # Сколько запросов отправлено каждому источнику.
        self.requests: Counter[str] = Counter()

    async def overpass(self, query: str) -> list[dict]:
        """Объекты OpenStreetMap. Серверы пробуются по очереди."""
        settings = self._settings
        error: SourceError | None = None
        for url in settings.overpass_urls:
            source = urlsplit(url).netloc
            try:
                data = await self._send(
                    source,
                    settings.overpass_interval_s,
                    # Сервер сам прерывает запрос по сроку из текста запроса; запас — на ответ.
                    settings.overpass_timeout_s + 15,
                    "POST",
                    url,
                    data={"data": f"[out:json][timeout:{settings.overpass_timeout_s}];{query}"},
                )
                # Прерванный запрос приходит как успешный, но с неполным списком объектов.
                if remark := data.get("remark"):
                    failure = (
                        SourceFailure.timeout if "timed out" in remark else SourceFailure.source_unavailable
                    )
                    raise SourceError(failure, f"{source}: {remark}")
                if not isinstance(data.get("elements"), list):
                    raise SourceError(SourceFailure.source_unavailable, f"{source}: no elements in response")
                return data["elements"]
            except SourceError as exc:
                log.warning("overpass request failed: %s", exc)
                error = exc
        raise error or SourceError(SourceFailure.source_unavailable, "no overpass servers configured")

    async def wikidata_region(self, where: str) -> list[dict]:
        """Объекты Wikidata в регионе, о которых есть статья в русской Википедии."""
        query = f"""
        SELECT ?item ?lat ?lon ?title ?links (SAMPLE(?enLabel) AS ?en)
          (GROUP_CONCAT(DISTINCT ?class; separator=",") AS ?classes) WHERE {{{where}
          ?item wdt:P31 ?class ; wikibase:sitelinks ?links .
          ?article schema:about ?item ; schema:isPartOf <https://ru.wikipedia.org/> ; schema:name ?title .
          OPTIONAL {{ ?item rdfs:label ?enLabel . FILTER(LANG(?enLabel) = "en") }}
          BIND(geof:latitude(?coord) AS ?lat) BIND(geof:longitude(?coord) AS ?lon)
        }} GROUP BY ?item ?lat ?lon ?title ?links
        """
        data = await self._wikimedia(
            self._settings.wikidata_sparql_url,
            {"query": query, "format": "json"},
            self._settings.wikidata_timeout_s + 5,
        )
        items: dict[str, dict] = {}
        for row in data["results"]["bindings"]:
            entity_id = row["item"]["value"].rsplit("/", 1)[1]
            # У объекта бывает несколько координат — берём первую.
            if entity_id in items:
                continue
            title = row["title"]["value"]
            name = strip_disambiguation(title)
            items[entity_id] = {
                "id": entity_id,
                "lat": float(row["lat"]["value"]),
                "lon": float(row["lon"]["value"]),
                "title": title,
                "name": name,
                "name_en": row.get("en", {}).get("value"),
                "sitelinks": int(row["links"]["value"]),
                "classes": {uri.rsplit("/", 1)[1] for uri in row["classes"]["value"].split(",")},
            }
        return sorted(items.values(), key=lambda item: item["id"])

    async def wikidata_entities(self, ids: list[str]) -> dict[str, dict]:
        """Для каждого объекта Wikidata: число разделов Википедии, фото, описание, русские
        название и статья, классы, состояние и названия заполненных свойств."""
        result: dict[str, dict] = {}
        for start in range(0, len(ids), 50):
            batch = ids[start : start + 50]
            data = await self._wikimedia(
                self._settings.wikidata_url,
                {
                    "action": "wbgetentities",
                    "ids": "|".join(batch),
                    "props": "sitelinks|claims|descriptions|labels",
                    "languages": "ru",
                    "format": "json",
                },
                self._settings.wikidata_timeout_s,
            )
            for entity_id, entity in data.get("entities", {}).items():
                claims = {
                    name: [claim for claim in values if claim.get("rank") != "deprecated"]
                    for name, values in entity.get("claims", {}).items()
                }
                sitelinks = entity.get("sitelinks", {})
                wikipedias = [
                    key
                    for key in sitelinks
                    if key.endswith("wiki") and key not in ("commonswiki", "specieswiki")
                ]
                image = None
                for claim in claims.get("P18", []):
                    value = claim.get("mainsnak", {}).get("datavalue", {}).get("value")
                    if isinstance(value, str):
                        image = value
                        break
                result[entity_id] = {
                    "sitelinks": len(wikipedias),
                    "image": image,
                    "description": entity.get("descriptions", {}).get("ru", {}).get("value"),
                    "label": entity.get("labels", {}).get("ru", {}).get("value"),
                    "ruwiki": sitelinks.get("ruwiki", {}).get("title"),
                    "classes": _item_ids(claims.get("P31", [])),
                    "states": _item_ids(claims.get("P5816", [])),
                    "properties": {name for name, values in claims.items() if values},
                }
        return result

    async def wikipedia_intros(self, titles: list[str]) -> dict[str, str]:
        """Вступления статей русской Википедии простым текстом."""
        result: dict[str, str] = {}
        for start in range(0, len(titles), 20):
            batch = titles[start : start + 20]
            data = await self._wikimedia(
                self._settings.wikipedia_url,
                {
                    "action": "query",
                    "prop": "extracts",
                    "exintro": 1,
                    "explaintext": 1,
                    "exlimit": 20,
                    "redirects": 1,
                    "titles": "|".join(batch),
                    "format": "json",
                },
                self._settings.wikipedia_timeout_s,
            )
            query = data.get("query", {})
            # API возвращает нормализованные заголовки; восстанавливаем соответствие исходным.
            aliases = {
                item["to"]: item["from"] for item in query.get("normalized", []) + query.get("redirects", [])
            }
            for page in query.get("pages", {}).values():
                extract = (page.get("extract") or "").strip()
                if not extract:
                    continue
                title = page["title"]
                result[title] = extract
                while title in aliases:
                    title = aliases.pop(title)
                    result[title] = extract
        return result

    async def _wikimedia(self, url: str, params: dict, timeout_s: float) -> dict:
        """Запрос к Викимедиа с повтором. Паузу после отказа выдерживает очередь источника."""
        for attempt in range(1, WIKIMEDIA_ATTEMPTS + 1):
            try:
                data = await self._send(
                    WIKIMEDIA, self._wikimedia_interval_s, timeout_s, "GET", url, params=params
                )
                # Свои ошибки API присылает с кодом 200.
                if error := data.get("error"):
                    raise SourceError(SourceFailure.source_unavailable, f"{url}: {error.get('code')}")
                return data
            except SourceError as exc:
                if attempt == WIKIMEDIA_ATTEMPTS:
                    raise
                log.warning("wikimedia request failed, retrying: %s", exc)
        raise AssertionError("unreachable")

    async def _send(
        self, source: str, interval_s: float, timeout_s: float, method: str, url: str, **kwargs: Any
    ) -> dict:
        await self._pacer.wait(source, interval_s)
        self.requests[source] += 1
        try:
            # Срок httpx отсчитывается от каждой порции ответа, а нужен общий.
            async with asyncio.timeout(timeout_s):
                response = await self._http.request(method, url, timeout=timeout_s, **kwargs)
        except (TimeoutError, httpx.TimeoutException):
            raise SourceError(SourceFailure.timeout, f"{source}: no answer in {timeout_s:.0f}s") from None
        except httpx.HTTPError as exc:
            raise SourceError(SourceFailure.source_unavailable, f"{source}: {exc!r}") from exc

        if response.status_code in (429, 503):
            header = response.headers.get("retry-after", "")
            delay_s = float(header) if header.isdigit() else DEFAULT_HOLD_S
            await self._pacer.hold(source, delay_s)
            limited = response.status_code == 429
            failure = SourceFailure.rate_limited if limited else SourceFailure.source_unavailable
            raise SourceError(failure, f"{source}: HTTP {response.status_code}", delay_s)
        if response.status_code == 504:
            raise SourceError(SourceFailure.timeout, f"{source}: HTTP 504")
        if response.status_code != 200:
            raise SourceError(SourceFailure.source_unavailable, f"{source}: HTTP {response.status_code}")
        try:
            data = response.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise SourceError(SourceFailure.source_unavailable, f"{source}: response is not a JSON object")
        return data
