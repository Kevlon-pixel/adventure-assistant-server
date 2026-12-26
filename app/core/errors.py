"""Ошибки предметной области.

Сервисы не знают про HTTP: они сообщают, что именно пошло не так, а в код ответа
ошибку превращает один обработчик в `app.main`. Текст ошибки уходит клиенту как есть.
"""


class DomainError(Exception):
    """Запрос нельзя выполнить по причине, понятной клиенту."""


class NotFoundError(DomainError):
    """Объекта нет — либо его нельзя показывать этому пользователю."""


class ConflictError(DomainError):
    """Действие противоречит текущему состоянию данных."""


class InvalidError(DomainError):
    """Запрос составлен верно, но ссылается на то, чего нет."""


class LimitedError(DomainError):
    """Запрос верен, но выполнить его можно только позже."""

    def __init__(self, message: str, retry_after_s: int) -> None:
        super().__init__(message)
        self.retry_after_s = retry_after_s


class TooManyRequestsError(LimitedError):
    """Один клиент просит слишком многого."""


class OverloadedError(LimitedError):
    """Сервер занят запросами всех клиентов."""
