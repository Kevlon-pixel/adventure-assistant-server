"""Направления поездок: поиск населённых пунктов по названию и по точке на карте.

Справочник собран из GeoNames и загружается отдельно (scripts/load_destinations.py).
Пока он не загружен, таблица пуста: поиск ничего не находит, а точка с подписью
возвращается как есть.
"""

import re
import unicodedata

from geoalchemy2.shape import to_shape
from sqlalchemy import ColumnElement, and_, case, func, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.cache import cached_catalog
from app.core.errors import NotFoundError
from app.models.destination import Destination, DestinationName
from app.schemas.destination import CountryOut, DestinationOut
from app.services.geo import geog_point

# Радиус подбора мест по населению: (население не больше, километры).
RADIUS_STEPS = ((5_000, 3.0), (50_000, 5.0), (300_000, 8.0), (1_000_000, 12.0))
LARGEST_CITY_RADIUS_KM = 15.0
UNKNOWN_POPULATION_RADIUS_KM = 5.0

# Дальше этого от точки на карте населённый пункт уже не считается «тем самым».
RESOLVE_REACH_KM = 25.0
# Когда пункт считается районом большого города: с какого населения город большой
# и во сколько раз он должен быть многолюднее.
BIG_CITY_POPULATION = 300_000
DISTRICT_RATIO = 5

# Запрос такой длины обычно ещё не дописан, и полное совпадение с ним чаще случайно.
SHORT_QUERY = 3
# Среди скольких первых строк полное совпадение видно и тогда.
VISIBLE_ROWS = 5

# Привычные названия стран, у которых в GeoNames первым стоит другое. Действуют и при загрузке
# справочника, и при показе: уже загруженный справочник перезагружать не нужно.
COUNTRY_NAMES = {
    "BL": "Сен-Бартелеми",
    "BM": "Бермудские острова",
    "BN": "Бруней",
    "CC": "Кокосовые острова",
    # Прежнее имя страны в GeoNames отмечено как основное и без признака «историческое»:
    # общим правилом «Заир» не отличить.
    "CD": "Демократическая Республика Конго",
    "CF": "Центральноафриканская Республика",
    "CX": "Остров Рождества",
    "FK": "Фолклендские острова",
    "FM": "Микронезия",
    "GB": "Великобритания",
    "GS": "Южная Георгия и Южные Сандвичевы острова",
    "KP": "Северная Корея",
    "KR": "Южная Корея",
    "KY": "Каймановы острова",
    "MM": "Мьянма",
    "NF": "Остров Норфолк",
    "PG": "Папуа — Новая Гвинея",
    "PN": "Острова Питкэрн",
    "SH": "Остров Святой Елены",
    "TC": "Острова Тёркс и Кайкос",
    "TL": "Восточный Тимор",
    "VG": "Британские Виргинские острова",
    "VI": "Американские Виргинские острова",
}

