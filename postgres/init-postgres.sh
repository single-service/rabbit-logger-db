#!/bin/bash
# ============================================================
# Запуск PostgreSQL под supervisord.
#
# Заменяет init-clickhouse.sh. Отличия от официального entrypoint postgres:
# мы НЕ используем docker-entrypoint.sh, а сами инициализируем кластер (initdb)
# при первом старте и накатываем схему. Так проще сосуществовать с supervisord
# (как у нас было с ClickHouse) и не ловить гонок на непустом томе.
#
# Скрипт стартует от ROOT (supervisord без user=): named volume монтируется
# владельцем root, поэтому сначала чиним владельца каталога данных, затем всю
# работу с БД выполняем от пользователя postgres через gosu (есть в официальном
# образе postgres).
#
# Логика:
#   * первый старт (пустой том) — initdb + createdb + схема + pg_cron
#     (через временный сервер на локальном сокете);
#   * КАЖДЫЙ старт — чистим возможный stale postmaster.pid (после kill -9
#     контейнера он остаётся и мешает старту), поднимаем реальный сервер, а
#     идемпотентный накат схемы/расписания делаем в фоне ПОСЛЕ его готовности.
#
# pg_cron подключается через shared_preload_libraries + cron.database_name.
# ============================================================
set -e

PGDATA="${PGDATA:-/var/lib/postgresql/data}"
PGBIN="$(pg_config --bindir 2>/dev/null || echo /usr/lib/postgresql/16/bin)"
export PATH="$PGBIN:$PATH"

POSTGRES_USER="${POSTGRES_USER:-qrm}"
POSTGRES_PASSWORD="${POSTGRES_PASSWORD:-postgres}"
POSTGRES_DB="${POSTGRES_DB:-rabbit_logger}"
LOG_RETENTION_DAYS="${LOG_RETENTION_DAYS:-14}"
APM_RETENTION_DAYS="${APM_RETENTION_DAYS:-7}"

# Владелец каталога данных — postgres (named volume приходит как root).
mkdir -p "$PGDATA"
chown -R postgres:postgres "$PGDATA"
chmod 700 "$PGDATA"

# Выполнить команду от пользователя postgres с нужным окружением.
as_pg() {
    gosu postgres env PATH="$PATH" PGDATA="$PGDATA" "$@"
}

# Подготовить /tmp/partitions.sql с подставленным retention, владелец postgres.
# rm перед записью: при повторном вызове файл уже принадлежит postgres (mode 600),
# и редирект от root падал бы Permission denied (root без CAP_DAC_OVERRIDE).
render_partitions() {
    rm -f /tmp/partitions.sql
    sed -e "s/__LOG_RETENTION_DAYS__/${LOG_RETENTION_DAYS}/g" \
        -e "s/__APM_RETENTION_DAYS__/${APM_RETENTION_DAYS}/g" \
        /app/postgres/partitions.sql > /tmp/partitions.sql
    chown postgres:postgres /tmp/partitions.sql
}

# ------------------------------------------------------------
# Чистим stale postmaster.pid: если контейнер был убит (kill -9), pid-файл
# остаётся и постгрес откажется стартовать ("lock file already exists").
# Сервер сейчас точно не работает (мы только что стартовали как PID процесса
# supervisord), поэтому файл заведомо устаревший — удаляем.
# ------------------------------------------------------------
if [ -f "$PGDATA/postmaster.pid" ]; then
    echo "[init-postgres] Удаляю устаревший postmaster.pid"
    rm -f "$PGDATA/postmaster.pid"
fi

# ------------------------------------------------------------
# Первый запуск: инициализируем кластер, роль и БД, накатываем схему.
# ------------------------------------------------------------
if [ ! -s "$PGDATA/PG_VERSION" ]; then
    echo "[init-postgres] Пустой том — инициализирую кластер в $PGDATA"

    # Пароль через файл. Сначала пишем (владеет root), потом отдаём postgres:
    # если chown сделать до записи, open на запись падает Permission denied
    # (root в контейнере без CAP_DAC_OVERRIDE не обходит права чужого файла).
    PWFILE="$(mktemp)"
    printf '%s' "$POSTGRES_PASSWORD" > "$PWFILE"
    chown postgres:postgres "$PWFILE"
    as_pg initdb -D "$PGDATA" -U "$POSTGRES_USER" \
        --auth-host=scram-sha-256 --pwfile="$PWFILE"
    rm -f "$PWFILE"

    {
        echo "listen_addresses = '*'"
        echo "shared_preload_libraries = 'pg_cron'"
        echo "cron.database_name = '$POSTGRES_DB'"
    } >> "$PGDATA/postgresql.conf"
    {
        echo "host all all 0.0.0.0/0 scram-sha-256"
        echo "host all all ::/0      scram-sha-256"
    } >> "$PGDATA/pg_hba.conf"

    # Временный сервер (локальный сокет) — чтобы создать БД и накатить схему.
    as_pg pg_ctl -D "$PGDATA" -o "-c listen_addresses=''" -w start
    as_pg createdb -U "$POSTGRES_USER" "$POSTGRES_DB" 2>/dev/null || true
    echo "[init-postgres] Накатываю схему (таблицы, индексы)"
    as_pg psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
        -f /app/postgres/schema.sql
    echo "[init-postgres] Настраиваю pg_cron и партиции (logs=${LOG_RETENTION_DAYS}д, apm=${APM_RETENTION_DAYS}д)"
    render_partitions
    as_pg psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
        -f /tmp/partitions.sql
    as_pg pg_ctl -D "$PGDATA" -w stop
    echo "[init-postgres] Инициализация завершена"
fi

# ------------------------------------------------------------
# КАЖДЫЙ старт: фоном дождаться готовности сервера и переприменить схему и
# расписание (идемпотентно) — на случай смены retention в env или новых
# индексов. Делаем в фоне, т.к. сам сервер запускаем через exec ниже.
# ------------------------------------------------------------
render_partitions
(
    for _ in $(seq 1 60); do
        if as_pg pg_isready -q -d "$POSTGRES_DB" -U "$POSTGRES_USER" 2>/dev/null; then
            break
        fi
        sleep 1
    done
    as_pg psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
        -f /app/postgres/schema.sql >/dev/null 2>&1 || true
    as_pg psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
        -f /tmp/partitions.sql >/dev/null 2>&1 \
        && echo "[init-postgres] Схема и расписание pg_cron переприменены" \
        || echo "[init-postgres] ПРЕДУПРЕЖДЕНИЕ: не удалось переприменить схему/расписание"
) &

# ------------------------------------------------------------
# Основной процесс: postgres на переднем плане от пользователя postgres.
# ------------------------------------------------------------
echo "[init-postgres] Запускаю PostgreSQL"
exec gosu postgres postgres -D "$PGDATA"
