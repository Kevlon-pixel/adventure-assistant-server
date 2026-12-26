"""Правила чистки каталога: чистые функции без сети и файлов.

Выгрузка OpenStreetMap неровная. У известных мест бывают стёрты теги, тысячи объектов
отмечены одним лишь `tourism=attraction` с названием, а рядом лежат метки частных
маршрутов и типовые «Дом жилой». Здесь собрано всё, что превращает такой поток в каталог:
категория по названию и по классу Wikidata, сопоставление названий, отсев мусора и дублей.
"""

import re
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Iterable
from functools import lru_cache

from app.services.geo import haversine_m

# --- Названия ---

_PARENTHESES = re.compile(r"\s*\([^)]*\)")
_TOKEN = re.compile(r"[^\W_]+")
_CYRILLIC = re.compile(r"[а-яё]", re.IGNORECASE)
# Буквы украинской, белорусской, сербской, македонской, казахской и других азбук, которых нет в русской.
_FOREIGN_CYRILLIC = re.compile(r"[іїєґўјљњћђџѓќѕәғқңөұүһҷҳӣӯ]", re.IGNORECASE)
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
        *(
            "museum",
            "museo",
            "musée",
            "church",
            "chapel",
            "cathedral",
            "iglesia",
            "église",
            "kirche",
            "chiesa",
        ),
        *("castle", "fort", "fortress", "tower", "palace", "house", "gate", "bridge", "ruins", "old", "new"),
        *(
            "monument",
            "memorial",
            "statue",
            "park",
            "garden",
            "square",
            "lake",
            "the",
            "and",
            "santa",
            "saint",
        ),
    ]
)

# Общие слова для вида места. Такое слово само по себе — подпись к значку на карте, а не название.
# Сочетания сюда не входят: «Château de la Tour» и «Museo del Castello» — имена.
_LABEL_WORDS = GENERIC_WORDS | frozenset(
    [
        *("панорама", "вид", "фонтан", "скульптура", "статуя", "пляж", "мемориал", "галерея"),
        *("монумент", "монастырь", "достопримечательность", "гледка", "видиковац", "музеј"),
        *("viewpoint", "view", "lookout", "panorama", "mirador", "miradouro", "mirante", "belvedere"),
        *("vista", "aussicht", "aussichtspunkt", "aussichtsplattform", "aussichtsturm", "ausblick"),
        *("uitzicht", "uitzichtpunt", "vyhlídka", "vyhliadka", "rozhledna", "widok", "kilátó"),
        *("kilátóhely", "vidikovac", "razgledišče", "belvedér", "utsikt", "utsiktspunkt", "udsigt"),
        *("udsigtspunkt", "näköalapaikka", "manzara", "展望台", "展望所", "观景台", "觀景台"),
        *("전망대", "θέα", "ხედი"),
        *("attraction", "sculpture", "fountain", "fuente", "fontaine", "brunnen", "denkmal", "monumento"),
        *("beach", "playa", "plage", "strand", "spiaggia", "plaj", "temple", "shrine", "mosque", "tomb"),
        *("grave", "gallery", "zoo", "cave", "waterfall", "ruin", "ruinas", "ruines"),
        *("muzeum", "múzeum", "muzej", "muzeu", "muzeul", "müze", "müzesi", "muziejus", "museu"),
        *("galerie", "galería", "galeria", "galleria", "galéria", "galerija", "galeri", "galerii"),
        *("pomník", "památník", "pomnik", "spomenik", "monumentul", "anıt", "památka", "socha", "statua"),
        *("estatua", "escultura", "sculptura", "sculptuur", "skulptur", "skulptura", "rzeźba", "szobor"),
        *("kostel", "kaple", "kaplička", "kościół", "kaplica", "crkva", "cerkev", "kapela", "chapelle"),
        *("capilla", "cappella", "capela", "igreja", "ermita", "kapelle", "kerk", "templom", "kápolna"),
        *("hrad", "zámek", "zamek", "schloss", "burg", "château", "castillo", "castello", "castelo", "vár"),
        *("věž", "wieża", "turm", "torre", "tour", "studánka", "kašna", "fontana", "fontanna", "fonte"),
        *("jardin", "jardín", "giardino", "garten", "zahrada", "ogród", "parc", "parque", "parco"),
    ]
)