# Другие названия стран для поиска в списке, через точку с запятой: английское, официальное и
# прежнее русское, частые синонимы.
_COUNTRY_ALIASES = {
    code: names.split("; ")
    for code, names in {
        "AD": "Andorra; Княжество Андорра",
        "AE": "United Arab Emirates; UAE; Объединённые Арабские Эмираты; Эмираты; Арабские Эмираты",
        "AF": "Afghanistan; Исламский Эмират Афганистан",
        "AG": "Antigua and Barbuda; Антигуа",
        "AI": "Anguilla; Ангуилья",
        "AL": "Albania; Республика Албания",
        "AM": "Armenia; Республика Армения",
        "AO": "Angola; Республика Ангола",
        "AR": "Argentina; Аргентинская Республика",
        "AS": "American Samoa; Восточное Самоа",
        "AT": "Austria; Австрийская Республика",
        "AU": "Australia; Австралийский Союз",
        "AW": "Aruba",
        "AX": "Aland Islands; Åland; Аланды",
        "AZ": "Azerbaijan; Азербайджанская Республика",
        "BA": "Bosnia and Herzegovina; Босния",
        "BB": "Barbados",
        "BD": "Bangladesh; Народная Республика Бангладеш",
        "BE": "Belgium; Королевство Бельгия",
        "BF": "Burkina Faso; Верхняя Вольта",
        "BG": "Bulgaria; Республика Болгария",
        "BH": "Bahrain; Королевство Бахрейн",
        "BI": "Burundi; Республика Бурунди",
        "BJ": "Benin; Республика Бенин; Дагомея",
        "BL": "Saint Barthelemy; Остров Святого Бартоломея; Сен-Бартельми; Сен-Барт",
        "BM": "Bermuda; Бермуды",
        "BN": "Brunei; Бруней-Даруссалам",
        "BO": "Bolivia; Многонациональное Государство Боливия",
        "BQ": "Bonaire, Saint Eustatius and Saba; Карибские Нидерланды",
        "BR": "Brazil; Федеративная Республика Бразилия",
        "BS": "Bahamas; Содружество Багамских Островов; Багамские острова",
        "BT": "Bhutan; Королевство Бутан",
        "BW": "Botswana; Республика Ботсвана; Бечуаналенд",
        "BY": "Belarus; Республика Беларусь; Белоруссия",
        "BZ": "Belize; Британский Гондурас",
        "CA": "Canada",
        "CC": "Cocos Islands; Keeling Islands; Острова Килинг",
        "CD": "Democratic Republic of the Congo; DR Congo; ДР Конго; ДРК; Конго; Заир",
        "CF": "Central African Republic; ЦАР; Центрально-Африканская Республика",
        "CG": "Republic of the Congo; Конго; Конго-Браззавиль",
        "CH": "Switzerland; Швейцарская Конфедерация",
        "CI": "Ivory Coast; Côte d'Ivoire; Кот-д'Ивуар; Республика Кот-д'Ивуар; Берег Слоновой Кости",
        "CK": "Cook Islands",
        "CL": "Chile; Республика Чили",
        "CM": "Cameroon; Республика Камерун",
        "CN": "China; Китайская Народная Республика; КНР",
        "CO": "Colombia; Республика Колумбия",
        "CR": "Costa Rica; Республика Коста-Рика",
        "CU": "Cuba; Республика Куба",
        "CV": "Cabo Verde; Cape Verde; Республика Кабо-Верде; Острова Зелёного Мыса",
        "CW": "Curacao; Curaçao",
        "CX": "Christmas Island",
        "CY": "Cyprus; Республика Кипр",
        "CZ": "Czechia; Czech Republic; Чешская Республика",
        "DE": "Germany; Федеративная Республика Германия; ФРГ",
        "DJ": "Djibouti; Республика Джибути",
        "DK": "Denmark; Королевство Дания",
        "DM": "Dominica; Содружество Доминики",
        "DO": "Dominican Republic; Доминикана",
        "DZ": "Algeria; Алжирская Народная Демократическая Республика",
        "EC": "Ecuador; Республика Эквадор",
        "EE": "Estonia; Эстонская Республика",
        "EG": "Egypt; Арабская Республика Египет",
        "EH": "Western Sahara; Сахарская Арабская Демократическая Республика; САДР",
        "ER": "Eritrea; Государство Эритрея",
        "ES": "Spain; Королевство Испания",
        "ET": "Ethiopia; Федеративная Демократическая Республика Эфиопия; Абиссиния",
        "FI": "Finland; Финляндская Республика; Суоми",
        "FJ": "Fiji; Республика Фиджи; Острова Фиджи",
        "FK": "Falkland Islands; Мальвинские острова; Фолкленды",
        "FM": "Micronesia; Федеративные Штаты Микронезии",
        "FO": "Faroe Islands; Фареры",
        "FR": "France; Французская Республика",
        "GA": "Gabon; Габонская Республика",
        "GB": (
            "United Kingdom; UK; Great Britain; England; Соединённое Королевство; Британия; Англия;"
            " Соединённое Королевство Великобритании и Северной Ирландии; Шотландия; Уэльс"
        ),
        "GD": "Grenada",
        "GE": "Georgia; Республика Грузия",
        "GF": "French Guiana; Гвиана",
        "GG": "Guernsey",
        "GH": "Ghana; Республика Гана; Золотой Берег",
        "GI": "Gibraltar",
        "GL": "Greenland",
        "GM": "Gambia; Республика Гамбия",
        "GN": "Guinea; Гвинейская Республика",
        "GP": "Guadeloupe",
        "GQ": "Equatorial Guinea; Республика Экваториальная Гвинея",
        "GR": "Greece; Греческая Республика; Эллада",
        "GS": "South Georgia and the South Sandwich Islands",
        "GT": "Guatemala; Республика Гватемала",
        "GU": "Guam",
        "GW": "Guinea-Bissau; Республика Гвинея-Бисау",
        "GY": "Guyana; Кооперативная Республика Гайана; Британская Гвиана",
        "HK": "Hong Kong; Сянган",
        "HN": "Honduras; Республика Гондурас",
        "HR": "Croatia; Республика Хорватия",
        "HT": "Haiti; Республика Гаити",
        "HU": "Hungary; Венгерская Республика",
        "ID": "Indonesia; Республика Индонезия",
        "IE": "Ireland; Республика Ирландия; Эйре",
        "IL": "Israel; Государство Израиль",
        "IM": "Isle of Man; Мэн",
        "IN": "India; Республика Индия",
        "IO": "British Indian Ocean Territory; Архипелаг Чагос",
        "IQ": "Iraq; Республика Ирак",
        "IR": "Iran; Исламская Республика Иран; Персия",
        "IS": "Iceland; Республика Исландия",
        "IT": "Italy; Итальянская Республика",
        "JE": "Jersey",
        "JM": "Jamaica",
        "JO": "Jordan; Иорданское Хашимитское Королевство",
        "JP": "Japan; Nippon",
        "KE": "Kenya; Республика Кения",
        "KG": "Kyrgyzstan; Кыргызская Республика; Киргизия",
        "KH": "Cambodia; Королевство Камбоджа; Кампучия",
        "KI": "Kiribati; Республика Кирибати; Острова Гилберта",
        "KM": "Comoros; Союз Коморских Островов; Коморские острова",
        "KN": "Saint Kitts and Nevis; Федерация Сент-Китс и Невис; Сент-Кристофер и Невис",
        "KP": "North Korea; Корейская Народно-Демократическая Республика; КНДР; Корея",
        "KR": "South Korea; Korea; Республика Корея; Корея",
        "KW": "Kuwait; Государство Кувейт",
        "KY": "Cayman Islands; Кайманы",
        "KZ": "Kazakhstan; Республика Казахстан",
        "LA": "Laos; Лаосская Народно-Демократическая Республика",
        "LB": "Lebanon; Ливанская Республика",
        "LC": "Saint Lucia; Санта-Лючия",
        "LI": "Liechtenstein; Княжество Лихтенштейн",
        "LK": "Sri Lanka; Демократическая Социалистическая Республика Шри-Ланка; Цейлон",
        "LR": "Liberia; Республика Либерия",
        "LS": "Lesotho; Королевство Лесото; Басутоленд",
        "LT": "Lithuania; Литовская Республика",
        "LU": "Luxembourg; Великое Герцогство Люксембург",
        "LV": "Latvia; Латвийская Республика",
        "LY": "Libya; Государство Ливия",
        "MA": "Morocco; Королевство Марокко",
        "MC": "Monaco; Княжество Монако",
        "MD": "Moldova; Республика Молдова; Молдавия",
        "ME": "Montenegro",
        "MF": "Saint Martin; Святой Мартин",
        "MG": "Madagascar; Республика Мадагаскар",
        "MH": "Marshall Islands; Республика Маршалловы Острова",
        "MK": "North Macedonia; Республика Северная Македония; Македония",
        "ML": "Mali; Республика Мали",
        "MM": "Myanmar; Burma; Республика Союз Мьянма; Бирма",
        "MN": "Mongolia; Монгольская Народная Республика",
        "MO": "Macao; Macau; Аомынь",
        "MP": "Northern Mariana Islands; Марианские острова; Сайпан",
        "MQ": "Martinique",
        "MR": "Mauritania; Исламская Республика Мавритания",
        "MS": "Montserrat",
        "MT": "Malta; Республика Мальта",
        "MU": "Mauritius; Республика Маврикий",
        "MV": "Maldives; Мальдивская Республика; Мальдивские острова",
        "MW": "Malawi; Республика Малави; Ньясаленд",
        "MX": "Mexico; Мексиканские Соединённые Штаты",
        "MY": "Malaysia; Малайя",
        "MZ": "Mozambique; Республика Мозамбик",
        "NA": "Namibia; Республика Намибия; Юго-Западная Африка",
        "NC": "New Caledonia",
        "NE": "Niger; Республика Нигер",
        "NF": "Norfolk Island",
        "NG": "Nigeria; Федеративная Республика Нигерия",
        "NI": "Nicaragua; Республика Никарагуа",
        "NL": "The Netherlands; Holland; Королевство Нидерландов; Голландия",
        "NO": "Norway; Королевство Норвегия",
        "NP": "Nepal; Федеративная Демократическая Республика Непал",
        "NR": "Nauru; Республика Науру",
        "NU": "Niue",
        "NZ": "New Zealand",
        "OM": "Oman; Султанат Оман",
        "PA": "Panama; Республика Панама",
        "PE": "Peru; Республика Перу",
        "PF": "French Polynesia; Таити",
        "PG": "Papua New Guinea; Независимое Государство Папуа — Новая Гвинея",
        "PH": "Philippines; Республика Филиппины",
        "PK": "Pakistan; Исламская Республика Пакистан",
        "PL": "Poland; Республика Польша",
        "PM": "Saint Pierre and Miquelon",
        "PN": "Pitcairn",
        "PR": "Puerto Rico",
        "PS": "Palestinian Territory; Palestine; Государство Палестина",
        "PT": "Portugal; Португальская Республика",
        "PW": "Palau; Республика Палау",
        "PY": "Paraguay; Республика Парагвай",
        "QA": "Qatar; Государство Катар",
        "RE": "Reunion; Réunion",
        "RO": "Romania",
        "RS": "Serbia; Республика Сербия",
        "RU": "Russia; Российская Федерация; РФ",
        "RW": "Rwanda; Республика Руанда",
        "SA": "Saudi Arabia; Королевство Саудовская Аравия; КСА",
        "SB": "Solomon Islands; Соломоны",
        "SC": "Seychelles; Республика Сейшельские Острова; Сейшелы",
        "SD": "Sudan; Республика Судан",
        "SE": "Sweden; Королевство Швеция",
        "SG": "Singapore; Республика Сингапур",
        "SH": "Saint Helena; Остров Вознесения; Тристан-да-Кунья",
        "SI": "Slovenia; Республика Словения",
        "SJ": "Svalbard and Jan Mayen; Свальбард",
        "SK": "Slovakia; Словацкая Республика",
        "SL": "Sierra Leone; Республика Сьерра-Леоне",
        "SM": "San Marino; Республика Сан-Марино",
        "SN": "Senegal; Республика Сенегал",
        "SO": "Somalia; Федеративная Республика Сомали",
        "SR": "Suriname; Республика Суринам; Нидерландская Гвиана",
        "SS": "South Sudan; Республика Южный Судан",
        "ST": "Sao Tome and Principe; Демократическая Республика Сан-Томе и Принсипи",
        "SV": "El Salvador; Республика Эль-Сальвадор; Эль-Сальвадор",
        "SX": "Sint Maarten; Святой Мартин",
        "SY": "Syria; Сирийская Арабская Республика",
        "SZ": "Eswatini; Swaziland; Королевство Эсватини; Свазиленд",
        "TC": "Turks and Caicos Islands; Теркс и Кайкос",
        "TD": "Chad; Республика Чад",
        "TF": "French Southern Territories; Кергелен",
        "TG": "Togo; Тоголезская Республика",
        "TH": "Thailand; Королевство Таиланд; Тайланд; Сиам",
        "TJ": "Tajikistan; Республика Таджикистан",
        "TK": "Tokelau; Острова Юнион",
        "TL": "Timor Leste; East Timor; Демократическая Республика Тимор-Лесте; Тимор-Лесте",
        "TM": "Turkmenistan; Туркмения",
        "TN": "Tunisia; Тунисская Республика",
        "TO": "Tonga; Королевство Тонга",
        "TR": "Turkey; Türkiye; Турецкая Республика",
        "TT": "Trinidad and Tobago; Республика Тринидад и Тобаго; Тринидад",
        "TV": "Tuvalu; Острова Эллис",
        "TW": "Taiwan; Китайская Республика; Формоза",
        "TZ": "Tanzania; Объединённая Республика Танзания; Танганьика; Занзибар",
        "UA": "Ukraine",
        "UG": "Uganda; Республика Уганда",
        "US": "United States; USA; America; Соединённые Штаты Америки; Штаты; Америка",
        "UY": "Uruguay; Восточная Республика Уругвай",
        "UZ": "Uzbekistan; Республика Узбекистан",
        "VA": "Vatican; Город-государство Ватикан; Святой Престол",
        "VC": "Saint Vincent and the Grenadines; Сент-Винсент",
        "VE": "Venezuela; Боливарианская Республика Венесуэла",
        "VG": "British Virgin Islands; BVI; Виргинские Острова",
        "VI": "U.S. Virgin Islands; Виргинские Острова",
        "VN": "Vietnam; Социалистическая Республика Вьетнам",
        "VU": "Vanuatu; Республика Вануату; Новые Гебриды",
        "WF": "Wallis and Futuna",
        "WS": "Samoa; Независимое Государство Самоа; Западное Самоа",
        "XK": "Kosovo; Республика Косово",
        "YE": "Yemen; Йеменская Республика",
        "YT": "Mayotte; Маоре",
        "ZA": "South Africa; Южно-Африканская Республика; Южная Африка",
        "ZM": "Zambia; Республика Замбия; Северная Родезия",
        "ZW": "Zimbabwe; Республика Зимбабве; Южная Родезия; Родезия",
    }.items()
}

