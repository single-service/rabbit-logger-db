from datetime import datetime
import logging
import os
import json
import queue
import threading
import time

import socket
import psycopg2
from psycopg2.extras import execute_values

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

# Размер приёмного буфера сокета.
#
# По умолчанию ядро даёт ~212 КБ. Пока идёт запись в БД, из сокета никто не
# читает, и датаграммы копятся здесь. Когда буфер заполнен, ядро молча
# отбрасывает новые: UDP не подтверждает доставку, поэтому ни отправитель, ни
# получатель об этом не узнают. Так терялись логи при всплесках нагрузки.
#
# 16 МБ держат примерно 10 тысяч типовых записей по 1.5 КБ - запас на время
# записи пачки. Ядро может выдать меньше, если net.core.rmem_max ниже;
# фактический размер проверяем после установки и предупреждаем в лог.
SOCKET_RCVBUF = 16 * 1024 * 1024

# Очередь между приёмом и записью. Ограничена осознанно: если БД недоступна,
# память не должна расти до OOM. При переполнении теряем записи, но громко
# сообщаем об этом.
QUEUE_MAX_SIZE = 100_000

# Параметры пакетной вставки. Postgres на пачке через execute_values на порядки
# быстрее, чем по одной строке (один round-trip и один разбор запроса).
BATCH_MAX_ROWS = 500
BATCH_MAX_DELAY = 1.0

# Печатать каждое принятое сообщение целиком (для отладки). По умолчанию
# выключено: логи с номенклатурой — килобайты на запись, забивают stdout.
LOG_EVERY_MESSAGE = os.environ.get("LOG_EVERY_MESSAGE", "").lower() in ("1", "true", "yes")

# Колонки в порядке вставки. "funcName"/"processName"/"relativeCreated"/
# "threadName" в Postgres пишем с кавычками, т.к. есть заглавные буквы.
LOGS_COLUMNS = (
    'uuid', 'created_dt', 'pathname', '"funcName"', 'lineno', 'message', 'exc_text',
    'created', 'filename', 'levelname', 'levelno', 'module', 'msecs', 'msg',
    'name', 'process', '"processName"', '"relativeCreated"', 'stack_info',
    'thread', '"threadName"', 'server_name',
)
LOGS_INSERT_SQL = (
    f'INSERT INTO rabbit_logger.logs ({", ".join(LOGS_COLUMNS)}) VALUES %s '
    'ON CONFLICT DO NOTHING'
)

APM_COLUMNS = (
    'uuid', 'func_path', 'func_name', 'exec_time',
    'cpu_used', 'ram_used', 'created_dt', 'server_name',
)
APM_INSERT_SQL = (
    f'INSERT INTO rabbit_logger.apm ({", ".join(APM_COLUMNS)}) VALUES %s '
    'ON CONFLICT DO NOTHING'
)


def parse_created_dt(value):
    """Разбирает created_dt, присланный отправителем.

    Отправитель формирует его через strftime('%Y-%m-%d %H:%M:%S.%f'), но
    принимаем и вариант без миллисекунд. Если значения нет или оно нечитаемо,
    берём текущее время: лучше запись со сдвинутым временем, чем потерянная.
    """
    if not value:
        return datetime.now()
    try:
        if '.' in value:
            return datetime.strptime(value, "%Y-%m-%d %H:%M:%S.%f")
        return datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        logging.warning(f"Не удалось разобрать created_dt: {value!r}, подставляем текущее время")
        return datetime.now()


