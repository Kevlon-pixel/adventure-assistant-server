"""Правила чистки каталога: чистые функции без сети и файлов.

Выгрузка OpenStreetMap неровная. У известных мест бывают стёрты теги, тысячи объектов
отмечены одним лишь `tourism=attraction` с названием, а рядом лежат метки частных
маршрутов и типовые «Дом жилой». Здесь собрано всё, что превращает такой поток в каталог:
категория по названию и по классу Wikidata, сопоставление названий, отсев мусора и дублей.
"""

import re
from collections import Counter

from app.services.geo import haversine_m

# --- Названия ---

_PARENTHESES = re.compile(r"\s*\([^)]*\)")
_TOKEN = re.compile(r"[a-zа-я0-9]+")
_CYRILLIC = re.compile(r"[а-яё]", re.IGNORECASE)
_NO_NAME = {"no name", "noname", "без названия", "без имени"}

# Слова, которые называют тип объекта, а не сам объект: одного их совпадения мало,
# чтобы считать два названия названиями одного места.
GENERIC_WORDS = frozenset(
    [
        "дом",
        "жилой",
        "здание",
        "здания",
        "вилла",
        "усадьба",
        "имение",
        "поместье",
        "особняк",
        "кирха",
        "церковь",
        "храм",
        "собор",
        "часовня",
        "капелла",
        "памятник",
        "памятный",
        "камень",
        "знак",
        "бюст",
        "музей",
        "замок",
        "форт",
        "крепость",
        "башня",
        "мост",
        "ворота",
        "вокзал",
        "школа",
        "гимназия",
        "больница",
        "парк",
        "сквер",
        "сад",
        "озеро",
        "пруд",
        "лес",
        "руины",
        "мельница",
        "водонапорная",
        "старый",
        "старая",
        "новый",
        "новая",
        "бывший",
        "бывшей",
        "города",
        "городской",
        "городская",
    ]
)


def tokens(name: str) -> list[str]:
    """Слова названия в нижнем регистре, без знаков препинания и уточнения в скобках."""
    cleaned = _PARENTHESES.sub("", name).casefold().replace("ё", "е")
    return _TOKEN.findall(cleaned)


def normalize_name(name: str) -> str:
    """Название для сравнения: «Парк „Юность“» и «парк Юность» — одно и то же."""
    return " ".join(tokens(name))


def strip_disambiguation(title: str) -> str:
    """Заголовок статьи Википедии без уточнения: «Королевские ворота (Калининград)»."""
    return _PARENTHESES.sub("", title).strip()


def has_cyrillic(name: str) -> bool:
    return bool(_CYRILLIC.search(name))


def has_proper_name(name: str) -> bool:
    """Есть ли в названии что-то своё: имя собственное, номер или название в кавычках.
    «Башня Бисмарка» и «Форт № 5» — да, «Дом жилой» и «Разрушенный мост» — нет."""
    words = _PARENTHESES.sub("", name).split()
    return any(word[0].isupper() or word[0].isdigit() or word[0] in "«\"„“'№" for word in words[1:] if word)


def names_match(first: str, second: str) -> bool:
    """Одно ли место названо двумя названиями.

    Да, если названия совпадают либо одно целиком входит в другое и общая часть содержит
    хотя бы одно слово помимо обозначения типа: «Замок Георгенбург» и «Георгенбург» —
    одно место, «Дом жилой» и «Жилой дом Шмидта» — нет.
    """
    a = {t for t in tokens(first) if len(t) > 2}
    b = {t for t in tokens(second) if len(t) > 2}
    if not a or not b:
        return False
    if a == b:
        return True
    common = a & b
    return common in (a, b) and bool(common - GENERIC_WORDS)


# --- Категория по названию ---

