"""Где сервер хранит звук и разборы, которые приходят с телефона."""

from __future__ import annotations

import os
from pathlib import Path

# Где лежат записи. Задаётся VV_DATA_DIR: иначе рядом с программой, а в контейнере — том /data.
def records_dir() -> Path:
    """Каталог записей. Отдельная функция, потому что его нужно и разбору, и уборке оборванных сессий."""
    return Path(os.environ.get('VV_DATA_DIR') or './data') / 'audio'


class Records:
    """Что нужно разбору: найти запись сессии на диске."""

    def root(self) -> Path:
        return records_dir()
