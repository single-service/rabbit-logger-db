
Rabbit Logger Service (PostgreSQL)
==================================

Сервис хранения и обработки логов и метрик производительности (APM). Приложения
шлют записи по **UDP** (JSON), встроенный listener пачками пишет их в
**PostgreSQL**. Данные удобно визуализировать в Metabase.

> Раньше хранилищем был ClickHouse. Перешли на PostgreSQL: таблицы
> партиционированы по суткам, ретеншен — через встроенный планировщик
> **pg_cron** (мгновенный DROP старых партиций, без bloat), а по тексту
> сообщения есть полноценный поиск подстроки (GIN + pg_trgm).

Архитектура контейнера
----------------------
Один образ, внутри под supervisord:
- **postgres** — PostgreSQL 16 + расширения `pg_cron`, `pg_trgm`;
- **listener** — UDP-сервер (порт 9999), принимает JSON и пишет в БД пачками.

Схема и индексы
---------------
Схема `rabbit_logger`, таблицы `logs` и `apm`, обе `PARTITION BY RANGE (created_dt)`
по суткам (партиция `logs_YYYYMMDD`). Индексы заведены на родительской таблице
(наследуются всеми партициями):
- `created_dt` — **BRIN** (крошечный, данные пишутся по времени; быстрый фильтр
  по дате для Metabase и ретеншена);
- `logs.message` — **GIN + pg_trgm** (поиск подстроки: `message ILIKE '%...%'`).

Больше ничего не индексируется — при большом потоке записей лишние индексы
дорого стоят на вставке и по месту.

Ретеншен (pg_cron)
------------------
В БД заведены три задания pg_cron:
- `rl_ensure_partitions` (ежечасно) — создаёт партиции на сегодня/завтра;
- `rl_drop_logs` (03:10) — дропает партиции `logs` старше `LOG_RETENTION_DAYS`;
- `rl_drop_apm` (03:15) — дропает партиции `apm` старше `APM_RETENTION_DAYS`.

Посмотреть задания: `SELECT jobname, schedule, command FROM cron.job;`

Переменные окружения
--------------------
- `POSTGRES_USER` — пользователь БД (по умолчанию `qrm`).
- `POSTGRES_PASSWORD` — пароль.
- `POSTGRES_DB` — имя БД (по умолчанию `rabbit_logger`).
- `LOG_RETENTION_DAYS` — сколько суток хранить логи (по умолчанию 14).
- `APM_RETENTION_DAYS` — сколько суток хранить APM (по умолчанию 7).
- `LOG_EVERY_MESSAGE` — `1` чтобы печатать каждое принятое сообщение (отладка).

Сборка и публикация
-------------------
```bash
./build.sh       # читает .env (IMAGE_VERSION), собирает и пушит образ
```

Пример docker-compose
---------------------
```yaml
services:
  rabbit-logger:
    image: singleservice/rabbit-logger:2.0.0
    restart: always
    ports:
      - "9999:9999/udp"   # UDP-приём логов
      - "5433:5432"       # PostgreSQL (для Metabase / миграции)
    environment:
      - POSTGRES_USER=qrm
      - POSTGRES_PASSWORD=secret
      - POSTGRES_DB=rabbit_logger
      - LOG_RETENTION_DAYS=14
      - APM_RETENTION_DAYS=7
    volumes:
      - pg_logger_data:/var/lib/postgresql/data

volumes:
  pg_logger_data:
```

Metabase подключается к этой же БД: тип **PostgreSQL**, host `rabbit-logger`
(или проброшенный порт), порт `5432`, база `rabbit_logger`, логин/пароль из env.
Отдельный jar-драйвер, как для ClickHouse, больше не нужен.

Миграция данных со старого ClickHouse
-------------------------------------
Переносит последние `MIGRATE_DAYS` суток (по умолчанию 30) из старого
ClickHouse-контейнера в новый Postgres. Оба контейнера должны быть подняты,
их порты проброшены наружу (старый CH — TCP `9000`, новый PG — `5432`).

```bash
pip install -r migrate/requirements.txt

CH_HOST=127.0.0.1 CH_PORT=9003 CH_USER=qrm CH_PASSWORD=<ch_pass> \
PG_HOST=127.0.0.1 PG_PORT=5433 PG_USER=qrm PG_PASSWORD=<pg_pass> PG_DB=rabbit_logger \
MIGRATE_DAYS=30 \
python3 migrate/migrate_ch_to_pg.py
```

Вставка идемпотентна (`ON CONFLICT DO NOTHING` по `(uuid, created_dt)`), так что
скрипт можно перезапускать безопасно.

Пример SQL
----------
```sql
-- Последние записи (всегда с фильтром по дате — дешёвый BRIN):
SELECT * FROM rabbit_logger.logs
WHERE created_dt >= now() - interval '1 day'
ORDER BY created_dt DESC
LIMIT 100;

-- Поиск по тексту сообщения (использует GIN + pg_trgm):
SELECT * FROM rabbit_logger.logs
WHERE created_dt >= now() - interval '7 day'
  AND message ILIKE '%timeout%'
ORDER BY created_dt DESC
LIMIT 100;
```

Большой поток логов
-------------------
Если логов очень много (тысячи в секунду), поднимите приёмный буфер UDP на
сервере, иначе ядро начнёт молча терять датаграммы:
```bash
sudo sysctl -w net.core.rmem_max=33554432
echo 'net.core.rmem_max=33554432' | sudo tee -a /etc/sysctl.conf
```

Полезные команды
----------------
```bash
docker compose ps
docker compose logs <service>
# зайти в psql внутри контейнера:
docker compose exec rabbit-logger psql -U qrm -d rabbit_logger
```
