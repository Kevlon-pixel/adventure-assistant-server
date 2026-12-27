from pydantic import BaseModel


class CountryOut(BaseModel):
    """Страна, в которой есть населённые пункты справочника."""

    code: str
    name: str
    # Другие названия, по которым страну ищут в списке: английское, официальное, прежнее, разговорные.
    aliases: list[str]
    # Самый населённый пункт страны: туда переводится камера карты.
    lat: float
    lon: float


class DestinationOut(BaseModel):
    """Направление поездки: населённый пункт справочника либо точка, рядом с которой его нет."""

    # Идентификатор GeoNames. null — точка на карте вне справочника.
    id: int | None
    # Русское название, а если его нет — основное название GeoNames.
    name: str
    region: str | None
    country_code: str | None
    country: str | None
    lat: float
    lon: float
    population: int | None
    # Радиус, в котором для этого направления подбираются места.
    radius_km: float
