from datetime import datetime
import logging
import os
import json
import queue
import threading
import time

import socket
from clickhouse_driver import Client

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

# Размер приёмного буфера сокета.
#
# По умолчанию ядро даёт ~212 КБ. Пока идёт запись в ClickHouse, из сокета
# никто не читает, и датаграммы копятся здесь. Когда буфер заполнен, ядро
# молча отбрасывает новые: UDP не подтверждает доставку, поэтому ни
# отправитель, ни получатель об этом не узнают - sendto на стороне
# приложения отдаёт все байты, а запись не доходит. Так терялись логи при
# всплесках нагрузки: одно приложение на 6 gunicorn-воркеров давало ~2200
# записей за 10 минут, и часть из них исчезала без следа.
#
# 16 МБ держат примерно 10 тысяч типовых записей по 1.5 КБ - запас на время
# записи пачки. Ядро может выдать меньше, если net.core.rmem_max ниже;
# фактический размер проверяем после установки и предупреждаем в лог.
SOCKET_RCVBUF = 16 * 1024 * 1024

# Очередь между приёмом и записью. Ограничена осознанно: если ClickHouse
# недоступен, память не должна расти до OOM. При переполнении теряем записи,
# но громко сообщаем об этом - в отличие от прежнего поведения, где потери
# были незаметны.
QUEUE_MAX_SIZE = 100_000

# Параметры пакетной вставки. ClickHouse рассчитан на пачки: отдельный INSERT
# на запись создаёт новую парт на диске, а при 22 колонках и
# min_bytes_for_wide_part=0 в схеме - по файлу на колонку. Поэтому вставка по
# одной записи была на порядок медленнее и всё это время держала приём
# закрытым.
BATCH_MAX_ROWS = 500
BATCH_MAX_DELAY = 1.0

# Печатать каждое принятое сообщение целиком (прежнее поведение). Логи с
# номенклатурой - это килобайты на запись, при включённом режиме они
# замедляют приём и забивают stdout, у которого в supervisord отключена
# ротация. По умолчанию выключено; включается переменной окружения для
# отладки.
LOG_EVERY_MESSAGE = os.environ.get("LOG_EVERY_MESSAGE", "").lower() in ("1", "true", "yes")

LOGS_INSERT_SQL = """
    INSERT INTO rabbit_logger.logs (
        uuid, created_dt, pathname, funcName, lineno, message, exc_text,
        created, filename, levelname, levelno, module, msecs, msg,
        name, process, processName, relativeCreated, stack_info,
        thread, threadName, server_name
    ) VALUES
"""

APM_INSERT_SQL = """
    INSERT INTO rabbit_logger.apm (
        uuid, func_path, func_name, exec_time,
        cpu_used, ram_used, created_dt, server_name
    ) VALUES
"""


