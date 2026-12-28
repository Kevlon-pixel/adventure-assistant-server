"""Ошибки базы попадают в журнал, поэтому значений из запросов в них быть не должно."""

import traceback

import pytest
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError

from app.core.db import get_sessionmaker

# Отдельно от запроса: трассировка показывает строки исходного кода.
SECRET = "secret-device-token"


async def test_error_shows_statement_without_values():
    async with get_sessionmaker()() as session:
        with pytest.raises(ProgrammingError) as caught:
            await session.execute(text("DELETE FROM missing_table WHERE token = :token"), {"token": SECRET})

    logged = "".join(traceback.format_exception(caught.value))
    assert 'relation "missing_table" does not exist' in logged
    assert "DELETE FROM missing_table" in logged
    assert SECRET not in logged