class UDPListener:
    """Принимает логи по UDP и пишет их в PostgreSQL пачками.

    Приём и запись разделены по потокам: приёмник только читает сокет и кладёт
    разобранные сообщения в очередь, писатель набирает пачку и вставляет её
    одним execute_values. Раньше это был один цикл, и на время INSERT'а приём
    останавливался — датаграммы терялись в переполненном буфере ядра.
    """

    def __init__(self, udp_host, udp_port, pg_config):
        self.udp_host = udp_host
        self.udp_port = udp_port
        self.pg_config = pg_config

        self.queue = queue.Queue(maxsize=QUEUE_MAX_SIZE)
        self.received = 0
        self.written = 0
        self.dropped = 0
        self.unparsed = 0

        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, SOCKET_RCVBUF)
        actual_rcvbuf = self.sock.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF)
        self.sock.bind((self.udp_host, self.udp_port))

        logging.info(
            f"UDP Listener запущен на {self.udp_host}:{self.udp_port}, "
            f"приёмный буфер: {actual_rcvbuf} байт, пачка до {BATCH_MAX_ROWS} записей "
            f"или {BATCH_MAX_DELAY} с"
        )
        if actual_rcvbuf < SOCKET_RCVBUF:
            logging.warning(
                f"Ядро выдало приёмный буфер меньше запрошенного: {actual_rcvbuf} < {SOCKET_RCVBUF}. "
                f"Поднимите net.core.rmem_max, иначе при всплесках нагрузки записи будут теряться."
            )

    def listen(self):
        threading.Thread(target=self._write_loop, name="pg-writer", daemon=True).start()
        threading.Thread(target=self._stats_loop, name="stats", daemon=True).start()
        self._receive_loop()

    def _receive_loop(self):
        """Только принимает и разбирает JSON — ничего блокирующего."""
        while True:
            try:
                # 65535 — максимум одной датаграммой (предел полезной нагрузки
                # UDP — 65507 байт).
                data, addr = self.sock.recvfrom(65535)
            except Exception as e:
                logging.error(f"Ошибка чтения из сокета: {e}")
                continue

            self.received += 1

            try:
                message = json.loads(data.decode("utf-8"))
            except Exception as e:
                self.unparsed += 1
                logging.error(
                    f"Не удалось разобрать датаграмму от {addr} ({len(data)} байт): "
                    f"{type(e).__name__}: {e}; начало: {data[:200]!r}"
                )
                continue

            if LOG_EVERY_MESSAGE:
                logging.info(f"Получено сообщение от {addr}: {message}")

            try:
                self.queue.put_nowait(message)
            except queue.Full:
                self.dropped += 1
                if self.dropped % 100 == 1:
                    logging.error(
                        f"Очередь переполнена ({QUEUE_MAX_SIZE}), запись отброшена. "
                        f"Всего отброшено: {self.dropped}. "
                        f"Вероятно, PostgreSQL не успевает или недоступен."
                    )

    def _connect(self):
        """Создаёт подключение к Postgres с автокоммитом (вставки идемпотентны)."""
        conn = psycopg2.connect(**self.pg_config)
        conn.autocommit = True
        return conn

    def _write_loop(self):
        """Набирает пачку и вставляет её одним запросом. При разрыве —
        переподключается, пачку возвращает в очередь не пытаемся (теряем её, но
        громко логируем), чтобы не зациклиться на ядовитой записи."""
        conn = None
        while True:
            batch = self._collect_batch()
            if not batch:
                continue

            # APM и логи идут в разные таблицы, различаются по наличию exec_time.
            logs = [m for m in batch if "exec_time" not in m]
            apm = [m for m in batch if "exec_time" in m]

            try:
                if conn is None or conn.closed:
                    conn = self._connect()
                if logs:
                    self._insert(conn, LOGS_INSERT_SQL,
                                 [self._log_row(m) for m in logs], "logs")
                if apm:
                    self._insert(conn, APM_INSERT_SQL,
                                 [self._apm_row(m) for m in apm], "apm")
            except (psycopg2.OperationalError, psycopg2.InterfaceError) as e:
                logging.error(f"Потеряно соединение с PostgreSQL: {type(e).__name__}: {e}")
                try:
                    if conn is not None:
                        conn.close()
                except Exception:
                    pass
                conn = None
                time.sleep(1)

    def _collect_batch(self):
        """Собирает до BATCH_MAX_ROWS записей, ожидая не дольше BATCH_MAX_DELAY."""
        batch = []
        try:
            batch.append(self.queue.get(timeout=BATCH_MAX_DELAY))
        except queue.Empty:
            return batch

        while len(batch) < BATCH_MAX_ROWS:
            try:
                batch.append(self.queue.get_nowait())
            except queue.Empty:
                break
        return batch

    def _insert(self, conn, sql, rows, table):
        try:
            with conn.cursor() as cur:
                execute_values(cur, sql, rows)
            self.written += len(rows)
        except (psycopg2.OperationalError, psycopg2.InterfaceError):
            # Разрыв соединения пробрасываем наверх — там переподключение.
            raise
        except psycopg2.Error as e:
            # Нет партиции под дату строки (created_dt вне вчера/сегодня/завтра)
            # -> SQLSTATE 23514 check_violation "no partition of relation ... found".
            # На него досоздаём партиции и пробуем ещё раз; прочие ошибки — ниже.
            if getattr(e, "pgcode", None) == "23514":
                conn.rollback()
                logging.warning(f"Нет партиции для {table}, досоздаю: {e}")
                try:
                    with conn.cursor() as cur:
                        cur.execute("SELECT rabbit_logger.ensure_partitions()")
                    with conn.cursor() as cur:
                        execute_values(cur, sql, rows)
                    self.written += len(rows)
                except Exception as e2:
                    logging.error(
                        f"Не удалось вставить {len(rows)} записей в {table} после досоздания партиций: "
                        f"{type(e2).__name__}: {e2}"
                    )
            else:
                try:
                    conn.rollback()
                except Exception:
                    pass
                logging.error(
                    f"Не удалось вставить {len(rows)} записей в {table}: {type(e).__name__}: {e}"
                )
        except Exception as e:
            # Пачку теряем, но процесс продолжает работать.
            try:
                conn.rollback()
            except Exception:
                pass
            logging.error(
                f"Не удалось вставить {len(rows)} записей в {table}: {type(e).__name__}: {e}"
            )

    def _stats_loop(self):
        """Раз в минуту печатает счётчики — по ним сразу видно, есть ли потери."""
        while True:
            time.sleep(60)
            logging.info(
                f"Статистика: принято {self.received}, записано {self.written}, "
                f"отброшено {self.dropped}, не разобрано {self.unparsed}, "
                f"в очереди {self.queue.qsize()}"
            )

    @staticmethod
    def _log_row(message):
        return (
            message.get("uuid"),
            parse_created_dt(message.get("created_dt")),
            message.get("pathname"),
            message.get("funcName"),
            message.get("lineno"),
            message.get("message"),
            message.get("exc_text"),
            message.get("created"),
            message.get("filename"),
            message.get("levelname"),
            message.get("levelno"),
            message.get("module"),
            message.get("msecs"),
            message.get("msg"),
            message.get("name"),
            message.get("process"),
            message.get("processName"),
            message.get("relativeCreated"),
            message.get("stack_info"),
            message.get("thread"),
            message.get("threadName"),
            message.get("server_name"),
        )

    @staticmethod
    def _apm_row(message):
        return (
            message.get("uuid"),
            message.get("func_path"),
            message.get("func_name"),
            message.get("exec_time"),
            message.get("cpu_used"),
            message.get("ram_used"),
            parse_created_dt(message.get("created_dt")),
            message.get("server_name"),
        )


if __name__ == "__main__":
    UDP_HOST = "0.0.0.0"
    UDP_PORT = 9999

    PG_CONFIG = {
        "host": os.environ.get("POSTGRES_HOST", "localhost"),
        "port": int(os.environ.get("POSTGRES_PORT", 5432)),
        "user": os.environ.get("POSTGRES_USER", "qrm"),
        "password": os.environ.get("POSTGRES_PASSWORD", ""),
        "dbname": os.environ.get("POSTGRES_DB", "rabbit_logger"),
        # Приложение переживает рестарт БД: короткий connect_timeout, чтобы
        # писатель быстро узнавал о недоступности и уходил в переподключение.
        "connect_timeout": 5,
    }

    listener = UDPListener(UDP_HOST, UDP_PORT, PG_CONFIG)
    listener.listen()