# То же, но из нескольких слов.
_LABEL_PHRASES = frozenset(
    [
        *("смотровая площадка", "памятный знак", "памятный камень"),
        *("view point", "scenic view", "scenic viewpoint", "scenic point", "scenic lookout"),
        *("point de vue", "point de vue panoramique", "vue panoramique"),
        *("punto panoramico", "punto di vista", "punto de vista", "ponto de vista"),
        *("vista panoramica", "vista panorámica", "vista panorâmica"),
        *("punkt widokowy", "taras widokowy", "seyir terası", "seyir tepesi"),
    ]
)


@lru_cache(maxsize=50_000)
def tokens(name: str) -> tuple[str, ...]:
    """Слова названия в нижнем регистре, без знаков препинания и уточнения в скобках."""
    cleaned = _PARENTHESES.sub("", name).casefold().replace("ё", "е")
    return tuple(_TOKEN.findall(cleaned))


def normalize_name(name: str) -> str:
    """Название для сравнения: «Парк „Юность“» и «парк Юность» — одно и то же."""
    return " ".join(tokens(name))


def strip_disambiguation(title: str) -> str:
    """Заголовок статьи Википедии без уточнения: «Королевские ворота (Калининград)»."""
    return _PARENTHESES.sub("", title).strip()


def has_cyrillic(name: str) -> bool:
    return bool(_CYRILLIC.search(name))


def is_russian(tags: dict) -> bool:
    """По-русски ли записано основное название. Кириллицей пишут и другие языки: их выдают
    чужие буквы либо то же название, подписанное как болгарское, украинское и так далее."""
    name = tags["name"]
    if not has_cyrillic(name) or _FOREIGN_CYRILLIC.search(name):
        return False
    return not any(
        tags.get(f"name:{code}") == name for code in ("bg", "uk", "be", "sr", "mk", "kk", "ky", "mn")
    )


def _is_readable(name: str) -> bool:
    """Записано ли название только латиницей и кириллицей."""
    letters = [char for char in name if char.isalpha()]
    return all(unicodedata.name(char, "").startswith(("LATIN", "CYRILLIC")) for char in letters)


def local_name(tags: dict) -> str:
    """Название объекта, у которого русского нет: местное, а если оно написано не латиницей
    и не кириллицей — английское, когда оно указано."""
    name = tags["name"]
    return name if _is_readable(name) else tags.get("name:en") or name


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


def all_names(place: dict) -> tuple[str, ...]:
    """Все известные названия места: показываемое и, если есть, названия на других языках."""
    return (place["name"], *place.get("names", ()))


def _any_names_match(first: dict, second: dict) -> bool:
    return any(names_match(a, b) for a in all_names(first) for b in all_names(second))


# --- Категория по названию ---

