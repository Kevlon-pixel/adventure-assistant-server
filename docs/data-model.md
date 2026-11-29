# Модель данных

```mermaid
erDiagram
    users ||--o{ trips : "владеет"
    users ||--o{ places : "добавил"
    categories ||--o{ places : ""
    trips ||--o{ trip_items : ""
    trips ||--o{ trip_notes : ""
    places ||--o{ trip_items : ""
    trip_items ||--o{ trip_notes : ""

    users {
        uuid id PK
        string email UK
        string password_hash
        string display_name
        enum role "user | moderator | admin"
        string[] interests "slug'и категорий"
    }
    categories {
        int id PK
        string slug UK
        string name
        int default_visit_min
        int sort_order
        string group_slug "city | culture | nature | other"
    }
    places {
        uuid id PK
        string name
        text description
        int category_id FK
        geography location "Point"
        string city
        float popularity "от 0 до 1"
        int visit_duration_min
        bool is_published
        string source "osm | wikidata | manual"
        string osm_type
        bigint osm_id
    }
    trips {
        uuid id PK "выдаёт устройство"
        uuid owner_id FK
        string title
        date start_date
        date end_date
        timestamptz updated_at "время правки на устройстве"
        timestamptz deleted_at
        bigint server_seq
    }
    trip_items {
        uuid id PK
        uuid trip_id FK
        uuid place_id FK "либо своя точка"
        int day_index
        int position
        time start_time
        int duration_min
        timestamptz updated_at
        timestamptz deleted_at
        bigint server_seq
    }
    trip_notes {
        uuid id PK
        uuid trip_id FK
        uuid item_id FK
        text text
        jsonb photos "ссылки на изображения"
        timestamptz updated_at
        timestamptz deleted_at
        bigint server_seq
    }
    routes {
        uuid id PK
        string profile "foot | car"
        string waypoints_hash
        float distance_m
        float duration_s
        geography geometry "LineString"
        jsonb legs
    }
```

Вне схемы выше:

- `user_sessions` — входы пользователей: к записи привязан токен обновления,
  у неё есть срок. Выход удаляет запись;
- `devices` — устройства пользователей: токен службы уведомлений (уникален),
  платформа, часовой пояс и срок напоминания в минутах (пусто — срок по
  умолчанию из настроек сервера);
- `reminders_sent` — отметки об отправленных напоминаниях; ключ — пункт,
  устройство и момент события. Подробнее о напоминаниях — в
  [reminders.md](reminders.md).

Полный список полей — в `models/`. Особенности:

- `places.location` — тип `geography`, расстояния считаются в метрах по
  поверхности Земли. На столбце индекс GiST.
- На `places.name` — триграммный индекс GIN для поиска по подстроке.
- Столбец группы категории называется `group_slug`, а поле модели и API —
  `group`: в SQL это служебное слово.
- `(osm_type, osm_id)` уникальны: по ним повторный импорт каталога обновляет
  записи, а не создаёт дубли. Место из Wikidata опознаётся по `wikidata_id`.
- `places.source` — происхождение: `osm` и `wikidata` — импорт из открытых
  данных, `manual` — место добавил или правил модератор. Импорт распоряжается
  только первыми двумя.
- Пункт расписания — либо место каталога (`place_id`), либо своя точка
  (`custom_title`, `custom_lat`, `custom_lon`).
- При удалении места из каталога `trip_items.place_id` обнуляется, пункт
  остаётся.
- `routes` уникальны по `(profile, waypoints_hash)`.

Схему создают миграции Alembic (`alembic/versions/`):

- `0001` — таблицы, индексы, расширения `postgis` и `pg_trgm`, последовательность
  `sync_seq`;
- `0002` — справочник из 13 категорий;
- `0003` — устройства и отметки об отправленных напоминаниях;
- `0004` — входы пользователей;
- `0005` — группа категории и группы базового справочника;
- `0006` — срок напоминания у устройства.
