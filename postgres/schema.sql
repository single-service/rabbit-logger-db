-- ============================================================
-- Схема rabbit_logger для PostgreSQL.
--
-- Заменяет ClickHouse. Ключевые решения:
--   * Таблицы ПАРТИЦИОНИРОВАНЫ по дням (RANGE по created_dt). Удаление старых
--     данных = DROP старой партиции (мгновенно, без bloat и без тяжёлого
--     DELETE на миллионах строк). Этим занимается pg_cron (см. cron.sql).
--   * Минимум индексов (у таблиц много записей, каждый индекс = цена на запись
--     и место на диске):
--       - created_dt: BRIN. Данные пишутся по возрастанию времени, поэтому BRIN
--         крошечный (десятки КБ на партицию) и быстро отсекает по диапазону дат
--         — именно то, что нужно Metabase (фильтр по дате) и ретеншену.
--       - logs.message: GIN + pg_trgm. Единственный "тяжёлый" индекс, осознанно:
--         нужен поиск подстроки по тексту сообщения (ILIKE '%...%').
--     Больше ничего не индексируем (uuid, levelname, server_name и пр.).
-- ============================================================

CREATE SCHEMA IF NOT EXISTS rabbit_logger;

-- pg_trgm нужен для GIN-индекса по message (поиск подстроки / ILIKE).
CREATE EXTENSION IF NOT EXISTS pg_trgm;

-- ============================================================
-- logs — родительская партиционированная таблица.
-- Типы под то, что реально шлёт отправитель (см. listener._log_row):
--   created_dt — метка времени (partition key, NOT NULL — требование RANGE).
--   lineno     — число (в CH был Int32).
--   created/msecs — float (CH Float64).
--   остальное  — текст (в CH levelno/process/thread были String, оставляем text).
-- Партиционируем по created_dt. PRIMARY KEY в партиционированной таблице обязан
-- включать ключ партиционирования, поэтому делаем (uuid, created_dt).
-- ============================================================
CREATE TABLE IF NOT EXISTS rabbit_logger.logs
(
    uuid             text        NOT NULL,
    created_dt       timestamp   NOT NULL,
    pathname         text,
    "funcName"       text,
    lineno           integer,
    message          text,
    exc_text         text,
    created          double precision,
    filename         text,
    levelname        text,
    levelno          text,
    module           text,
    msecs            double precision,
    msg              text,
    name             text,
    process          text,
    "processName"    text,
    "relativeCreated" text,
    stack_info       text,
    thread           text,
    "threadName"     text,
    server_name      text,
    PRIMARY KEY (uuid, created_dt)
) PARTITION BY RANGE (created_dt);

-- ============================================================
-- apm — родительская партиционированная таблица.
-- ============================================================
CREATE TABLE IF NOT EXISTS rabbit_logger.apm
(
    uuid        text        NOT NULL,
    func_path   text,
    func_name   text,
    exec_time   double precision,
    cpu_used    double precision,
    ram_used    double precision,
    created_dt  timestamp   NOT NULL,
    server_name text,
    PRIMARY KEY (uuid, created_dt)
) PARTITION BY RANGE (created_dt);

-- ============================================================
-- Индексы объявляем на РОДИТЕЛЬСКОЙ таблице — Postgres автоматически заводит их
-- на каждой существующей и будущей партиции. BRIN по created_dt + GIN по message.
-- ============================================================
CREATE INDEX IF NOT EXISTS logs_created_dt_brin
    ON rabbit_logger.logs USING brin (created_dt);

CREATE INDEX IF NOT EXISTS logs_message_trgm
    ON rabbit_logger.logs USING gin (message gin_trgm_ops);

CREATE INDEX IF NOT EXISTS apm_created_dt_brin
    ON rabbit_logger.apm USING brin (created_dt);
