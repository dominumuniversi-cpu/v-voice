"""Один HTTP-вызов с JSON-разбором ответа и понятным отказом.

Чужой отказ на экране выглядит одинаково: «облако отказало (403)». Здесь он превращается в фразу
по делу: «ключ не принят», «закончился лимит», «слишком длинная запись». Сами классы провайдеров
от этого только короче: им остаётся собрать запрос и разобрать поля ответа.

Сертификаты. Службы Сбера подписаны корнем Минцифры, которого нет в стандартном наборе Python.
Первый запрос идёт с обычной проверкой; если она отвергает именно цепочку — повторяем с корнем
Минцифры из `russian_ca`. Проверка сертификата не отключается никогда.
"""

from __future__ import annotations

import json
import ssl
import urllib.error
import urllib.request
from typing import Any

from .cloud_asr import CloudError
from .russian_ca import refuses_chain, russian_context

# Что означает код ответа, если служба не сказала иначе.
_BY_STATUS = {
    400: 'служба не приняла запрос: чаще всего это ключ без нужных прав или другая связка '
         'ключа. Подробность службы ниже.',
    401: 'служба не приняла ключ: он недействителен.',
    403: 'служба не приняла ключ: у него нет доступа к распознаванию или закончился пробный период.',
    404: 'служба не нашла запрошенное: возможно, изменился адрес службы.',
    413: 'запись больше, чем принимает служба за один раз.',
    422: 'служба не поняла запрос: проверьте язык и формат звука.',
    429: 'слишком много запросов или закончился лимит минут: подождите или пополните счёт.',
    500: 'служба дала сбой у себя: повторите разбор через минуту.',
    502: 'служба дала сбой у себя: повторите разбор через минуту.',
    503: 'служба временно недоступна: повторите разбор через минуту.',
}


def call(method: str, url: str, payload: Any = None, headers: dict[str, str] | None = None,
         timeout: float = 120.0, raw: bool = False, russian: bool = False) -> Any:
    """Один запрос. `payload` — словарь (уйдёт как JSON), байты (уйдут как есть) или None.

    `raw=True` отдаёт разобранный ответ целиком: у Сбера он не всегда массив в одном поле.
    `russian=True` сразу берёт контекст с корнем Минцифры — для служб, про которые мы это знаем.
    """
    body: bytes | None = None
    head = dict(headers or {})
    if isinstance(payload, (bytes, bytearray)):
        body = bytes(payload)
    elif payload is not None:
        body = json.dumps(payload).encode('utf-8')
        head.setdefault('Content-Type', 'application/json')
    request = urllib.request.Request(url, data=body, headers=head, method=method)
    context = russian_context() if russian else None
    try:
        with urllib.request.urlopen(request, timeout=timeout, context=context) as response:
            text = response.read().decode('utf-8', 'replace')
    except urllib.error.HTTPError as exc:
        raise CloudError(_explain(exc.code, exc.read())) from exc
    except (ssl.SSLCertVerificationError, urllib.error.URLError) as exc:
        reason = getattr(exc, 'reason', exc)
        if not russian and refuses_chain(reason):
            # Служба подписана корнем Минцифры: повторяем с ним, а не отключаем проверку.
            return call(method, url, payload, headers, timeout, raw, russian=True)
        if isinstance(exc, urllib.error.URLError):
            raise CloudError('служба недоступна: ' + str(reason)) from exc
        raise CloudError('служба предъявила сертификат, который мы не можем проверить.') from exc
    except TimeoutError as exc:
        raise CloudError('служба не ответила вовремя: повторите разбор.') from exc
    if not text.strip():
        return {}
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise CloudError('служба ответила не по-нашему: ' + text.strip()[:160]) from exc
    return data


def _explain(status: int, body: bytes) -> str:
    """Причина отказа словами человека. Тело ответа даёт подробность, если служба её прислала."""
    detail = ''
    try:
        data = json.loads(body.decode('utf-8', 'replace'))
    except ValueError:
        data = {}
    if isinstance(data, dict):
        for key in ('message', 'error', 'detail', 'status_text', 'description'):
            value = data.get(key)
            if isinstance(value, dict):
                value = value.get('message') or value.get('text')
            if value:
                detail = str(value)
                break
    return _BY_STATUS.get(status, 'служба отказала (код ' + str(status) + ').') + (
        ' Подробность службы: ' + detail if detail else '')