# Порядок — приоритет: «Руины кирхи» — история, а не храм; «Музей в замке» — музей.
# Для каждой категории: слова целиком и начала слов.
_NAME_RULES: tuple[tuple[str, frozenset[str], tuple[str, ...]], ...] = (
    ("museum", frozenset(), ("музе", "muse", "musé", "müze", "muzeu", "muzeum", "múze")),
    ("history", frozenset({"городище"}), ("руин", "остатк", "разрушен", "ruin")),
    (
        "religion",
        frozenset({"kirche", "chapel", "temple", "mosque", "abbey", "iglesia", "église", "chiesa", "ermita"}),
        (
            *("кирх", "капелл", "часовн", "колокольн", "храм", "церк", "собор", "костел", "синагог", "мечет"),
            *("монастыр", "базилик", "church", "cathedral", "catedral", "basili", "monaster", "synagog"),
        ),
    ),
    (
        "castle",
        frozenset(
            [
                *("замок", "форт", "дот", "доты", "бункер", "батарея", "крепость", "бастион", "равелин"),
                *(
                    "цитадель",
                    "castle",
                    "fort",
                    "fortress",
                    "citadel",
                    "castillo",
                    "castello",
                    "château",
                    "schloss",
                ),
            ]
        ),
        (),
    ),
    (
        "monument",
        frozenset({"камень", "могила", "захоронение", "табличка", "statue", "tomb", "obelisk", "denkmal"}),
        ("памятн", "мемориал", "бюст", "обелиск", "стела", "monument", "memorial"),
    ),
    ("park", frozenset({"сад", "парк", "парка", "сквер", "park", "parc", "parque", "garden", "gardens"}), ()),
    ("beach", frozenset({"beach", "playa", "plage", "spiaggia"}), ("пляж",)),
    ("viewpoint", frozenset({"вид", "viewpoint", "lookout", "mirador"}), ("смотров",)),
    (
        "nature",
        frozenset({"лес", "дуб", "бук", "мыс", "поле", "высота", "карьер", "роща", "болото"}),
        ("дюн", "валун", "озер", "водопад", "пещер", "waterfall", "cave"),
    ),
    (
        "architecture",
        frozenset(
            [
                *("дом", "школа", "отель", "арка", "ротонда", "квартал", "имение", "депо", "казино"),
                *(
                    "дворец",
                    "маяк",
                    "tower",
                    "bridge",
                    "house",
                    "gate",
                    "palace",
                    "theatre",
                    "theater",
                    "lighthouse",
                ),
                *("palazzo", "palacio", "palais", "torre", "ponte", "puente", "pont", "villa"),
            ]
        ),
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
        (
            "Q16970",
            "Q44539",
            "Q2031836",
            "Q56242275",
            "Q1989839",
            "Q56242225",
            "Q2977",
            "Q108325",
            "Q34627",
            "Q32815",
            "Q44613",
            "Q5393308",
        ),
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


# Состояние объекта в Wikidata: «снесено или разрушено».
_DESTROYED_STATE = "Q56556915"


def item_is_gone(info: dict) -> bool:
    """Говорит ли Wikidata, что объекта больше нет. Годится, только когда других сведений нет:
    месту на карте OpenStreetMap верить надёжнее — разрушенными числятся и стоящие Ворота
    Сен-Дени. Дата упразднения не годится вовсе: у Сионского собора в Тбилиси это 1226 год."""
    return _DESTROYED_STATE in info["states"]


# Класс Wikidata «разрушенное здание».
_DESTROYED_CLASS = "Q19860854"


def is_former(info: dict) -> bool:
    """Запись о том, чего уже нет: на карте отмечены остатки — «Руины Бастилии»."""
    return _DESTROYED_CLASS in info["classes"]


# Свойства, которые заполняют у организаций: расположение главного офиса, число учащихся,
# число сотрудников, отрасль. Число учащихся бывает только у учебных заведений.
_ORGANIZATION_PROPERTIES = frozenset({"P159", "P2196", "P1128", "P452"})
_STUDENTS = "P2196"
_INSTITUTION_KEYS = ("office", "government")
_INSTITUTION_AMENITIES = {"university", "college", "school", "public_building"}


def is_institution(tags: dict, info: dict) -> bool:
    """Запись об учреждении, а не о месте: университет, парламент, министерство. Универмаг или
    причал прогулочных катеров — тоже организация, но приходят именно к ним; а о музее и театре
    говорит класс."""
    if not info["properties"] & _ORGANIZATION_PROPERTIES or wikidata_category(info["classes"]):
        return False
    return (
        _STUDENTS in info["properties"]
        or any(key in tags for key in _INSTITUTION_KEYS)
        or tags.get("amenity") in _INSTITUTION_AMENITIES
    )


def looks_gone(description: str | None) -> bool:
    """Говорит ли начало статьи о том, что объекта больше нет."""
    return bool(description and _GONE.search(description[:500]))


# --- Привязка мест к Wikidata по соседству ---

# Дальше этого расстояния объект Wikidata с тем же названием считается другим местом.
LINK_DISTANCE_M = 250


def link_by_proximity(places: list[dict], items: list[dict]) -> dict[int, dict]:
    """Находит местам без ссылки на Wikidata их объекты: рядом и с тем же названием.

    `places` и `items` — словари с ключами name, lat, lon и, если названий несколько, names.
    Возвращает соответствие «номер места → объект»; один объект достаётся только одному,
    ближайшему месту.
    """
    # Полосы по 0,01° широты (около 1,1 км) избавляют от сравнения всех со всеми.
    bands: dict[int, list[dict]] = defaultdict(list)
    for item in items:
        bands[int(item["lat"] * 100)].append(item)
    candidates = []
    for index, place in enumerate(places):
        band = int(place["lat"] * 100)
        for item in (*bands[band - 1], *bands[band], *bands[band + 1]):
            distance = haversine_m(place["lat"], place["lon"], item["lat"], item["lon"])
            if distance <= LINK_DISTANCE_M and _any_names_match(place, item):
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


def _is_label(place: dict) -> bool:
    """Подпись вместо названия: «Viewpoint», «Памятник», «12»."""
    name = normalize_name(place["name"])
    return sum(char.isalpha() for char in name) < 2 or name in _LABEL_WORDS or name in _LABEL_PHRASES


def _is_one_word(name: str) -> bool:
    # В китайском, японском и тайском письме слова не разделяются: пробелы там ни о чём не говорят.
    return len(tokens(name)) < 2 and (_is_readable(name) or len(name) < 3)


def drop_junk(places: list[dict], worldwide: bool = False) -> list[dict]:
    """Убирает то, что местом каталога не является.

    - безымянные объекты;
    - одноимённые объекты без собственного имени и без статьи в Википедии: три «Дома
      жилых» — это не три места, а три «Башни Бисмарка» — три;
    - объекты с одной лишь отметкой «достопримечательность» (`bare`) без статьи в
      Википедии, если о них неизвестно ничего, кроме названия из одного слова («Стена»,
      «Гаражи», «Форт»), либо вместо описания у них подпись автора подборки (`signed`).

    Каталог региона (`worldwide=False`) отсеивает и объекты без русского названия: это
    приграничные места соседних стран и навигационные знаки, попавшие в выгрузку.

    Для города в любой стране русского названия не требуется, а статью заменяет запись в
    Wikidata. Зато убираются подписи вместо названий («Viewpoint»), если других сведений о
    месте нет (`proven`), а из одноимённых
    объектов с названием не по-русски остаётся первый: заглавные буквы, по которым
    узнаётся имя собственное, в других языках ставят иначе или не ставят вовсе.
    """
    shared = Counter(normalize_name(p["name"]) for p in places)
    seen: set[str] = set()
    kept = []
    for place in places:
        name = normalize_name(place["name"])
        if not name or name in _NO_NAME:
            continue
        cyrillic = has_cyrillic(place["name"])
        if not cyrillic and not worldwide:
            continue
        known = bool(place.get("wikipedia_url") or (worldwide and place.get("wikidata_id")))
        if not known:
            if worldwide and not place.get("proven") and _is_label(place):
                continue
            if shared[name] >= SHARED_NAME_MIN_COUNT:
                if name in seen if not cyrillic else not has_proper_name(place["name"]):
                    continue
                seen.add(name)
            if place.get("bare"):
                # Метка из чужой подборки: вместо описания у неё подпись автора подборки.
                if place.get("signed"):
                    continue
                one_word = _is_one_word(place["name"]) if worldwide else len(name.split()) < 2
                if one_word and not has_evidence(place):
                    continue
        kept.append(place)
    return kept


# --- Дубли ---

# Одноимённые объекты ближе этого расстояния — точка и контур одного места.
DUPLICATE_DISTANCE_M = 150
# Природные территории огромны: точка и центр контура заповедника разнесены на километры.
NATURE_DUPLICATE_DISTANCE_M = 60_000
# Разные объекты OpenStreetMap с одной записью Wikidata — одно место, только если они рядом:
# бывает, что общую запись ставят памятникам в разных городах.
SAME_WIKIDATA_REACH_M = 2_000
# Под какими категориями бывает записана природная территория.
_LANDSCAPE = frozenset({"nature", "park", "beach", "viewpoint", "sight"})


def different_items(first: dict, second: dict) -> bool:
    """Разные ли записи Wikidata у двух мест: тогда это всегда разные места."""
    items = {place["wikidata_id"] for place in (first, second) if place.get("wikidata_id")}
    return len(items) > 1


def same_place(first: dict, second: dict) -> bool:
    """Одно ли это место: названия сходятся и точки рядом. Для природных территорий и
    названия сравниваются мягче («Куршская коса» и «Национальный парк Куршская коса»),
    и расстояние берётся больше. Музей или храм, названный по заповеднику, — другое место.

    Разные записи Wikidata — всегда разные места: дворец и музей в нём оба называются «Лувр».
    Когда запись есть только у одного, это точка и контур одного места: «Фридландские ворота»
    отмечены и воротами с записью, и музеем без неё.
    """
    if different_items(first, second):
        return False
    categories = {first["category"], second["category"]}
    if "nature" in categories and categories <= _LANDSCAPE:
        reach = NATURE_DUPLICATE_DISTANCE_M
        same_name = _any_names_match(first, second)
    else:
        reach = DUPLICATE_DISTANCE_M
        same_name = not _name_keys(first).isdisjoint(_name_keys(second))
    return same_name and haversine_m(first["lat"], first["lon"], second["lat"], second["lon"]) < reach


def is_another_place(saved: dict, found: dict) -> bool:
    """Обозначает ли объект OpenStreetMap с прежним идентификатором уже другое место.

    Идентификатор ничего не обещает: объект переносят, переименовывают и используют заново.
    Поэтому место прежнее, только если это подтверждает запись Wikidata либо и название, и
    точка сразу. Уточнение названия («Замок Инстербург» и «Инстербург») ему не мешает.
    """
    moved_m = haversine_m(saved["lat"], saved["lon"], found["lat"], found["lon"])
    if saved["wikidata_id"] and saved["wikidata_id"] == found["wikidata_id"]:
        return moved_m > SAME_WIKIDATA_REACH_M
    same_name = normalize_name(saved["name"]) == normalize_name(found["name"])
    return (
        different_items(saved, found)
        or moved_m > DUPLICATE_DISTANCE_M
        or not (same_name or names_match(saved["name"], found["name"]))
    )


def _name_keys(place: dict) -> set[str]:
    return {normalize_name(name) for name in all_names(place)}


class PlaceIndex:
    """Места, среди которых ищут то же самое место. Сравнивать каждое с каждым в большом
    городе слишком долго, поэтому проверяются одноимённые, а для природных — все."""

    def __init__(self, places: Iterable[dict] = ()) -> None:
        self._all: list[dict] = []
        self._nature: list[dict] = []
        self._by_name: dict[str, list[dict]] = defaultdict(list)
        for place in places:
            self.add(place)

    def add(self, place: dict) -> None:
        self._all.append(place)
        if place["category"] == "nature":
            self._nature.append(place)
        for key in _name_keys(place):
            self._by_name[key].append(place)

    def find(self, place: dict) -> dict | None:
        if place["category"] == "nature":
            candidates = self._all
        else:
            candidates = [p for key in _name_keys(place) for p in self._by_name.get(key, ())] + self._nature
        return next((other for other in candidates if same_place(place, other)), None)


def drop_duplicates(places: list[dict]) -> list[dict]:
    """Из нескольких записей об одном месте оставляет первую (список должен быть упорядочен
    по убыванию известности), но место с записью Wikidata — прежде места без неё: иначе точка
    без записи поглотила бы сразу и дворец, и одноимённый музей."""
    index = PlaceIndex()
    kept: set[int] = set()
    for place in sorted(places, key=lambda p: not p.get("wikidata_id")):
        if index.find(place) is None:
            index.add(place)
            kept.add(id(place))
    return [place for place in places if id(place) in kept]