def parse_created_dt(value):
    """Разбирает created_dt, присланный отправителем.

    Отправитель формирует его через strftime('%Y-%m-%d %H:%M:%S.%f'), но
    принимаем и вариант без миллисекунд. Если значения нет или оно нечитаемо,
    берём текущее время: лучше запись со сдвинутым временем, чем потерянная.
    Раньше отсутствующий created_dt ронял обработку на `'.' in None`, и
    датаграмма терялась целиком.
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
    """Принимает логи по UDP и пишет их в ClickHouse пачками.

    Приём и запись разделены по потокам: приёмник только читает сокет и
    кладёт разобранные сообщения в очередь, писатель набирает пачку и
    вставляет её одним запросом. Раньше это был один цикл, и на время
    INSERT'а приём останавливался - датаграммы терялись в переполненном
    буфере ядра.
    """

    def __init__(self, udp_host, udp_port, clickhouse_config):
        self.udp_host = udp_host
        self.udp_port = udp_port
        self.clickhouse_config = clickhouse_config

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
        # Ядро удваивает запрошенное значение (учитывает служебные расходы),
        # поэтому сравниваем с ним, а не с SOCKET_RCVBUF напрямую.
        if actual_rcvbuf < SOCKET_RCVBUF:
            logging.warning(
                f"Ядро выдало приёмный буфер меньше запрошенного: {actual_rcvbuf} < {SOCKET_RCVBUF}. "
                f"Поднимите net.core.rmem_max, иначе при всплесках нагрузки записи будут теряться."
            )

    def listen(self):
        threading.Thread(target=self._write_loop, name="clickhouse-writer", daemon=True).start()
        threading.Thread(target=self._stats_loop, name="stats", daemon=True).start()
        self._receive_loop()

    def _receive_loop(self):
        """Только принимает и разбирает JSON - ничего блокирующего."""
        while True:
            try:
                # 65535 - максимум, который может прийти одной датаграммой
                # (фактический предел полезной нагрузки UDP - 65507 байт).
                data, addr = self.sock.recvfrom(65535)
            except Exception as e:
                logging.error(f"Ошибка чтения из сокета: {e}")
                continue

            self.received += 1

            try:
                message = json.loads(data.decode("utf-8"))
            except Exception as e:
                self.unparsed += 1
                # Показываем начало датаграммы: по нему видно, от кого она и
                # на чём сломалась (обрезанный JSON, чужой формат, мусор).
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
                # Не на каждую запись, иначе лог превратится в поток однотипных
                # строк именно тогда, когда система и так перегружена.
                if self.dropped % 100 == 1:
                    logging.error(
                        f"Очередь переполнена ({QUEUE_MAX_SIZE}), запись отброшена. "
                        f"Всего отброшено: {self.dropped}. "
                        f"Вероятно, ClickHouse не успевает или недоступен."
                    )

    def _write_loop(self):
        """Набирает пачку и вставляет её одним запросом."""
        client = Client(**self.clickhouse_config)
        while True:
            batch = self._collect_batch()
            if not batch:
                continue

            # APM и логи идут в разные таблицы, различаются по наличию
            # exec_time - как и в прежней версии.
            logs = [m for m in batch if "exec_time" not in m]
            apm = [m for m in batch if "exec_time" in m]

            if logs:
                self._insert(client, LOGS_INSERT_SQL, [self._log_row(m) for m in logs], "logs")
            if apm:
                self._insert(client, APM_INSERT_SQL, [self._apm_row(m) for m in apm], "apm")

    def _collect_batch(self):
        """Собирает до BATCH_MAX_ROWS записей, ожидая не дольше BATCH_MAX_DELAY.

        Ограничение по времени нужно, чтобы при редком трафике записи не
        лежали в очереди в ожидании полной пачки.
        """
        batch = []
        try:
            batch.append(self.queue.get(timeout=BATCH_MAX_DELAY))
        except queue.Empty:
            return batch

        # Остаток пачки добираем без ожидания: всё, что уже пришло.
        while len(batch) < BATCH_MAX_ROWS:
            try:
                batch.append(self.queue.get_nowait())
            except queue.Empty:
                break
        return batch

    def _insert(self, client, sql, rows, table):
        try:
            client.execute(sql, rows)
            self.written += len(rows)
        except Exception as e:
            # Пачку теряем, но процесс продолжает работать: иначе одна
            # проблемная запись остановила бы приём всех остальных.
            logging.error(
                f"Не удалось вставить {len(rows)} записей в {table}: {type(e).__name__}: {e}"
            )

    def _stats_loop(self):
        """Раз в минуту печатает счётчики - по ним сразу видно, есть ли потери."""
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

    CLICKHOUSE_USER = os.environ.get("CLICKHOUSE_USER", "default")
    CLICKHOUSE_PASSWORD = os.environ.get("CLICKHOUSE_PASSWORD", "")

    CLICKHOUSE_CONFIG = {
        "host": "localhost",
        "port": 9000,
        "user": CLICKHOUSE_USER,
        "password": CLICKHOUSE_PASSWORD,
        "database": "rabbit_logger",
    }

    listener = UDPListener(UDP_HOST, UDP_PORT, CLICKHOUSE_CONFIG)
    listener.listen()