# Порядок — приоритет: «Руины кирхи» — история, а не храм; «Музей в замке» — музей.
# Для каждой категории: слова целиком и начала слов.
_NAME_RULES: tuple[tuple[str, frozenset[str], tuple[str, ...]], ...] = (
    ("museum", frozenset(), ("музе",)),
    ("history", frozenset({"городище"}), ("руин", "остатк", "разрушен")),
    (
        "religion",
        frozenset({"kirche"}),
        ("кирх", "капелл", "часовн", "колокольн", "храм", "церк", "собор", "костел", "синагог", "мечет"),
    ),
    (
        "castle",
        frozenset({"замок", "форт", "дот", "доты", "бункер", "батарея", "крепость", "бастион", "равелин"}),
        (),
    ),
    (
        "monument",
        frozenset({"камень", "могила", "захоронение", "табличка"}),
        ("памятн", "мемориал", "бюст", "обелиск", "стела"),
    ),
    ("park", frozenset({"сад", "парк", "парка", "сквер"}), ()),
    ("beach", frozenset(), ("пляж",)),
    ("viewpoint", frozenset({"вид"}), ("смотров",)),
    (
        "nature",
        frozenset({"лес", "дуб", "бук", "мыс", "поле", "высота", "карьер", "роща", "болото"}),
        ("дюн", "валун", "озер"),
    ),
    (
        "architecture",
        frozenset({"дом", "школа", "отель", "арка", "ротонда", "квартал", "имение", "депо", "казино"}),
        (
            "вилл",
            "усадьб",
            "поместь",
            "особняк",
            "мельниц",
            "вокзал",
            "башн",
            "мост",
            "ворот",
            "почтам",
            "гимнази",
            "больниц",
            "госпитал",
            "ратуш",
            "пивовар",
            "склад",
            "шлюз",
            "пансионат",
            "фахверк",
            "здани",
            "курхаус",
            "кинотеатр",
            "театр",
            "лицей",
        ),
    ),
)


def category_by_name(name: str) -> str | None:
    """Категория, если её выдают слова названия: «Кирха Тарау» — храм, «Вилла Порр» — архитектура."""
    words = tokens(name)
    for category, exact, stems in _NAME_RULES:
        if any(word in exact or word.startswith(stems) for word in words):
            return category
    return None


# --- Категория по классу Wikidata ---

# Класс объекта (свойство «это частный случай понятия») → категория. Порядок — приоритет:
# корабль-музей — музей, хотя он же памятник истории.
_WIKIDATA_CLASSES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("museum", ("Q33506", "Q207694", "Q1863818", "Q575727", "Q130326199")),
    ("entertainment", ("Q43501",)),
    ("castle", ("Q23413", "Q365216", "Q1785071", "Q57831", "Q17715832", "Q751876")),
    ("history", ("Q109607", "Q17485079", "Q839954")),
    (
        "religion",
        ("Q16970", "Q44539", "Q2031836", "Q56242275", "Q1989839", "Q56242225", "Q2977", "Q108325", "Q34627"),
    ),
    ("monument", ("Q4989906", "Q179700", "Q860861", "Q5003624", "Q483453")),
    ("park", ("Q22698", "Q22746")),
    ("nature", ("Q1969226", "Q4421", "Q23397", "Q217101", "Q185113", "Q39816")),
    (
        "architecture",
        ("Q82117", "Q53060", "Q12518", "Q39715", "Q24354", "Q12280", "Q537127", "Q5773747", "Q1497364"),
    ),
)

# «Здание», «памятник архитектуры», «сооружение»: класс говорит лишь, что это постройка.
# Вид постройки точнее подскажет название — «Кёнигсбергский собор».
_WIKIDATA_BUILDINGS = frozenset({"Q41176", "Q2319498", "Q811979", "Q120897388"})

# Объекты этих классов в каталог не идут и к местам не привязываются, какими бы ещё
# классами ни обладали: утраченные здания, реки, населённые пункты и их части, улицы.
_WIKIDATA_EXCLUDED = frozenset(
    {
        "Q19860854",
        "Q4022",
        "Q2514025",
        "Q486972",
        "Q7930989",
        "Q192287",
        "Q79007",
        "Q907698",
        "Q15195406",
        "Q123705",
    }
)


def wikidata_excluded(classes: set[str]) -> bool:
    return bool(classes & _WIKIDATA_EXCLUDED)


def wikidata_category(classes: set[str], name: str = "") -> str | None:
    """Категория по классам объекта Wikidata либо None, если это не достопримечательность."""
    if wikidata_excluded(classes):
        return None
    for category, known in _WIKIDATA_CLASSES:
        if classes.intersection(known):
            return category
    if classes & _WIKIDATA_BUILDINGS:
        return category_by_name(name) or "architecture"
    return None


# В каталог сами попадают только широко известные объекты Wikidata — со статьями не меньше
# чем на стольких языках. По менее известным нельзя надёжно понять, существует ли место
# сейчас: у снесённых кирх Кёнигсберга тоже есть статьи. Их добавляет модератор.
ADDITION_MIN_SITELINKS = 12

_GONE = re.compile(
    r"несохранивш|не сохранил|утрачен|снес[её]н|взорван|уничтожен|находивш|существовавш"
    r"|располагавш|бывш(?:ий|ая|ее)\s|ныне не существу",
    re.IGNORECASE,
)


def looks_gone(description: str | None) -> bool:
    """Говорит ли начало статьи о том, что объекта больше нет."""
    return bool(description and _GONE.search(description[:500]))


