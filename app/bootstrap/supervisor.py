"""Starts the existing bot launcher and the API, with coordinated shutdown."""
import os
import signal
import subprocess
import sys
import time

from app import config as cfg
from app import runtime
from app.bootstrap import lifecycle

# HTTP API не нужны BOT_TOKEN/TELEGRAM_USER_ID: они остаются только у launcher.
MINER_API_ENV = runtime.API_ENV


def main():
    lifecycle.set_private_umask()

    from app.infrastructure.storage import Storage
    Storage(runtime.bot_db())

    from app.services import profiles
    with profiles.lock():
        profiles.recover()

    state = lifecycle.StopState()
    lifecycle.install_stop_signals(state.handle)
    result = 1

    with lifecycle.supervise_children(12) as children:
        # launcher получает только нужные ему переменные: он сам фильтрует
        # окружение для collector и Telegram-бота.
        children.append(
            subprocess.Popen(
                [sys.executable, '-u', '-m', 'app.bootstrap.launcher'],
                env=runtime.role_env('launcher'),
            )
        )
        children.append(
            subprocess.Popen(
                [sys.executable, '-u', '-m', 'app.interfaces.http.server'],
                env=runtime.filtered_env(MINER_API_ENV),
            )
        )
        while (not state.stopping
               and all(child.poll() is None for child in children)):
            time.sleep(0.25)
        result = 0 if state.stopping else 1
        if not state.stopping:
            print(cfg.SUPERVISOR_STOPPED, flush=True)
    raise SystemExit(result)


if __name__ == '__main__':
    main()
