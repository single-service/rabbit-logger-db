-- ============================================================
-- Управление партициями и ретеншеном через ВСТРОЕННЫЙ планировщик pg_cron.
--
-- Идея: таблицы logs/apm бьются на суточные партиции. Две задачи pg_cron:
--   1) ensure_partitions — заранее создаёт партиции на сегодня/завтра
--      (чтобы вставка не падала на отсутствии партиции на стыке суток);
--   2) drop_old_partitions — дропает партиции старше retention. DROP суточной
--      партиции мгновенный и не оставляет bloat, в отличие от DELETE.
--
-- Значения LOG_RETENTION_DAYS / APM_RETENTION_DAYS подставляются при старте
-- контейнера (init-postgres.sh через envsubst), по умолчанию 14 и 7.
-- ============================================================

CREATE EXTENSION IF NOT EXISTS pg_cron;

-- ------------------------------------------------------------
-- Создать суточную партицию таблицы schema.tbl на дату d, если её ещё нет.
-- Имя партиции: <tbl>_YYYYMMDD. Границы [d, d+1).
-- ------------------------------------------------------------
CREATE OR REPLACE FUNCTION rabbit_logger.ensure_partition(tbl text, d date)
RETURNS void
LANGUAGE plpgsql
AS $$
DECLARE
    part_name text := format('%s_%s', tbl, to_char(d, 'YYYYMMDD'));
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'rabbit_logger' AND c.relname = part_name
    ) THEN
        EXECUTE format(
            'CREATE TABLE rabbit_logger.%I PARTITION OF rabbit_logger.%I '
            || 'FOR VALUES FROM (%L) TO (%L)',
            part_name, tbl, d::text, (d + 1)::text
        );
    END IF;
END;
$$;

-- ------------------------------------------------------------
-- Гарантировать партиции на вчера/сегодня/завтра для обеих таблиц.
-- Вчера — на случай, если контейнер стоял и первая запись за прошлые сутки.
-- ------------------------------------------------------------
CREATE OR REPLACE FUNCTION rabbit_logger.ensure_partitions()
RETURNS void
LANGUAGE plpgsql
AS $$
DECLARE
    tbl text;
    d   date;
BEGIN
    FOREACH tbl IN ARRAY ARRAY['logs', 'apm'] LOOP
        FOR d IN SELECT generate_series(
                     (current_date - 1),
                     (current_date + 1),
                     interval '1 day')::date
        LOOP
            PERFORM rabbit_logger.ensure_partition(tbl, d);
        END LOOP;
    END LOOP;
END;
$$;

-- ------------------------------------------------------------
-- Дропнуть партиции таблицы tbl, чья верхняя граница <= cutoff.
-- Имя партиции кодирует дату начала; дропаем если начало < cutoff.
-- ------------------------------------------------------------
CREATE OR REPLACE FUNCTION rabbit_logger.drop_old_partitions(tbl text, retention_days integer)
RETURNS void
LANGUAGE plpgsql
AS $$
DECLARE
    cutoff date := current_date - retention_days;
    r      record;
    part_date date;
BEGIN
    FOR r IN
        SELECT c.relname
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'rabbit_logger'
          AND c.relkind = 'r'
          AND c.relname ~ ('^' || tbl || '_[0-9]{8}$')
    LOOP
        part_date := to_date(right(r.relname, 8), 'YYYYMMDD');
        IF part_date < cutoff THEN
            EXECUTE format('DROP TABLE IF EXISTS rabbit_logger.%I', r.relname);
            RAISE NOTICE 'Dropped old partition %', r.relname;
        END IF;
    END LOOP;
END;
$$;

-- Партиции на сейчас — чтобы listener мог писать сразу после старта.
SELECT rabbit_logger.ensure_partitions();

-- ------------------------------------------------------------
-- Планировщик pg_cron.
-- unschedule прежних задач с теми же именами делает скрипт идемпотентным
-- (можно переналивать схему без дублей заданий).
-- ------------------------------------------------------------
SELECT cron.unschedule(jobid) FROM cron.job
WHERE jobname IN ('rl_ensure_partitions', 'rl_drop_logs', 'rl_drop_apm');

-- Каждый час досоздаём будущие партиции (с запасом; на стыке суток важно).
SELECT cron.schedule(
    'rl_ensure_partitions', '0 * * * *',
    $cmd$ SELECT rabbit_logger.ensure_partitions(); $cmd$
);

-- Раз в сутки (03:10) дропаем старые партиции по retention.
-- __LOG_RETENTION_DAYS__ / __APM_RETENTION_DAYS__ подставит init-postgres.sh.
SELECT cron.schedule(
    'rl_drop_logs', '10 3 * * *',
    $cmd$ SELECT rabbit_logger.drop_old_partitions('logs', __LOG_RETENTION_DAYS__); $cmd$
);

SELECT cron.schedule(
    'rl_drop_apm', '15 3 * * *',
    $cmd$ SELECT rabbit_logger.drop_old_partitions('apm', __APM_RETENTION_DAYS__); $cmd$
);