# Дефисы и апострофы пишут по-разному или пропускают; нулевой символ база не принимает.
_KEY_CHARS = str.maketrans(
    {**dict.fromkeys("-‐‑–—\0", " "), **dict.fromkeys("'’‘ʼʻ`´", None), "ё": "е"},
)
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
# Символ, который при побайтовом сравнении идёт после любого другого.
_LAST_CHAR = "\U0010ffff"


def radius_km(population: int | None) -> float:
    if population is None:
        return UNKNOWN_POPULATION_RADIUS_KM
    return next((radius for limit, radius in RADIUS_STEPS if population <= limit), LARGEST_CITY_RADIUS_KM)


def _radius_km_sql() -> ColumnElement[float]:
    """То же правило, что `radius_km`, выражением для запроса."""
    return case(
        (Destination.population.is_(None), UNKNOWN_POPULATION_RADIUS_KM),
        *((Destination.population <= limit, radius) for limit, radius in RADIUS_STEPS),
        else_=LARGEST_CITY_RADIUS_KM,
    )


def search_key(text: str) -> str:
    """Название в виде для сравнения: без регистра, различия «е» и «ё», дефисов и апострофов.
    Одинаково применяется к справочнику при загрузке и к запросу при поиске."""
    folded = unicodedata.normalize("NFC", text).casefold()
    return " ".join(folded.translate(_KEY_CHARS).split())


