"""Проверка ключей Яндекса и Сбера живым запросом, без звука.

Разбор идёт минутами, а «ключ не принят» человек должен увидеть сразу после вставки. Поэтому:
- Яндекс — крошечный звук (полсекунды тишины) в настоящий запрос распознавания: отказ по ключу
  приходит раньше, чем отказ «нет речи»;
- Сбер — обмен ключа на временный токен: это и есть проверка ключа, звук тут не нужен.
"""

from __future__ import annotations

import io
import wave

from .http_json import call


def _snippet() -> bytes:
    """Полсекунды тишины в WAV: минимальный звук, который принимает служба."""
    buffer = io.BytesIO()
    with wave.open(buffer, 'wb') as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16000)
        wav.writeframes(b'\x00\x00' * 8000)
    return buffer.getvalue()


def yandex_key(api_key: str, base_url: str = '') -> tuple[bool, str]:
    """Живая проверка ключа Яндекса. Текст отказа — тот же, что человек увидит при разборе."""
    from .yandex_sber import YandexAsr, yandex_body

    try:
        call('POST', base_url or YandexAsr.base_url, yandex_body(_snippet()),
             {'Authorization': 'Api-Key ' + api_key}, timeout=60)
        return True, 'ключ принят, служба ответила'
    except Exception as exc:  # noqa: BLE001 — отказ службы не должен ронять проверку
        text = str(exc)
        if 'текст' in text or 'нет речи' in text:
            # Ответ по существу получен: ключ принят, просто тишину распознавать нечего.
            return True, 'ключ принят, служба ответила'
        return False, text[:300]


def sber_key(api_key: str) -> tuple[bool, str]:
    """Проверка ключа Сбера: ключ меняется на токен доступа — это и есть вход в службу."""
    from .yandex_sber import SberAsr

    try:
        SberAsr(api_key=api_key).token()
        return True, 'ключ принят, служба выдала токен'
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)[:300]