# --- Привязка мест к Wikidata по соседству ---

# Дальше этого расстояния объект Wikidata с тем же названием считается другим местом.
LINK_DISTANCE_M = 250


def link_by_proximity(places: list[dict], items: list[dict]) -> dict[int, dict]:
    """Находит местам без ссылки на Wikidata их объекты: рядом и с тем же названием.

    `places` и `items` — словари с ключами name, lat, lon. Возвращает соответствие
    «номер места → объект»; один объект достаётся только одному, ближайшему месту.
    """
    candidates = []
    for index, place in enumerate(places):
        for item in items:
            # Грубая отсечка по широте (градус — около 111 км) избавляет от лишних вычислений.
            if abs(place["lat"] - item["lat"]) > 0.01:
                continue
            distance = haversine_m(place["lat"], place["lon"], item["lat"], item["lon"])
            if distance <= LINK_DISTANCE_M and names_match(place["name"], item["name"]):
                candidates.append((distance, index, item))
    linked: dict[int, dict] = {}
    taken: set[int] = set()
    for _, index, item in sorted(candidates, key=lambda c: c[0]):
        if index in linked or id(item) in taken:
            continue
        linked[index] = item
        taken.add(id(item))
    return linked


# --- Отсев мусора ---

# Описание, повторённое на стольких объектах, — подпись того, кто их нанёс, а не описание.
SIGNATURE_MIN_COUNT = 5
# Название, которое носят столько объектов, — тип («Дом жилой»), а не название.
SHARED_NAME_MIN_COUNT = 3


def signature_descriptions(descriptions: list[str | None]) -> set[str]:
    counts = Counter(d for d in descriptions if d)
    return {text for text, count in counts.items() if count >= SIGNATURE_MIN_COUNT}


def has_evidence(place: dict) -> bool:
    """Есть ли у места хоть что-то помимо названия и точки на карте."""
    keys = ("wikipedia_url", "description", "image_url", "website", "opening_hours")
    return any(place.get(key) for key in keys)


def drop_junk(places: list[dict]) -> list[dict]:
    """Убирает то, что местом каталога не является.

    - безымянные объекты и объекты без русского названия: это приграничные места соседних
      стран и навигационные знаки, попавшие в выгрузку региона;
    - одноимённые объекты без собственного имени и без статьи в Википедии: три «Дома
      жилых» — это не три места, а три «Башни Бисмарка» — три;
    - объекты с одной лишь отметкой «достопримечательность» (`bare`) без статьи в
      Википедии, если о них неизвестно ничего, кроме названия из одного слова («Стена»,
      «Гаражи», «Форт»), либо вместо описания у них подпись автора подборки (`signed`).
    """
    shared = Counter(normalize_name(p["name"]) for p in places)
    kept = []
    for place in places:
        name = normalize_name(place["name"])
        if not name or name in _NO_NAME or not has_cyrillic(place["name"]):
            continue
        if (
            shared[name] >= SHARED_NAME_MIN_COUNT
            and not has_proper_name(place["name"])
            and not place.get("wikipedia_url")
        ):
            continue
        if place.get("bare") and not place.get("wikipedia_url"):
            # Метка из чужой подборки: вместо описания у неё подпись автора подборки.
            if place.get("signed"):
                continue
            if not has_evidence(place) and len(name.split()) < 2:
                continue
        kept.append(place)
    return kept


# --- Дубли ---

# Одноимённые объекты ближе этого расстояния — точка и контур одного места.
DUPLICATE_DISTANCE_M = 150
# Природные территории огромны: точка и центр контура заповедника разнесены на километры.
NATURE_DUPLICATE_DISTANCE_M = 60_000


def same_place(first: dict, second: dict) -> bool:
    """Одно ли это место: названия сходятся и точки рядом. Для природных территорий и
    названия сравниваются мягче («Куршская коса» и «Национальный парк Куршская коса»),
    и расстояние берётся больше."""
    if "nature" in (first["category"], second["category"]):
        reach = NATURE_DUPLICATE_DISTANCE_M
        same_name = names_match(first["name"], second["name"])
    else:
        reach = DUPLICATE_DISTANCE_M
        same_name = normalize_name(first["name"]) == normalize_name(second["name"])
    return same_name and haversine_m(first["lat"], first["lon"], second["lat"], second["lon"]) < reach


def drop_duplicates(places: list[dict]) -> list[dict]:
    """Из нескольких записей об одном месте оставляет первую
    (список должен быть упорядочен по убыванию известности)."""
    kept: list[dict] = []
    for place in places:
        if not any(same_place(place, other) for other in kept):
            kept.append(place)
    return kept
