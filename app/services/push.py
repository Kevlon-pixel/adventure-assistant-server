"""Отправка push-уведомлений через Firebase Cloud Messaging (HTTP v1)."""

import enum
import json
import logging
import time
from pathlib import Path
from typing import Protocol

import httpx
import jwt

log = logging.getLogger("planner.push")

FCM_SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
FCM_SEND_URL = "https://fcm.googleapis.com/v1/projects/{project_id}/messages:send"
# Токен доступа обновляется за минуту до истечения, чтобы запрос не ушёл с просроченным.
TOKEN_REFRESH_MARGIN_S = 60


class SendResult(enum.Enum):
    sent = "sent"
    # Токен устройства больше не действует: приложение удалено или токен сменился.
    unregistered = "unregistered"
    # Временный сбой: стоит попробовать позже.
    failed = "failed"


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

    async def send(self, token: str, data: dict[str, str], ttl_s: int) -> SendResult:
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
            return SendResult.sent
        # 404 — токен снят с регистрации, 400 — токен не является токеном этого проекта.
        if response.status_code in (400, 404):
            log.info("fcm rejected device token: %s", response.status_code)
            return SendResult.unregistered
        if response.status_code == 401:
            # Токен доступа отозван раньше срока — при следующей отправке запросим новый.
            self._access_token = None
        log.warning("fcm send failed: %s %s", response.status_code, response.text[:200])
        return SendResult.failed
