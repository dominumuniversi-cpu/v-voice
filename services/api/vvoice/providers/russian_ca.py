"""Доверенные корневые сертификаты России.

Службы Сбера и часть служб Яндекса подписаны корнем Минцифры, которого нет в стандартном наборе
Python. Без него любая попытка соединения падает на проверке сертификата — и человек видит
«служба недоступна», хотя ключ и адрес верные.

Порядок такой: сначала пробуем обычную проверку (вдруг сертификаты в системе есть), и только
при отказе по цепочке добавляем корень Минцифры. Корень скачивается с официального адреса
Минцифры и кэшируется в каталоге данных; подменять проверку сертификата мы не будем никогда.
"""

from __future__ import annotations

import os
import ssl
import urllib.request

# Официальный адрес корневого сертификата Минцифры (он же входит в «Рут-сертификаты» для госуслуг).
ROOT_URL = 'https://gu-st.ru/content/lending/russian_trusted_root_ca_pem.crt'
ROOT_FILE = 'russian_trusted_root.pem'


def data_dir() -> str:
    """Куда кладём скачанный корень: каталог данных сервера, он живёт в томе."""
    return os.environ.get('VV_DATA_DIR') or '/data'


def cached_root() -> str | None:
    """Уже скачанный корень или None."""
    path = os.path.join(data_dir(), 'certs', ROOT_FILE)
    try:
        with open(path, 'rb') as handle:
            return path if handle.read().lstrip().startswith(b'-----BEGIN') else None
    except OSError:
        return None


def fetch_root(timeout: float = 20.0) -> str | None:
    """Скачивает корень Минцифры. Нет сети или не отдал сертификат — возвращаем None."""
    try:
        with urllib.request.urlopen(ROOT_URL, timeout=timeout) as response:
            body = response.read()
    except Exception:  # noqa: BLE001 — отсутствие корня не должно ронять разбор
        return None
    if b'BEGIN CERTIFICATE' not in body:
        return None
    folder = os.path.join(data_dir(), 'certs')
    try:
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, ROOT_FILE)
        with open(path, 'wb') as handle:
            handle.write(body)
        return path
    except OSError:
        return None


def russian_context() -> ssl.SSLContext:
    """Контекст с корнем Минцифры рядом с обычными корнями. Проверка сертификата остаётся включённой."""
    path = cached_root() or fetch_root()
    context = ssl.create_default_context()
    if path:
        try:
            context.load_verify_locations(cafile=path)
        except ssl.SSLError:
            pass
    return context


def refuses_chain(exc: BaseException) -> bool:
    """Отказ именно из-за цепочки сертификата (а не «хост не найден» и не таймаут)."""
    text = str(exc)
    return 'CERTIFICATE_VERIFY_FAILED' in text or 'certificate verify failed' in text
