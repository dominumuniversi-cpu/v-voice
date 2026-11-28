"""Распознавание Яндекса (SpeechKit) и Сбера (SaluteSpeech).

Оба сервиса русскоязычные и оба «файлом»: сначала отправляем запись целиком, потом получаем текст.
Различия только в путях и полях, поэтому классы живут рядом.

Подпись запросов у них разная: Яндекс берёт «Api-Key <ИД ключа>» и отвечает JSON сразу, Сбер
сперва меняет ключ на временный токен, потом принимает звук и отвечает не сразу — ответ
опрашивается по ссылке. Порядок шагов взят из документации провайдеров.
"""

from __future__ import annotations

import base64
import json
import time
import uuid
from dataclasses import dataclass

from .audio_squeeze import squeeze, wav_params
from .cloud_asr import CloudError
from .fake_asr import Segment
from .http_json import call  # один транспорт: один и тот же разбор отказов

# Потолок Яндекса для одного запроса синхронного распознавания — 1 МБ.
YANDEX_LIMIT = 1_000_000
# Сбер принимает файл до 2 ГБ, но кусок поменьше отвечает быстрее и реже упирается в таймаут.
SBER_LIMIT = 20_000_000


def yandex_body(data: bytes) -> dict:
    """Тело запроса Яндекса. Формат звука описываем заголовком WAV — так в документации."""
    rate = (wav_params(data) or (16000, 2, 1))[0]
    return {'config': {'specification': {'languageCode': 'ru-RU', 'profanityFilter': False,
                                         'literature_text': False}},
            'audio': {'raw_audio': base64.b64encode(data).decode('ascii'),
                      'sampleRateHertz': rate, 'audioChannelCount': 1,
                      'audioEncoding': 'LPCM'}}


def yandex_segments(data: dict) -> list[Segment]:
    """Ответ Яндекса: список кусков с alternatives; склеиваем в один текст записи."""
    chunks = data.get('result') or []
    text = ' '.join(((chunk.get('alternatives') or [{}])[0].get('text') or '') for chunk in chunks).strip()
    if not text:
        raise CloudError('Yandex SpeechKit ответил без текста: вероятно, в записи нет речи.')
    return [Segment(start_s=0.0, end_s=0.0, text=text)]


def sber_segments(data: dict) -> list[Segment]:
    """Ответ Сбера: слова с временами. Склеиваем в один текст, времена берём по первому и последнему."""
    rows = data.get('result') or []
    words = [str(row.get('normalized_text') or row.get('text') or '').strip() for row in rows]
    text = ' '.join(word for word in words if word).strip()
    if not text:
        raise CloudError('SaluteSpeech ответил без текста: вероятно, в записи нет речи.')
    first = min(((row.get('start') or 0) for row in rows), default=0)
    last = max(((row.get('end') or 0) for row in rows), default=0)
    return [Segment(start_s=float(first), end_s=float(last), text=text)]


@dataclass
class YandexAsr:
    """Синхронное распознавание: одна отправка, один ответ. Ключ — ИД API-ключа Yandex Cloud."""

    api_key: str
    language: str = 'ru-RU'
    base_url: str = 'https://stt.api.cloud.yandex.net/speech/v1/stt:recognize'
    last_note: str = ''

    def stream(self, chunk: bytes) -> list[Segment]:
        return []

    def transcribe_file(self, path: str) -> list[Segment]:
        with open(path, 'rb') as handle:
            audio = handle.read()
        audio, ratio, squeezed = squeeze(audio, limit=YANDEX_LIMIT)
        self.last_note = ('Звук ужат в ' + str(ratio) + ' раза под лимит службы.') if squeezed else ''
        data = call('POST', self.base_url, yandex_body(audio),
                    {'Authorization': 'Api-Key ' + self.api_key}, timeout=120)
        return yandex_segments(data)


def sber_options(language: str = 'ru-RU') -> dict:
    """Параметры распознавания. Включаем нормализацию чисел и пунктуацию — так текст читаемее."""
    return {'language': language, 'model': 'general', 'hypotheses_count': 1,
            'no_gt': True, 'profanity_filter': False, 'enable_denormalization': True}


@dataclass
class SberAsr:
    """SaluteSpeech: ключ -> временный токен -> файл -> опрос ответа."""

    api_key: str
    language: str = 'ru-RU'
    oauth_url: str = 'https://ngw.devices.sberbank.ru:9443/api/v2/oauth'
    upload_url: str = 'https://smartspeech.sber.ru/rest/v1/audio/upload'
    query_url: str = 'https://smartspeech.sber.ru/rest/v1/speech:async_recognize'
    result_url: str = 'https://smartspeech.sber.ru/rest/v1/speech:recognize'
    model_name: str = ''
    last_note: str = ''

    def stream(self, chunk: bytes) -> list[Segment]:
        return []

    def token(self) -> str:
        """Временный токен. RqUID — идентификатор запроса, его требует Сбер."""
        body = {'Authorization': 'Basic ' + self.api_key,
                'Content-Type': 'application/x-www-form-urlencoded',
                'Accept': 'application/json',
                'RqUID': str(uuid.uuid4())}
        # Тело формы передаём байтами: иначе сервер ждёт JSON и отвечает отказом по формату.
        response = call('POST', self.oauth_url, b'scope=SALUTE_SPEECH_PERS', body, raw=True, russian=True)
        token = str(response.get('access_token') or '')
        if not token:
            raise CloudError('Сбер не выдал токен доступа по этому ключу.')
        return token

    def transcribe_file(self, path: str) -> list[Segment]:
        token = self.token()
        auth = {'Authorization': 'Bearer ' + token}
        with open(path, 'rb') as handle:
            audio = handle.read()
        audio, ratio, squeezed = squeeze(audio, limit=SBER_LIMIT)
        self.last_note = ('Звук ужат в ' + str(ratio) + ' раза: длинная запись в лимит службы '
                          'иначе не влезает.') if squeezed else ''
        upload = call('POST', self.upload_url, audio,
                      dict(auth, **{'Content-Type': 'audio/x-pcm;bit=16;rate=16000'}),
                      timeout=180, raw=True, russian=True)
        file_id = str(upload.get('result') or '')
        if not file_id:
            raise CloudError('Сбер не принял звук: в ответе нет ссылки на файл.')
        started = call('POST', self.query_url,
                       {'request_file_id': file_id, 'options': sber_options(self.language)}, auth,
                       timeout=60, raw=True, russian=True)
        return self.wait(started, auth)

    def wait(self, task: dict, auth: dict) -> list[Segment]:
        """Ответ Сбера готовится в фоне: опрашиваем, пока не будет DONE."""
        deadline = time.monotonic() + 240
        while time.monotonic() < deadline:
            if task.get('status') == 'DONE':
                done = call('GET', self.result_url + '?response_file_id='
                            + str(task.get('response_file_id')), None, auth, timeout=60, raw=True, russian=True)
                return sber_segments(done)
            if task.get('status') in ('ERROR', 'CANCELED'):
                raise CloudError('Сбер не смог распознать: '
                                 + str(task.get('status_text') or task.get('status')))
            time.sleep(2)
            task = call('GET', self.result_url + '?response_file_id='
                        + str(task.get('response_file_id') or ''), None, auth, timeout=60, raw=True, russian=True)
        raise CloudError('Сбер не ответил за четыре минуты: попробуйте разобрать запись ещё раз.')
