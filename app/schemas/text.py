"""Текст, который можно сохранить в базе, — общий тип полей для всех схем."""

from typing import Annotated

from pydantic import AfterValidator


def _storable_text(value: str) -> str:
    # PostgreSQL не хранит нулевой символ ни в text, ни в jsonb.
    if "\0" in value:
        raise ValueError("must not contain NUL characters")
    # Половина суррогатной пары, например от обрезанного эмодзи, не кодируется в UTF-8.
    try:
        value.encode()
    except UnicodeEncodeError:
        raise ValueError("must be valid Unicode text") from None
    return value


Text = Annotated[str, AfterValidator(_storable_text)]
