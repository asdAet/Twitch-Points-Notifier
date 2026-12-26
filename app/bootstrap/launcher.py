"""Запускает бота и сборщик в одном контейнере."""

import os
import signal
import subprocess
import sys
import time

from app import config as cfg
from app import runtime
from app.bootstrap import lifecycle

# Сборщику не нужны токены Telegram и ключ API.
COLLECTOR_ENV = runtime.COLLECTOR_ENV
# Telegram-боту нужны только его токен, БД и настройки майнера; API-ключ остаётся у HTTP API.
BOT_ENV = runtime.TELEGRAM_ENV


def main():
    lifecycle.set_private_umask()

    def stop(signum, frame):
        raise SystemExit(0)

    with lifecycle.supervise_children(10) as children:
        lifecycle.install_stop_signals(stop)
        children.append(
            subprocess.Popen(
                [sys.executable, "-u", "-m", "app.services.collector"],
                env=runtime.filtered_env(COLLECTOR_ENV),
            )
        )
        children.append(
            subprocess.Popen(
                [sys.executable, "-u", "-m", "app.interfaces.telegram.main"],
                env=runtime.filtered_env(BOT_ENV),
            )
        )

        while all(process.poll() is None for process in children):
            time.sleep(1)

        print(
            cfg.STARTER_PROCESS_EXITED,
            flush=True,
        )
        raise SystemExit(1)


if __name__ == '__main__':
    main()
