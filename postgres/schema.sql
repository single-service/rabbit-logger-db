-- ============================================================
-- Схема rabbit_logger для PostgreSQL.
--
-- Заменяет ClickHouse. Ключевые решения:
--   * Таблицы ПАРТИЦИОНИРОВАНЫ по дням (RANGE по created_dt). Удаление старых
--     данных = DROP старой партиции (мгновенно, без bloat и без тяжёлого
--     DELETE на миллионах строк). Этим занимается pg_cron (см. cron.sql).
--   * Минимум индексов (у таблиц много записей, каждый индекс = цена на запись
--     и место на диске):
--       - created_dt: BTREE (created_dt DESC). Данные пишутся по возрастанию
--         времени, поэтому вставка в btree дешёвая (всегда в "конец" индекса).
--         Btree нужен, потому что типовой запрос Metabase/просмотр логов —
--         ORDER BY created_dt DESC LIMIT N. Btree по DESC отдаёт его чтением
--         индекса с конца, без сортировки и без Seq Scan по всем партициям.
--         (BRIN здесь не годится: он хорош для WHERE по диапазону, но НЕ умеет
--         отдавать отсортированный результат, поэтому ORDER BY ... DESC LIMIT на
--         нём делает Seq Scan + сортировку всех ~60 млн строк — это были те
--         самые 30-секундные запросы.)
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
-- на каждой существующей и будущей партиции. BTREE по created_dt DESC
-- (быстрый ORDER BY ... DESC LIMIT и фильтр по дате) + GIN по message.
-- ============================================================
CREATE INDEX IF NOT EXISTS logs_created_dt_btree
    ON rabbit_logger.logs USING btree (created_dt DESC);

CREATE INDEX IF NOT EXISTS logs_message_trgm
    ON rabbit_logger.logs USING gin (message gin_trgm_ops);

CREATE INDEX IF NOT EXISTS apm_created_dt_btree
    ON rabbit_logger.apm USING btree (created_dt DESC);
