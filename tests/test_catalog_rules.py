import pytest

from app.services.catalog_rules import (
    category_by_name,
    drop_duplicates,
    drop_junk,
    has_proper_name,
    is_russian,
    link_by_proximity,
    local_name,
    looks_gone,
    names_match,
    normalize_name,
    same_place,
    signature_descriptions,
    strip_disambiguation,
    wikidata_category,
)

# Остров Канта в Калининграде; 0.001° широты — около 110 м.
LAT, LON = 54.7064, 20.5117


def place(name: str, lat: float = LAT, lon: float = LON, category: str = "sight", **extra) -> dict:
    return {"name": name, "lat": lat, "lon": lon, "category": category, **extra}


def test_names_are_compared_without_quotes_case_and_brackets():
    assert normalize_name("Парк «Юность»") == normalize_name('парк "Юность"')
    assert normalize_name("Королевские ворота (Калининград)") == "королевские ворота"
    assert normalize_name("Чёрная Ева") == normalize_name("Черная Ева")
    assert strip_disambiguation("Витязь (судно, 1949—1980)") == "Витязь"


def test_names_match_needs_more_than_a_type_word():
    assert names_match("Танцующий лес", "Танцующий лес")
    assert names_match("Замок Георгенбург", "Георгенбург")
    assert names_match("Музей Мирового океана – корпус Глубина", "Музей Мирового океана")
    # Общее у названий только обозначение типа — это разные места.
    assert not names_match("Дом жилой", "Жилой дом Шмидта")
    assert not names_match("Кирха Тарау", "Кирха Домнау")
    assert not names_match("Королевские ворота", "Росгартенские ворота")


def test_category_follows_the_words_of_the_name():
    assert category_by_name("Кирха Тарау") == "religion"
    assert category_by_name("Вилла Порр") == "architecture"
    assert category_by_name("Водонапорная башня Пальмникена") == "architecture"
    assert category_by_name("Памятный камень лесничему Фоссу") == "monument"
    assert category_by_name("Дюна Матросова") == "nature"
    assert category_by_name("Музей имени Канта") == "museum"
    # Руины кирхи — история, а не храм; «Замковая» — не «замок».
    assert category_by_name("Руины кирхи Краупишкена") == "history"
    assert category_by_name("Замковая мельница") == "architecture"
    assert category_by_name("Кошачий светофор") is None


def test_wikidata_class_gives_the_category():
    assert wikidata_category({"Q23413"}) == "castle"
    # Корабль-музей остаётся музеем, хотя он же памятник истории.
    assert wikidata_category({"Q1081138", "Q575727"}) == "museum"
    # Про постройку класс молчит — вид подсказывает название.
    assert wikidata_category({"Q2319498"}, "Кёнигсбергский собор") == "religion"
    assert wikidata_category({"Q2319498"}, "Здание биржи") == "architecture"
    # Посёлки, реки и утраченные здания — не места каталога.
    assert wikidata_category({"Q2514025"}) is None
    assert wikidata_category({"Q23413", "Q19860854"}) is None
    assert wikidata_category({"Q178561"}) is None


def test_gone_objects_are_recognised_by_the_article():
    assert looks_gone("Закхаймская кирха — кирха в Кёнигсберге. Снесена в 1950-е годы.")
    assert looks_gone("Девау — бывший городской аэропорт Кёнигсберга.")
    assert not looks_gone("Домский собор — недействующий кафедральный собор в Калининграде.")
    assert not looks_gone(None)


def test_place_is_linked_to_the_nearest_object_with_the_same_name():
    places = [place("Танцующий лес"), place("Кошачий светофор"), place("Танцующий лес", lat=LAT + 0.0005)]
    near = {"id": "Q1", "name": "Танцующий лес", "lat": LAT + 0.0004, "lon": LON}
    far = {"id": "Q2", "name": "Кошачий светофор", "lat": LAT + 0.1, "lon": LON}
    linked = link_by_proximity(places, [near, far])
    # Объект достаётся ближайшему из одноимённых мест; далёкий одноимённый не привязывается.
    assert linked == {2: near}


def test_signature_is_a_description_repeated_on_many_objects():
    descriptions = ["WildWest4x4"] * 5 + ["Памятный камень", "Памятный камень", None]
    assert signature_descriptions(descriptions) == {"WildWest4x4"}


def test_proper_name():
    assert has_proper_name("Башня Бисмарка")
    assert has_proper_name("Форт № 5")
    assert has_proper_name('Жилой комплекс "Порт Артур"')
    assert not has_proper_name("Дом жилой")
    assert not has_proper_name("Разрушенный мост")


def test_junk_is_dropped():
    places = [
        place("No name", bare=True),
        place("Sunset viewpoint"),
        # Три одноимённых без собственного имени — тип, а не название; со статьёй остаётся.
        place("Дом жилой", lat=LAT + 0.01),
        place("Дом жилой", lat=LAT + 0.02),
        place("Дом жилой", lat=LAT + 0.03, wikipedia_url="https://ru.wikipedia.org/wiki/X"),
        # Три башни Бисмарка — три разных места.
        place("Башня Бисмарка", lat=LAT + 0.01),
        place("Башня Бисмарка", lat=LAT + 0.02),
        place("Башня Бисмарка", lat=LAT + 0.03),
        # Одна лишь отметка «достопримечательность»: одно слово и ничего больше.
        place("Гаражи", bare=True),
        place("Курхаус", bare=True, website="https://example.org"),
        place("Кошачий светофор", bare=True),
        # Метка из чужой подборки.
        place("Камень самурая", bare=True, signed=True),
        # То же слово, но объект отмечен в выгрузке по существу, а не одной общей меткой.
        place("Маяк"),
    ]
    kept = [(p["name"], bool(p.get("wikipedia_url"))) for p in drop_junk(places)]
    assert kept == [
        ("Дом жилой", True),
        ("Башня Бисмарка", False),
        ("Башня Бисмарка", False),
        ("Башня Бисмарка", False),
        ("Курхаус", False),
        ("Кошачий светофор", False),
        ("Маяк", False),
    ]


