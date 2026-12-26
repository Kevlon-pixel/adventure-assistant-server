# Частые команды сервера. `make help` — список.
.PHONY: help up down logs osrm-data osrm-update catalog seed destinations admin test lint

help: ## Показать список команд
	@grep -E '^[a-z-]+:.*##' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-12s %s\n", $$1, $$2}'

up: ## Собрать и запустить сервер, базу, кэш и маршрутизатор
	docker compose --profile routing up -d --build

down: ## Остановить все сервисы (данные сохраняются)
	docker compose --profile routing down

logs: ## Логи сервера и фоновых задач
	docker compose logs -f api worker

osrm-data: ## Построить графы дорог для OSRM; карта региона скачивается, если её ещё нет
	./scripts/prepare_osrm.sh

osrm-update: ## Скачать свежую карту региона и построить графы дорог заново
	./scripts/prepare_osrm.sh --update

catalog: ## Пересобрать файл каталога из выгрузки OSM, Wikidata и Википедии
	uv run python -m scripts.fetch_osm

seed: ## Загрузить каталог мест в базу
	docker compose exec api python -m scripts.seed_places

destinations: ## Скачать справочник населённых пунктов мира и загрузить в базу
	uv run python -m scripts.load_destinations $(ARGS)

admin: ## Создать администратора: make admin EMAIL=you@example.com
	docker compose exec api python -m scripts.create_user $(EMAIL) --role admin

test: ## Тесты (нужны запущенные db и redis)
	uv run pytest

lint: ## Проверка стиля и форматирования
	uv run ruff check . && uv run ruff format --check .