async def search(session: AsyncSession, q: str, limit: int, country: str | None = None) -> list[dict]:
    """Населённые пункты, название которых начинается с `q`: сначала полные совпадения, потом
    похожие; внутри обеих частей — от крупных к мелким. По трём буквам и меньше крупные города
    важнее («мос» — Москва, а не Мос), но полное совпадение остаётся среди первых пяти.

    Отбор идёт в три очереди:
    1. полные совпадения, не больше половины выдачи, — иначе «Плёс» терялся бы за городами на «Плес…»;
    2. основные и русские названия;
    3. названия на других языках — только на оставшиеся места: по двум-трём буквам
       среди них находится много случайного.

    С кодом `country` — только пункты этой страны. Крым и Севастополь ни к одной не относятся.
    """
    key = search_key(q)
    if not key:
        return []
    code = country.upper() if country else ""
    starts = and_(DestinationName.key >= key, DestinationName.key < key + _LAST_CHAR)

    def by_size(destination: Destination) -> tuple[int, int]:
        return -(destination.population or 0), destination.id

    async def load() -> list[dict]:
        short = len(key) <= SHORT_QUERY
        visible = min(VISIBLE_ROWS, limit) if short else limit
        # У короткого запроса полным совпадениям достаётся меньше половины видимых строк.
        exact = await _largest(session, DestinationName.key == key, max(1, visible // 2), code)
        chosen = {destination.id: destination for destination in exact}
        for condition, quota in (
            (and_(starts, DestinationName.is_main), limit),
            (starts, limit),
        ):
            if len(chosen) < limit:
                for destination in await _largest(session, condition, quota, code):
                    chosen.setdefault(destination.id, destination)
        similar = list(chosen.values())[len(exact) : limit]
        similar.sort(key=by_size)
        found = [*exact, *similar]
        if short:
            found[:visible] = sorted(found[:visible], key=by_size)
        return [_out(destination).model_dump() for destination in found]

    return await cached_catalog(f"destinations:v2:{limit}{code}:{key}", load)


async def _largest(
    session: AsyncSession, name: ColumnElement[bool], limit: int, country: str
) -> list[Destination]:
    query = select(Destination)
    if country:
        query = query.where(Destination.country_code == country)
    rows = await session.scalars(
        query.where(Destination.id.in_(select(DestinationName.destination_id).where(name)))
        .order_by(Destination.population.desc().nulls_last(), Destination.id)
        .limit(limit)
    )
    return list(rows)


async def countries(session: AsyncSession) -> list[dict]:
    """Страны справочника по алфавиту; координаты — самого населённого пункта страны."""

    async def load() -> list[dict]:
        largest = await session.scalars(
            select(Destination)
            .ext(distinct_on(Destination.country_code))
            .where(Destination.country_code.is_not(None), Destination.country.is_not(None))
            .order_by(Destination.country_code, Destination.population.desc().nulls_last(), Destination.id)
        )
        found = []
        for destination in largest:
            point = to_shape(destination.location)
            found.append(
                CountryOut(
                    code=destination.country_code,
                    name=_country_name(destination),
                    aliases=_COUNTRY_ALIASES.get(destination.country_code, []),
                    lat=point.y,
                    lon=point.x,
                ).model_dump()
            )
        return sorted(found, key=lambda country: search_key(country["name"]))

    return await cached_catalog("destinations:v2:countries", load)


async def get(session: AsyncSession, destination_id: int) -> DestinationOut:
    destination = await session.get(Destination, destination_id)
    if destination is None:
        raise NotFoundError("Destination not found")
    return _out(destination)


async def resolve(session: AsyncSession, lat: float, lon: float, name: str | None) -> DestinationOut:
    """Населённый пункт для точки на карте: названный подписью `name`, а если такого рядом нет —
    тот, в радиус которого точка попадает, или просто ближайший."""
    # Управляющие символы — не часть подписи; нулевой к тому же не принимает база.
    label = " ".join(_CONTROL.sub(" ", name or "").split())
    origin = geog_point(lat, lon)
    destination = await _near(session, origin, search_key(label))
    if destination is not None:
        return _out(destination)
    if not label:
        raise NotFoundError("No destination near this point")
    return DestinationOut(
        id=None,
        name=label,
        region=None,
        country_code=None,
        country=None,
        lat=lat,
        lon=lon,
        population=None,
        radius_km=radius_km(None),
    )


async def _near(session: AsyncSession, origin: ColumnElement, key: str) -> Destination | None:
    # Расстояния по типу geography считаются по поверхности Земли, поэтому 180-й меридиан
    # ничего не разрывает.
    distance_km = func.ST_Distance(Destination.location, origin) / 1000
    # Среди накрывающих точку расстояние сравнивается с радиусом: иначе на окраине большого
    # города выбиралось бы соседнее село, центр которого чуть ближе.
    share = distance_km / _radius_km_sql()
    nearest = (case((share <= 1, share), else_=None).asc().nulls_last(), distance_km, Destination.id)
    nearby = (
        select(Destination)
        .where(func.ST_DWithin(Destination.location, origin, RESOLVE_REACH_KM * 1000))
        .order_by(*nearest)
        .limit(1)
    )
    if not key:
        return await session.scalar(nearby)

    named = nearby.join(DestinationName, DestinationName.destination_id == Destination.id).where(
        DestinationName.key == key
    )
    destination = await session.scalar(
        named.order_by(None).order_by(DestinationName.is_main.desc(), *nearest)
    )
    if destination is not None:
        return destination
    destination = await session.scalar(nearby)
    if destination is None:
        return None
    # Подпись ничего не подсказала. Тогда район большого города уступает самому городу: районом
    # считается пункт того же региона внутри радиуса города, который многолюднее в разы.
    # Соседи сопоставимого размера, другого региона или страны остаются самостоятельными.
    city = await session.scalar(
        select(Destination)
        .where(
            Destination.population > max(BIG_CITY_POPULATION, DISTRICT_RATIO * (destination.population or 0)),
            Destination.country_code.is_not_distinct_from(destination.country_code),
            Destination.region.is_not_distinct_from(destination.region),
            func.ST_DWithin(Destination.location, origin, LARGEST_CITY_RADIUS_KM * 1000),
            share <= 1,
            func.ST_Distance(Destination.location, destination.location) / 1000 <= _radius_km_sql(),
        )
        .order_by(Destination.population.desc(), Destination.id)
        .limit(1)
    )
    return city or destination


def _country_name(destination: Destination) -> str | None:
    return COUNTRY_NAMES.get(destination.country_code, destination.country)


def _out(destination: Destination) -> DestinationOut:
    point = to_shape(destination.location)
    return DestinationOut(
        id=destination.id,
        name=destination.name_ru or destination.name,
        region=destination.region,
        country_code=destination.country_code,
        country=_country_name(destination),
        lat=point.y,
        lon=point.x,
        population=destination.population,
        radius_km=radius_km(destination.population),
    )
