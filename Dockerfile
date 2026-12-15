# ============================================================
# Базовый образ — ОФИЦИАЛЬНЫЙ PostgreSQL 16.
# Раньше тут был ClickHouse; перешли на Postgres (партиционирование по дням,
# pg_cron для ретеншена, GIN-индекс для поиска по тексту сообщения).
#
# Поверх Postgres доставляем:
#   * pg_cron    — встроенный планировщик (дроп старых партиций, создание новых);
#   * python3    — для UDP-listener'а;
#   * supervisor — PID 1, держит postgres + listener.
# ============================================================
FROM postgres:16

ENV DEBIAN_FRONTEND=noninteractive

# pg_cron ставится пакетом под конкретную мажорную версию сервера (16).
# python3-psycopg2 берём системным пакетом apt: в минимальном образе postgres
# нет рабочего setuptools, и pip пытается собирать psycopg2 из исходников и
# падает. Системный пакет — готовый бинарник, нам этого достаточно.
RUN apt-get update && apt-get install -y --no-install-recommends \
    postgresql-16-cron \
    python3 \
    python3-psycopg2 \
    supervisor \
    && rm -rf /var/lib/apt/lists/*

# ==========================
# Listener + схема/партиции
# ==========================
WORKDIR /app
COPY listener/listener.py /app/
COPY postgres/ /app/postgres/

# init-скрипт запуска Postgres (initdb при первом старте + схема + pg_cron)
COPY postgres/init-postgres.sh /usr/local/bin/init-postgres.sh
RUN chmod +x /usr/local/bin/init-postgres.sh /app/postgres/init-postgres.sh

# ==========================
# Supervisor
# ==========================
RUN mkdir -p /etc/supervisor/conf.d
COPY supervisord.conf /etc/supervisor/supervisord.conf

# Том для данных Postgres
VOLUME /var/lib/postgresql/data

# Supervisor как PID 1
CMD ["/usr/bin/supervisord", "-c", "/etc/supervisor/supervisord.conf"]
