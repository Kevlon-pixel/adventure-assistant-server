from pydantic import BaseModel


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
