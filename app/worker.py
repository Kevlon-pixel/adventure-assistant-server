"""Фоновые задачи сервера: напоминания о событиях и уборка изображений.

Запускается отдельным процессом — `python -m app.worker`. Веб-сервер при этом занят
только запросами: долгая отправка уведомлений его не тормозит, а его перезапуск не
прерывает рассылку. Экземпляров может быть несколько: от двойной отправки защищает
отметка в базе.
"""

import asyncio
import logging
import signal
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from app.core.config import get_settings
from app.core.db import dispose_engine, get_sessionmaker
from app.services.push import FcmSender
from app.services.reminders import send_due_reminders
from app.services.storage import remove_orphan_media

log = logging.getLogger("planner.worker")


async def _repeat(name: str, period_s: float, job: Callable[[], Awaitable[None]]) -> None:
    """Выполняет задачу раз в период. Сбой одного прохода цикл не останавливает."""
    while True:
        try:
            await job()
        except Exception:
            log.exception("%s failed", name)
        await asyncio.sleep(period_s)


async def run() -> None:
    settings = get_settings()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    async def cleanup_media() -> None:
        async with get_sessionmaker()() as session:
            await remove_orphan_media(
                session, datetime.now(UTC), timedelta(hours=settings.media_orphan_grace_h)
            )

    jobs = [_repeat("media cleanup", settings.media_cleanup_interval_h * 3600, cleanup_media)]

    http: httpx.AsyncClient | None = None
    credentials = Path(settings.firebase_credentials_file) if settings.firebase_credentials_file else None
    if credentials is not None and credentials.is_file():
        http = httpx.AsyncClient(timeout=10)
        sender = FcmSender.from_file(credentials, http)
        lead = timedelta(minutes=settings.reminder_lead_min)

        async def remind() -> None:
            async with get_sessionmaker()() as session:
                sent = await send_due_reminders(session, sender, datetime.now(UTC), lead)
            if sent:
                log.info("reminders sent: %d", sent)

        jobs.append(_repeat("reminder check", settings.reminder_poll_s, remind))
        log.info("push reminders enabled")
    else:
        # Без ключа Firebase процесс всё равно нужен: уборка изображений от него не зависит.
        log.info("push reminders disabled: no firebase credentials")

    tasks = [asyncio.create_task(job) for job in jobs]
    await stop.wait()
    for task in tasks:
        task.cancel()
    for task in tasks:
        with suppress(asyncio.CancelledError):
            await task
    if http is not None:
        await http.aclose()
    await dispose_engine()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s:     %(name)s - %(message)s")
    asyncio.run(run())
