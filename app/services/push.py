"""Отправка push-уведомлений через Firebase Cloud Messaging (HTTP v1)."""

import enum
import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import httpx
import jwt

log = logging.getLogger("planner.push")

FCM_SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
FCM_SEND_URL = "https://fcm.googleapis.com/v1/projects/{project_id}/messages:send"
# Токен доступа обновляется за минуту до истечения, чтобы запрос не ушёл с просроченным.
TOKEN_REFRESH_MARGIN_S = 60
# Пауза после ответа, которого Firebase не объяснил: каждая следующая вдвое длиннее.
MIN_PAUSE_S = 60
MAX_PAUSE_S = 1800
# Столько разных устройств подряд получили такой ответ — значит, дело не в них, а в самом
# Firebase, проекте или сети.
COMMON_FAILURE_DEVICES = 3


class SendResult(enum.Enum):
    sent = "sent"
    # Токен устройства больше не действует: приложение удалено или токен сменился.
    unregistered = "unregistered"
    # Сообщение составлено неверно: повторять его незачем, устройство ни при чём.
    rejected = "rejected"
    # Временный сбой: стоит попробовать позже.
    failed = "failed"


@dataclass
class _Pause:
    """Пауза после необъяснённого отказа — одного устройства или общая."""

    started_at: float = 0.0
    length_s: int = 0

    def holds(self, now: float, ttl_s: int) -> bool:
        """Рано ли пробовать снова, если до начала события осталось `ttl_s`. Пауза занимает не больше
        половины времени от отказа до начала события, поэтому до него будет ещё попытка. Минута
        вычитается, потому что следующая проверка — только через неё."""
        elapsed = now - self.started_at
        return elapsed < min(self.length_s, max(ttl_s - MIN_PAUSE_S, MIN_PAUSE_S))

    def extend(self, asked_at: float) -> None:
        """Одновременные отказы считаются за один: запрос, отправленный до начала паузы, её не
        удлиняет."""
        if self.started_at < asked_at:
            self.started_at = time.time()
            self.length_s = min(max(self.length_s * 2, MIN_PAUSE_S), MAX_PAUSE_S)


def _refusal(response: httpx.Response) -> SendResult | None:
    """Что именно не принял Firebase: токен устройства или само сообщение. None — ответ об этом
    не говорит: нет такого проекта, ответил прокси."""
    if response.status_code not in (400, 404):
        return None
    try:
        error = response.json()["error"]
        details = error.get("details", [])
        violations = [v for d in details for v in d.get("fieldViolations", [])]
        # Код у неверного токена и у неверного сообщения один — INVALID_ARGUMENT, различаются
        # только поле и пояснение.
        if (
            any(d.get("errorCode") == "UNREGISTERED" for d in details)
            or any(v.get("field") == "message.token" for v in violations)
            or "registration token" in error.get("message", "").lower()
        ):
            return SendResult.unregistered
        return SendResult.rejected if error.get("status") == "INVALID_ARGUMENT" else None
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


class PushSender(Protocol):
    async def send(self, token: str, data: dict[str, str], ttl_s: int) -> SendResult: ...


class FcmSender:
    """Клиент FCM. Авторизуется ключом сервисного аккаунта: подписывает им запрос
    на короткоживущий токен доступа и держит этот токен до истечения."""

    def __init__(self, credentials: dict, http: httpx.AsyncClient) -> None:
        self._credentials = credentials
        self._http = http
        self._access_token: str | None = None
        self._expires_at = 0.0
        self._common_pause = _Pause()
        self._device_pauses: dict[str, _Pause] = {}
        # Устройства, получившие необъяснённый отказ с последнего внятного ответа Firebase.
        self._refused: set[str] = set()

    @classmethod
    def from_file(cls, path: Path, http: httpx.AsyncClient) -> "FcmSender":
        return cls(json.loads(path.read_text(encoding="utf-8")), http)

    async def _token(self) -> str:
        now = time.time()
        if self._access_token is not None and now < self._expires_at - TOKEN_REFRESH_MARGIN_S:
            return self._access_token
        assertion = jwt.encode(
            {
                "iss": self._credentials["client_email"],
                "scope": FCM_SCOPE,
                "aud": self._credentials["token_uri"],
                "iat": int(now),
                "exp": int(now) + 3600,
            },
            self._credentials["private_key"],
            algorithm="RS256",
        )
        response = await self._http.post(
            self._credentials["token_uri"],
            data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion},
        )
        response.raise_for_status()
        payload = response.json()
        self._access_token = payload["access_token"]
        self._expires_at = now + payload.get("expires_in", 3600)
        return self._access_token

    def _answered(self, token: str) -> None:
        """Firebase ответил внятно: общего сбоя нет, и это устройство ждать больше не должно."""
        self._refused.clear()
        self._common_pause = _Pause()
        self._device_pauses.pop(token, None)

    def _pause(self, token: str, asked_at: float) -> None:
        """Откладывает отправки: запросы каждую минуту причину отказа не устранят."""
        self._refused.add(token)
        if len(self._refused) < COMMON_FAILURE_DEVICES:
            self._device_pauses.setdefault(token, _Pause()).extend(asked_at)
        else:
            # Устройства ни при чём: после сбоя их ничто не должно задерживать.
            self._device_pauses.clear()
            self._common_pause.extend(asked_at)

    async def send(self, token: str, data: dict[str, str], ttl_s: int) -> SendResult:
        now = time.time()
        pauses = (self._common_pause, self._device_pauses.get(token))
        if any(pause is not None and pause.holds(now, ttl_s) for pause in pauses):
            return SendResult.failed
        # Сообщение состоит только из данных: уведомление из них собирает само приложение.
        # Так оно выглядит одинаково, открыто приложение или нет.
        message = {
            "token": token,
            "data": data,
            # Высокий приоритет будит спящее устройство; срок жизни не даёт напоминанию
            # прийти после начала события, если телефон долго был без сети.
            "android": {"priority": "HIGH", "ttl": f"{max(ttl_s, 0)}s"},
        }
        try:
            response = await self._http.post(
                FCM_SEND_URL.format(project_id=self._credentials["project_id"]),
                headers={"Authorization": f"Bearer {await self._token()}"},
                json={"message": message},
            )
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            log.warning("fcm request failed: %s", exc)
            return SendResult.failed
        if response.status_code == 200:
            self._answered(token)
            return SendResult.sent
        refusal = _refusal(response)
        if refusal is not None:
            self._answered(token)
        if refusal is SendResult.unregistered:
            log.info("fcm rejected device token: %s", response.status_code)
            return refusal
        if refusal is SendResult.rejected:
            log.error("fcm rejected message: %s", response.text[:500])
            return refusal
        if response.status_code in (400, 404):
            self._pause(token, now)
        if response.status_code == 401:
            # Токен доступа отозван раньше срока — при следующей отправке запросим новый.
            self._access_token = None
        log.warning("fcm send failed: %s %s", response.status_code, response.text[:200])
        return SendResult.failed
