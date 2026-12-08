# Запускает PlantUML на той же машине, где работает приложение.
import atexit
import logging
import os
import subprocess
from pathlib import Path
from queue import Empty, Queue
from threading import Lock, Thread
from typing import TextIO
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from uml import PlantUML, RendererUnavailable

LOGGER = logging.getLogger(__name__)
JAVA_ENV_KEYS = ("PATH", "SYSTEMROOT", "WINDIR", "TMP", "TEMP", "TMPDIR", "LANG", "LC_ALL")


# Использует тот же клиент HTTP, что и публичный сервер, но самостоятельно запускает PicoWeb.
class LocalPlantUML(PlantUML):
    # Запоминает путь к JAR. Сетевой адрес ограничен текущей машиной, порт выберет система.
    def __init__(self, url: str, timeout: float, jar: Path):
        super().__init__(url, timeout)
        endpoint = urlsplit(url)
        # Автоматический режим принимает только локальный базовый адрес PicoWeb.
        if endpoint.scheme != "http" or endpoint.netloc != "127.0.0.1" or endpoint.path != "/plantuml":
            raise ValueError("Для автоматического запуска укажите http://127.0.0.1/plantuml.")
        self.jar = jar
        self._process: subprocess.Popen | None = None
        self._lock = Lock()
        self._opener = build_opener(ProxyHandler({}))
        atexit.register(self.close)

    # Отправляет запрос напрямую на локальный порт, даже если на машине настроен HTTP-прокси.
    def _open(self, request: Request):
        return self._opener.open(request, timeout=self.timeout)

    # При первом запросе запускает сервер. Последующие запросы используют тот же процесс.
    def render(self, source: str) -> bytes:
        self._ensure_running()
        return super().render(source)

    # Освобождает порт при завершении приложения.
    def close(self) -> None:
        with self._lock:
            self._stop_process()

    # Завершает только процесс, который запустило это приложение.
    def _stop_process(self) -> None:
        process, self._process = self._process, None
        # Если сервер не запущен или уже завершился, ничего останавливать не нужно.
        if process is None or process.poll() is not None:
            return
        process.terminate()
        # Даём Java время завершиться. Принудительно закрываем процесс, если он задержался.
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()

    # Запуск защищён блокировкой, чтобы одновременные запросы не создали два процесса.
    def _ensure_running(self) -> None:
        with self._lock:
            # Если свой сервер ещё работает, используем его сразу.
            if self._process is not None and self._process.poll() is None:
                return

            # Передаём Java только настройки системы. Ключ OpenAI и пароль остаются в Python.
            java_env = {name: os.environ[name] for name in JAVA_ENV_KEYS if name in os.environ}
            try:
                # Сначала проверяем, что JAR находится рядом с приложением.
                if not self.jar.is_file():
                    raise FileNotFoundError("plantuml.jar")
                # Профиль SANDBOX запрещает диаграммам читать файлы сервера и обращаться к URL.
                # Порт 0 просит систему выбрать свободный порт. PicoWeb сообщает его после запуска.
                self._process = subprocess.Popen(
                    ["java", "-Djava.awt.headless=true", "-DPLANTUML_SECURITY_PROFILE=SANDBOX",
                     "-jar", str(self.jar), "-picoweb:0:127.0.0.1"],
                    env=java_env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    encoding="utf-8",
                    errors="replace",
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                port = self._wait_for_port(self._process)
                self.url = f"http://127.0.0.1:{port}/plantuml"
            # При сбое запуска записываем причину в журнал и используем штатное сообщение об ошибке.
            except (OSError, RuntimeError) as error:
                LOGGER.warning("PlantUML PicoWeb startup failed: %s", error)
                self._stop_process()
                raise RendererUnavailable from None

    # Ждёт сообщение о выбранном порте. Чтение выполняется отдельно, чтобы ожидание можно было ограничить.
    def _wait_for_port(self, process: subprocess.Popen) -> int:
        ready: Queue[int | None] = Queue()
        Thread(target=self._read_startup, args=(process.stderr, ready), daemon=True).start()
        try:
            port = ready.get(timeout=15)
        except Empty:
            raise TimeoutError("PicoWeb did not report its port within 15 seconds") from None
        # Если Java завершилась до сообщения о порте, запуск не удался.
        if port is None:
            raise RuntimeError(f"Java exit code {process.poll()}")
        return port

    # Берёт из вывода Java только номер порта и дочитывает остальное, чтобы поток вывода не заполнился.
    @staticmethod
    def _read_startup(output: TextIO, ready: Queue[int | None]) -> None:
        reported = False
        with output:
            # Получаем строки вывода, пока процесс Java работает.
            for line in output:
                # Передаём первое сообщение PicoWeb о выбранном порте.
                if not reported and line.startswith("webPort="):
                    ready.put(int(line.removeprefix("webPort=").strip()))
                    reported = True
        # Если вывод закончился до подтверждения запуска, сообщаем об этом ожидающему потоку.
        if not reported:
            ready.put(None)
