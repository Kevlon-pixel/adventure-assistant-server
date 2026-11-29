-- Расширения ставятся под суперпользователем при первом старте контейнера.
CREATE EXTENSION IF NOT EXISTS postgis;
CREATE EXTENSION IF NOT EXISTS pg_trgm;

-- Отдельная база для автотестов, чтобы они не трогали рабочие данные.
CREATE DATABASE planner_test OWNER planner;
\connect planner_test
CREATE EXTENSION IF NOT EXISTS postgis;
CREATE EXTENSION IF NOT EXISTS pg_trgm;
