import asyncio
import time

import httpx
import pytest

from app.core.config import Settings
from app.core.db import get_sessionmaker
from app.core.types import SourceFailure
from app.services.pacing import DatabasePacer, LocalPacer, SourceError
from tests.open_sources import MIRROR, OVERPASS, Web, osm


async def test_next_overpass_server_is_tried_when_the_first_fails():
    web = Web()
    web.elements = [osm(1, "Музей", 41.7, 44.8)]
    web.fail[OVERPASS] = httpx.Response(504)
    found = await web.sources().overpass("node(around:1000,41.7,44.8);out;")
    assert [e["id"] for e in found] == [1]
    assert web.hosts == [OVERPASS, MIRROR]


@pytest.mark.parametrize(
    ("answer", "failure"),
    [
        (httpx.Response(504), SourceFailure.timeout),
        (httpx.ReadTimeout("slow"), SourceFailure.timeout),
        (httpx.Response(429), SourceFailure.rate_limited),
        (httpx.Response(503), SourceFailure.source_unavailable),
        (httpx.ConnectError("down"), SourceFailure.source_unavailable),
        (httpx.Response(200, text="<html>busy</html>"), SourceFailure.source_unavailable),
        # Прерванный запрос приходит с кодом 200 и неполным списком объектов.
        (
            httpx.Response(200, json={"elements": [], "remark": "runtime error: Query timed out in ..."}),
            SourceFailure.timeout,
        ),
    ],
)
async def test_overpass_failures_are_explained(answer, failure):
    web = Web()
    web.fail = {OVERPASS: answer, MIRROR: answer}
    with pytest.raises(SourceError) as error:
        await web.sources().overpass("node(around:1000,41.7,44.8);out;")
    assert error.value.failure is failure


async def test_wikimedia_is_retried_after_the_requested_pause():
    web = Web()
    web.fail["wikipedia.test"] = httpx.Response(429, headers={"Retry-After": "7"})
    with pytest.raises(SourceError) as error:
        await web.sources().wikipedia_intros(["Нарикала"])
    assert (error.value.failure, error.value.retry_after_s) == (SourceFailure.rate_limited, 7)
    assert web.hosts == ["wikipedia.test"] * 3
    assert web.pacer.holds == [("wikimedia", 7)] * 3


async def test_error_inside_a_successful_answer_is_a_failure():
    web = Web()
    web.fail["wikidata.test"] = httpx.Response(200, json={"error": {"code": "maxlag"}})
    with pytest.raises(SourceError):
        await web.sources().wikidata_entities(["Q1"])


async def test_contact_goes_to_the_user_agent_and_allows_a_faster_pace():
    web = Web()
    await web.sources().wikipedia_intros(["Нарикала"])
    await web.sources(source_contact="https://example.org").wikipedia_intros(["Нарикала"])
    assert "example.org" not in web.requests[0].headers["user-agent"]
    assert web.requests[1].headers["user-agent"].endswith("(https://example.org)")
    # Без контакта — 10 запросов в минуту, с ним — 200.
    assert [interval for _, interval in web.pacer.waits] == [6, 0.3]


def test_default_pace_stays_within_the_daily_limit_of_overpass():
    assert 24 * 3600 / Settings().overpass_interval_s < 10_000


@pytest.mark.parametrize("make", [LocalPacer, lambda: DatabasePacer(get_sessionmaker())])
async def test_requests_to_one_source_are_spaced(make):
    pacer = make()
    started = time.monotonic()
    moments = []

    async def request(source: str) -> None:
        await pacer.wait(source, 0.2)
        moments.append((source, time.monotonic() - started))

    await asyncio.gather(*(request("a") for _ in range(3)), request("b"))
    a = sorted(moment for source, moment in moments if source == "a")
    assert a[1] - a[0] > 0.15 and a[2] - a[1] > 0.15
    # Другой источник чужой очереди не ждёт.
    assert next(moment for source, moment in moments if source == "b") < 0.15


async def test_long_pause_is_visible_to_every_process():
    first, second = DatabasePacer(get_sessionmaker()), DatabasePacer(get_sessionmaker())
    await first.hold("overpass", 600)
    # Ждать десять минут, занимая загрузку, незачем: область вернётся в очередь.
    with pytest.raises(SourceError) as error:
        await second.wait("overpass", 1)
    assert error.value.failure is SourceFailure.rate_limited
    assert 590 < error.value.retry_after_s <= 600
