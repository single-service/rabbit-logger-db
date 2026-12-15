#!/usr/bin/env python3
# ============================================================
# Перенос данных из старого ClickHouse в новый PostgreSQL.
#
# Запускать ЛОКАЛЬНО (на сервере), когда оба контейнера подняты:
#   * старый rabbit-logger (ClickHouse) — читаем из него;
#   * новый  rabbit-logger (Postgres)  — пишем в него.
#
# Копируем ТОЛЬКО последние MIGRATE_DAYS суток (по умолчанию 30): всё, что
# старше, всё равно уйдёт по ретеншену (logs=14д, apm=7д), поэтому переносить
# 51М строк целиком смысла нет.
#
# Читаем из ClickHouse порциями по дате (partition-friendly, не грузим всё в
# память) и льём в Postgres через execute_values пачками. Партиции в Postgres
# досоздаются функцией rabbit_logger.ensure_partition по каждой дате.
#
# Пример запуска:
#   pip install -r migrate/requirements.txt
#   CH_HOST=127.0.0.1 CH_PORT=9003 CH_USER=qrm CH_PASSWORD=... \
#   PG_HOST=127.0.0.1 PG_PORT=5433 PG_USER=qrm PG_PASSWORD=... PG_DB=rabbit_logger \
#   MIGRATE_DAYS=30 python3 migrate/migrate_ch_to_pg.py
#
# Порты: старый CH наружу отдаёт 9003->9000 (TCP). Новый Postgres пробросьте
# на отдельный порт, напр. 5433->5432, см. docker-compose.
# ============================================================
import os
import sys
import logging
from datetime import date, timedelta

from clickhouse_driver import Client
import psycopg2
from psycopg2.extras import execute_values

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
log = logging.getLogger("migrate")

# ---- ClickHouse (источник) ----
CH = dict(
    host=os.getenv("CH_HOST", "127.0.0.1"),
    port=int(os.getenv("CH_PORT", "9003")),   # проброшенный наружу TCP-порт старого контейнера
    user=os.getenv("CH_USER", "qrm"),
    password=os.getenv("CH_PASSWORD", ""),
    database=os.getenv("CH_DB", "rabbit_logger"),
)

# ---- PostgreSQL (приёмник) ----
PG = dict(
    host=os.getenv("PG_HOST", "127.0.0.1"),
    port=int(os.getenv("PG_PORT", "5433")),    # проброшенный наружу порт нового контейнера
    user=os.getenv("PG_USER", "qrm"),
    password=os.getenv("PG_PASSWORD", ""),
    dbname=os.getenv("PG_DB", "rabbit_logger"),
)

MIGRATE_DAYS = int(os.getenv("MIGRATE_DAYS", "30"))
BATCH = int(os.getenv("MIGRATE_BATCH", "5000"))

# Колонки в том же порядке, что в SELECT из CH и в INSERT в PG.
LOGS_COLS = [
    "uuid", "created_dt", "pathname", "funcName", "lineno", "message", "exc_text",
    "created", "filename", "levelname", "levelno", "module", "msecs", "msg",
    "name", "process", "processName", "relativeCreated", "stack_info",
    "thread", "threadName", "server_name",
]
APM_COLS = [
    "uuid", "func_path", "func_name", "exec_time",
    "cpu_used", "ram_used", "created_dt", "server_name",
]

# В Postgres смешанный регистр колонок требует кавычек.
def _pg_col(c):
    return f'"{c}"' if c != c.lower() else c

LOGS_INSERT = (
    f'INSERT INTO rabbit_logger.logs ({", ".join(_pg_col(c) for c in LOGS_COLS)}) '
    f'VALUES %s ON CONFLICT DO NOTHING'
)
APM_INSERT = (
    f'INSERT INTO rabbit_logger.apm ({", ".join(_pg_col(c) for c in APM_COLS)}) '
    f'VALUES %s ON CONFLICT DO NOTHING'
)


def migrate_table(ch, pg, table, cols, insert_sql):
    """Переносит одну таблицу по суткам за последние MIGRATE_DAYS дней."""
    today = date.today()
    start = today - timedelta(days=MIGRATE_DAYS)
    col_list = ", ".join(f"`{c}`" for c in cols)

    total = 0
    d = start
    while d <= today:
        day_next = d + timedelta(days=1)
        # Создаём партицию в Postgres под этот день заранее.
        with pg.cursor() as cur:
            cur.execute("SELECT rabbit_logger.ensure_partition(%s, %s)", (table, d.isoformat()))
        pg.commit()

        # Тянем из CH данные за сутки потоком (settings — чтобы не упереться в память CH).
        query = (
            f"SELECT {col_list} FROM rabbit_logger.{table} "
            f"WHERE created_dt >= %(d)s AND created_dt < %(dn)s"
        )
        rows_iter = ch.execute_iter(
            query,
            {"d": d.isoformat(), "dn": day_next.isoformat()},
            settings={"max_block_size": BATCH},
        )

        day_count = 0
        buf = []
        for row in rows_iter:
            buf.append(row)
            if len(buf) >= BATCH:
                day_count += _flush(pg, insert_sql, buf)
                buf = []
        if buf:
            day_count += _flush(pg, insert_sql, buf)

        if day_count:
            log.info(f"[{table}] {d}: перенесено {day_count}")
        total += day_count
        d = day_next

    log.info(f"[{table}] ИТОГО перенесено {total} строк за {MIGRATE_DAYS} дней")
    return total


def _flush(pg, insert_sql, rows):
    with pg.cursor() as cur:
        execute_values(cur, insert_sql, rows, page_size=1000)
    pg.commit()
    return len(rows)


def main():
    log.info(
        f"Миграция ClickHouse({CH['host']}:{CH['port']}) -> "
        f"Postgres({PG['host']}:{PG['port']}/{PG['dbname']}), последние {MIGRATE_DAYS} дней"
    )
    ch = Client(**CH)
    pg = psycopg2.connect(**PG)
    try:
        # Проверка связи с обеими БД до начала.
        ch.execute("SELECT 1")
        with pg.cursor() as cur:
            cur.execute("SELECT 1")

        migrate_table(ch, pg, "logs", LOGS_COLS, LOGS_INSERT)
        migrate_table(ch, pg, "apm", APM_COLS, APM_INSERT)
        log.info("Готово.")
    finally:
        pg.close()


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log.error(f"Миграция прервана: {type(e).__name__}: {e}")
        sys.exit(1)
