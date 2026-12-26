"""Подставные Overpass, Wikidata и Википедия: отвечают по сохранённым данным, без сети."""

import json
import re
from pathlib import Path

import httpx

from app.core.config import Settings
from app.services.area_loader import AreaLoader
from app.services.geo import haversine_m
from app.services.sources import Sources, user_agent

SAMPLE = Path(__file__).parent / "data" / "tbilisi.json"
OVERPASS, MIRROR = "overpass.test", "mirror.test"


class NoPause:
    """Темп без пауз: запоминает, кого просили подождать и сколько."""

    def __init__(self) -> None:
        self.waits: list[tuple[str, float]] = []
        self.holds: list[tuple[str, float]] = []

    async def wait(self, source: str, interval_s: float) -> None:
        self.waits.append((source, interval_s))

    async def hold(self, source: str, delay_s: float) -> None:
        self.holds.append((source, delay_s))


def osm(id: int, name: str, lat: float, lon: float, type: str = "node", **tags) -> dict:
    """Объект в том виде, в каком его присылает Overpass; по умолчанию — музей."""
    if not tags:
        tags = {"tourism": "museum"}
    point = {"lat": lat, "lon": lon}
    position = point if type == "node" else {"center": point}
    return {"type": type, "id": id, **position, "tags": {"name": name, **tags}}


def region_row(id: str, title: str, lat: float, lon: float, links: int, *classes: str) -> dict:
    values = {
        "item": f"http://www.wikidata.org/entity/{id}",
        "lat": str(lat),
        "lon": str(lon),
        "title": title,
        "links": str(links),
        "classes": ",".join(f"http://www.wikidata.org/entity/{c}" for c in classes),
    }
    return {key: {"type": "literal", "value": value} for key, value in values.items()}


class Web:
    """Источники. `fail[узел]` — чем ответить вместо данных: ответ, исключение или действие."""

    def __init__(self) -> None:
        self.elements: list[dict] = []
        self.region: list[dict] = []
        self.entities: dict[str, dict] = {}
        self.intros: dict[str, str] = {}
        self.fail: dict[str, httpx.Response | Exception] = {}
        self.requests: list[httpx.Request] = []
        self.pacer = NoPause()

    def load_sample(self) -> None:
        sample = json.loads(SAMPLE.read_text(encoding="utf-8"))
        self.elements, self.region = sample["elements"], sample["region"]
        self.entities, self.intros = sample["entities"], sample["intros"]

    @property
    def hosts(self) -> list[str]:
        return [request.url.host for request in self.requests]

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        host = request.url.host
        failure = self.fail.get(host)
        if isinstance(failure, Exception):
            raise failure
        if failure is not None:
            return failure
        params = request.url.params
        if host in (OVERPASS, MIRROR):
            return httpx.Response(200, json={"elements": self._inside(request)})
        if host == "sparql.test":
            return httpx.Response(200, json={"results": {"bindings": self.region}})
        if host == "wikidata.test":
            ids = params["ids"].split("|")
            found = {id: self.entities.get(id, {"missing": ""}) for id in ids}
            return httpx.Response(200, json={"entities": found})
        titles = params["titles"].split("|")
        pages = {str(n): {"title": t, "extract": self.intros.get(t, "")} for n, t in enumerate(titles)}
        return httpx.Response(200, json={"query": {"pages": pages}})

    def _inside(self, request: httpx.Request) -> list[dict]:
        """Объекты в круге запроса: соседние области видят каждая своё."""
        query = httpx.QueryParams(request.content.decode())["data"]
        radius, lat, lon = map(float, re.search(r"around:(\d+),([-\d.]+),([-\d.]+)", query).groups())
        result = []
        for element in self.elements:
            point = element.get("center", element)
            if haversine_m(lat, lon, point["lat"], point["lon"]) <= radius:
                result.append(element)
        return result

    def settings(self, **extra) -> Settings:
        values = {
            "overpass_urls": [f"https://{OVERPASS}/api", f"https://{MIRROR}/api"],
            "wikidata_url": "https://wikidata.test/api",
            "wikidata_sparql_url": "https://sparql.test/sparql",
            "wikipedia_url": "https://wikipedia.test/api",
            # Радиус в тестах растёт, только когда проверяется именно это.
            "area_min_places": 0,
        }
        return Settings(**values | extra)

    def sources(self, **extra) -> Sources:
        settings = self.settings(**extra)
        http = httpx.AsyncClient(
            transport=httpx.MockTransport(self.handle), headers={"User-Agent": user_agent(settings)}
        )
        return Sources(http, settings, self.pacer)

    def loader(self, sessions, **extra) -> AreaLoader:
        return AreaLoader(sessions, self.sources(**extra), self.settings(**extra))