def test_duplicates_keep_the_first():
    places = [
        place("Королевские ворота", popularity=0.7),
        # Точка и контур одного места.
        place("королевские ворота (музей)", lat=LAT + 0.0005, popularity=0.3),
        # Одноимённое место в другом городе — не дубль.
        place("Королевские ворота", lat=LAT + 0.3, popularity=0.2),
        # Природная территория: центр контура далеко от точки, название длиннее.
        place("Куршская коса", lat=55.0, lon=20.7, category="nature"),
        place("Национальный парк «Куршская коса»", lat=55.2, lon=20.9, category="nature"),
    ]
    kept = drop_duplicates(places)
    assert [(p["name"], p.get("popularity")) for p in kept] == [
        ("Королевские ворота", 0.7),
        ("Королевские ворота", 0.2),
        ("Куршская коса", None),
    ]


def test_worldwide_names_prefer_russian_then_local_then_english():
    # Кириллица — ещё не русский язык.
    assert is_russian({"name": "Музей истории"})
    assert not is_russian({"name": "Музей на София", "name:bg": "Музей на София"})
    assert not is_russian({"name": "Музей історії"})
    assert not is_russian({"name": "Eiffel Tower"})
    assert local_name({"name": "Tour Eiffel", "name:en": "Eiffel Tower"}) == "Tour Eiffel"
    assert local_name({"name": "ნარიყალა", "name:en": "Narikala"}) == "Narikala"
    assert local_name({"name": "ნარიყალა"}) == "ნარიყალა"


def test_worldwide_junk_is_dropped_without_requiring_russian_names():
    places = [
        place("Sunset Boulevard"),
        place("Viewpoint"),
        place("Памятник"),
        place("12"),
        place("Viewpoint", wikidata_id="Q1"),
        # Одноимённые участки одной стены: заглавные буквы здесь ничего не доказывают.
        *(place("Berliner Mauer", lat=LAT + n / 100) for n in range(3)),
        *(place("Башня Бисмарка", lat=LAT + n / 100) for n in range(3)),
        # Одна общая отметка и одно слово; в китайском письме пробелов между словами нет.
        place("Oddity", bare=True),
        place("清水寺本堂", bare=True),
        place("ნარიყალა"),
    ]
    assert [p["name"] for p in drop_junk(places, worldwide=True)] == [
        "Sunset Boulevard",
        "Viewpoint",
        "Berliner Mauer",
        *["Башня Бисмарка"] * 3,
        "清水寺本堂",
        "ნარიყალა",
    ]
    # Каталог региона по-прежнему требует русского названия.
    assert {p["name"] for p in drop_junk(places)} == {"Памятник", "Башня Бисмарка"}


def test_nature_reserve_does_not_swallow_a_museum_named_after_it():
    reserve = place("Дигоми", category="nature")
    assert same_place(reserve, place("Заповедник Дигоми", lat=LAT + 0.05, category="park"))
    assert not same_place(reserve, place("Музей Дигоми", lat=LAT + 0.05, category="museum"))


def test_different_wikidata_items_are_different_places():
    palace = place("Лувр", category="castle", wikidata_id="Q1075988")
    assert not same_place(palace, place("Лувр", category="museum", wikidata_id="Q19675"))
    assert same_place(palace, place("Лувр", category="history", wikidata_id="Q1075988"))
    # Запись только у одного: точка и контур одного места.
    assert same_place(palace, place("Лувр", category="museum"))
    # Точка без записи, даже самая известная, не поглощает оба места.
    places = [place("Лувр"), palace, place("Лувр", category="museum", wikidata_id="Q19675")]
    assert drop_duplicates(places) == places[1:]


@pytest.mark.parametrize(
    "label",
    [
        *("Miradouro", "Point de vue", "Vyhlídka", "Punto panoramico", "Aussicht", "Muzeum", "Galerie"),
        *("Mirador", "Aussichtspunkt", "Punkt widokowy", "Musée", "Zámek", "展望台"),
    ],
)
def test_label_in_any_language_is_not_a_name(label):
    assert drop_junk([place(label)], worldwide=True) == []
    assert len(drop_junk([place(label, wikidata_id="Q1")], worldwide=True)) == 1
    assert len(drop_junk([place(f"{label} Orlík")], worldwide=True)) == 1


@pytest.mark.parametrize(
    "name",
    [
        *("Château de la Tour", "Museo del Castello", "Musée du Château", "Castello della Torre"),
        *("Musée du Parc", "La Capilla", "Tour de la Fontaine", "Castle Museum", "Старый город"),
    ],
)
def test_common_words_together_make_a_name(name):
    assert len(drop_junk([place(name)], worldwide=True)) == 1
