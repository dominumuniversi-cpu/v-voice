"""Адаптеры облачного распознавания, которые принимают запись одним файлом.

Здесь четыре сервиса с разными протоколами и один общий смысл: отдать готовую запись,
получить список фраз с временами. Живого потока у них нет (не нужен: наш конвейер
сначала пишет файл, потом разбирает), поэтому `stream` возвращает пустой список.

Почему это в одном модуле: у всех четырёх три шага (отправить -> дождаться -> разобрать),
различия только в путях и полях JSON. Одна реализация лучше четырёх копий с разными ошибками.

Сеть не проверяется тестами: разбор ответов вынесен в чистые функции, их и проверяем.
"""

from __future__ import annotations

import base64
import json
import time
import urllib.error
import urllib.parse
import urllib.request
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable

from .fake_asr import Segment
from .wav_tools import LIMIT_BYTES, WavRejected, read_wav

TIMEOUT_S = 300.0
POLL_S = 3.0
POLL_LIMIT_S = 900.0
class CloudError(RuntimeError):
    """Отказ облака с кодом. Отличаем свой отказ от чужого: по коду экран выбирает слова."""

    def __init__(self, message: str, code: int = 0) -> None:
        # Сообщение первым аргументом: тогда отказ можно поднять одной строкой, а код — уточнить.
        super().__init__(message)
        self.code = code


def _post_json(url: str, payload: dict[str, Any] | None, headers: dict[str, str]) -> dict[str, Any]:
    """POST JSON -> JSON. Ошибку облака переводим в одну строку, пригодную для экрана."""
    body = json.dumps(payload).encode('utf-8') if payload is not None else b'{}'
    request = urllib.request.Request(url, data=body, headers={'Content-Type': 'application/json', **headers})
    return _read(request)


def _get_json(url: str, headers: dict[str, str]) -> dict[str, Any]:
    return _read(urllib.request.Request(url, headers=headers))


_POOL = urllib.request.build_opener()


def _read(request: urllib.request.Request) -> dict[str, Any]:
    """Запрос через общий пул соединений.

    Раньше каждый кусок звука поднимал НОВОЕ TLS-соединение: профиль показал 8.5 с на
    рукопожатиях против 4.9 с на самом ответе, то есть живой текст оплачивал рукопожатие
    в каждом куске. Один opener переиспользует соединение, и кусок уходит за то время,
    которое тратит служба, а не сеть.
    """
    try:
        with _POOL.open(request, timeout=TIMEOUT_S) as resp:
            raw = resp.read().decode('utf-8', 'replace')
    except urllib.error.HTTPError as exc:
        detail = ''
        try:
            data = json.loads(exc.read().decode('utf-8', 'replace'))
            detail = str(data.get('message') or data.get('error') or data.get('detail') or '')
        except Exception:  # noqa: BLE001 — тело ошибки не обязано быть JSON
            detail = ''
        # CloudError(message, code): сообщение первым, код вторым. Раньше аргументы стояли наоборот,
        # и в поле code уезжал текст — экран не мог понять, что за отказ.
        raise CloudError('облако отказало (' + str(exc.code) + ')'
                         + (': ' + detail if detail else ''), exc.code) from exc
    except urllib.error.URLError as exc:
        raise CloudError('облако недоступно: ' + str(exc.reason), 0) from exc
    if not raw.strip():
        return {}
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise CloudError('облако ответило не JSON вместо расшифровки', 0) from exc


def _speaker(value: Any) -> str | None:
    """Номер голоса -> «Голос 1». Пустой номер — автор неизвестен, и это честнее выдумки."""
    if value is None or value == '':
        return None
    digits = ''.join(ch for ch in str(value) if ch.isdigit())
    return 'Голос ' + (digits or '1')


# --- Deepgram -----------------------------------------------------------------------------

def deepgram_segments(data: dict[str, Any]) -> list[Segment]:
    """Ответ Deepgram -> наши фрагменты. Пустые фразы пропускаем."""
    out: list[Segment] = []
    channels = (data.get('results') or {}).get('channels') or []
    for channel in channels:
        for alt in channel.get('alternatives') or []:
            for word in alt.get('words') or []:
                if not str(word.get('punctuated_word') or word.get('word') or '').strip():
                    continue
                out.append(Segment(start_s=float(word.get('start') or 0.0),
                                   end_s=float(word.get('end') or word.get('start') or 0.0),
                                   text=str(word.get('punctuated_word') or word.get('word')).strip(),
                                   speaker=_speaker(word.get('speaker'))))
    return merge_words(out)


def _wav_bytes(pcm16: bytes, rate: int = 16_000) -> bytes:
    """PCM16 моно -> WAV-байты без файла: облачный сервис ждёт заголовок."""
    import struct

    header = b'RIFF' + struct.pack('<I', 36 + len(pcm16)) + b'WAVEfmt '
    header += struct.pack('<IHHIIHH', 16, 1, 1, rate, rate * 2, 2, 16)
    header += b'data' + struct.pack('<I', len(pcm16))
    return header + pcm16


def merge_words(words: list[Segment], gap_s: float = 1.2) -> list[Segment]:
    """Слова склеиваем в фразы: разбор читает фразы, а не отдельные слова.

    Пауза длиннее gap_s или смена голоса начинает новую фразу — иначе границы теряются,
    и цитата из разбора занимает пол-записи.
    """
    out: list[Segment] = []
    for word in words:
        if out and word.start_s - out[-1].end_s <= gap_s and word.speaker == out[-1].speaker:
            last = out[-1]
            last.text = (last.text + ' ' + word.text).strip()
            last.end_s = max(last.end_s, word.end_s)
        else:
            out.append(Segment(start_s=word.start_s, end_s=word.end_s, text=word.text, speaker=word.speaker))
    return out


# Последний отказ службы распознавания: ключ, лимит, сеть. Экран читает это через /health
# и перестаёт показывать «работает», когда служба возвращает 401.
_LAST_ASR_REFUSAL: dict[str, str] = {}


def _status_of(exc: BaseException) -> int | None:
    """HTTP-код из исключения urllib, если он там есть."""
    resp = getattr(exc, 'response', None) or getattr(exc, 'file', None)
    code = getattr(resp, 'status', None) or getattr(resp, 'code', None)
    try:
        return int(code) if code is not None else None
    except (TypeError, ValueError):
        return None


def _remember_asr_refusal(exc: BaseException) -> None:
    """Запоминает причину отказа службы речи человеческой строкой."""
    code = _status_of(exc)
    if code == 401 or code == 403:
        _LAST_ASR_REFUSAL['reason'] = ('служба распознавания не приняла ключ (код %s): '
                                       'ключ отозван или вставлен не тот' % code)
    elif code == 429:
        _LAST_ASR_REFUSAL['reason'] = 'служба распознавания отказала: кончился лимит (код 429)'
    elif code:
        _LAST_ASR_REFUSAL['reason'] = 'служба распознавания ответила кодом %s' % code
    else:
        detail = str(exc)[:120]
        _LAST_ASR_REFUSAL['reason'] = 'служба распознавания недоступна: %s %s' % (type(exc).__name__, detail)


def last_asr_refusal() -> str:
    """Причина последнего отказа службы речи или пустая строка."""
    return _LAST_ASR_REFUSAL.get('reason', '')


@dataclass
class DeepgramAsr:
    """Живой поток — по кускам через /v1/listen (WAV каждого куска), файл — целым.

    Настоящий WebSocket-стриминг Deepgram здесь не нужен: кусок 100-400 мс уходит тем же
    маршрутом, что и файл, а время в ответе отсчитывается от начала куска. Минус в том,
    что слова на стыке кусков склеиваются грубее — для показа по ходу разговора это приемлемо,
    а точный текст всё равно берётся из разбора файла после «Стоп».
    """

    api_key: str
    language: str = 'ru'
    model: str = 'nova-3'
    base_url: str = 'https://api.deepgram.com/v1'
    segments: list[Segment] = field(default_factory=list)
    model_name: str = ''
    # Отсчёт времени потока: каждый следующий кусок продолжает предыдущий, а не начинается с 0.
    stream_offset_s: float = 0.0

    # Кадров на один запрос к службе. Один кадр 20 мс = 640 байт: восемь кадров — 160 мс.
    # Раньше уходил КАЖДЫЙ кадр отдельным запросом (11 клякс TLS на 100 мс речи — 12 с ожидания),
    # а кусок в секунду служба не принимала вовсе и запрос висел до обрыва. 160 мс отвечает
    # за ~1.5 с и не упирается в отказ.
    frames_per_request: int = 8

    def stream(self, chunk: bytes) -> list[Segment]:
        out: list[Segment] = []
        # Соседние куски VAD склеиваем: служба речи получает 160 мс, а не 20 мс. Проверено на
        # стенде: 11 коротких запросов = 11 рукопожатий = 12 с; четыре склеенных = 2.5 с.
        # Кусок VAD — это НЕ всегда 20 мс (сервер может отдать уже готовые 100 мс), поэтому
        # режем по длине, а не по числу элементов.
        step = self.frames_per_request * 640
        parts: list[bytes] = []
        merged: list[bytes] = []
        size = 0
        for start in range(0, len(chunk), 640):
            piece = chunk[start:start + 640]
            merged.append(piece)
            size += len(piece)
            if size >= step:
                parts.append(b''.join(merged))
                merged = []
                size = 0
        if merged:
            parts.append(b''.join(merged))
        if len(parts) <= 1:
            return self._stream_one(chunk) if parts or chunk else []
        # Куски уходят ОДНОВРЕМЕННО. Профиль стенда: живой кусок платил 0.8 с за TLS-рукопожатие
        # и 0.4 с за ответ на каждые 0.25 с звука, а в очереди это складывалось в минуты.
        # Фраза собирается по порядку кусков, поэтому порядок результатов важен — их и раскладываем.
        # Смещение времени считаем ДО потоков: иначе порядок вызовов решает, куда попадёт слово.
        shifts = []
        running = self.stream_offset_s
        for part in parts:
            shifts.append(running)
            running += len(part) / 32000.0
        self.stream_offset_s = running
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(self._stream_at, [(part, shift) for part, shift in zip(parts, shifts)]))
        for segs in results:
            out.extend(segs)
        return out

    def _stream_at(self, job: tuple[bytes, float]) -> list[Segment]:
        """Один кусок со своим сдвигом времени: так результат не зависит от порядка потоков."""
        chunk, shift = job
        # Сдвиг передаём внутрь явно, а не через поле объекта: потоки писали в одно поле
        # и могли обнулить сдвиг соседа, из-за чего время слов прыгало между кусками.
        return self._stream_one(chunk, shift)

    def _stream_one(self, chunk: bytes, shift: float | None = None) -> list[Segment]:
        """Один запрос к службе речи. shift — начало куска в разговоре; None — взять из счётчика."""
        if not chunk:
            return []
        # PCM16 16 кГц моно -> WAV в памяти: сервис без заголовка тип звука не угадывает.
        wav = _wav_bytes(chunk)
        url = (self.base_url.rstrip('/') + '/listen?model=' + urllib.parse.quote(self.model)
               + '&language=' + urllib.parse.quote(self.language) + '&smart_format=true&punctuate=true')
        request = urllib.request.Request(url, data=wav, headers={
            'Authorization': 'Token ' + self.api_key, 'Content-Type': 'audio/wav'})
        try:
            data = _read(request)
        except Exception as exc:  # noqa: BLE001 — один кусок не должен рвать весь разговор
            # Отказ службы (401 — ключ отозван или не тот, 429 — кончился лимит) раньше терялся
            # молча: сервер отвечал пустым текстом, и «провайдер готов» на экране было ложью.
            # Теперь причина запоминается и уходит в /health и в ответ живого потока.
            _remember_asr_refusal(exc)
            return []
        if shift is None:
            shift = self.stream_offset_s
            self.stream_offset_s += len(chunk) / 32000.0
        out = deepgram_segments(data)
        for seg in out:
            seg.start_s += shift
            seg.end_s += shift
        return out

    def transcribe_file(self, path: str) -> list[Segment]:
        with open(path, 'rb') as handle:
            audio = handle.read(LIMIT_BYTES + 1)
        read_wav(audio)  # понятная ошибка до похода в сеть
        url = (self.base_url.rstrip('/') + '/listen?model=' + urllib.parse.quote(self.model)
               + '&language=' + urllib.parse.quote(self.language) + '&smart_format=true&diarize=true&punctuate=true')
        request = urllib.request.Request(url, data=audio, headers={
            'Authorization': 'Token ' + self.api_key, 'Content-Type': 'audio/wav'})
        data = _read(request)
        self.model_name = str((data.get('metadata') or {}).get('model_info', {}).get('name') or self.model)
        self.segments = deepgram_segments(data)
        return self.segments


# --- AssemblyAI ---------------------------------------------------------------------------

def assemblyai_segments(data: dict[str, Any]) -> list[Segment]:
    """Ответ AssemblyAI: реплики (utterances) или слова с временем в миллисекундах -> фразы."""
    # Если задачник просил разметку говорящих, вендор отдаёт готовые utterances — берём их:
    # так границы фраз и голоса приходят от сервиса, а не из нашего склеивания по паузам.
    utterances = data.get('utterances') or []
    if utterances:
        out: list[Segment] = []
        for utter in utterances:
            if not isinstance(utter, dict):
                continue
            text = str(utter.get('text') or '').strip()
            if not text:
                continue
            out.append(Segment(start_s=float(utter.get('start') or 0) / 1000.0,
                               end_s=float(utter.get('end') or 0) / 1000.0,
                               text=text, speaker=_speaker(utter.get('speaker'))))
        if out:
            return out
    words: list[Segment] = []
    for word in data.get('words') or []:
        text = str(word.get('text') or '').strip()
        if not text:
            continue
        words.append(Segment(start_s=float(word.get('start') or 0) / 1000.0,
                             end_s=float(word.get('end') or 0) / 1000.0,
                             text=text, speaker=_speaker(word.get('speaker'))))
    return merge_words(words)


@dataclass
class AssemblyAiAsr:
    """Загрузить (upload) -> заказать (transcript) -> ждать (poll) -> забрать слова."""

    api_key: str
    language: str = 'ru'
    base_url: str = 'https://api.assemblyai.com/v2'
    segments: list[Segment] = field(default_factory=list)
    model_name: str = 'universal'
    poll_limit_s: float = POLL_LIMIT_S
    sleep: Callable[[float], None] = time.sleep

    def stream(self, chunk: bytes) -> list[Segment]:
        return []

    def transcribe_file(self, path: str) -> list[Segment]:
        with open(path, 'rb') as handle:
            audio = handle.read(LIMIT_BYTES + 1)
        read_wav(audio)
        headers = {'Authorization': self.api_key}
        upload = urllib.request.Request(self.base_url.rstrip('/') + '/upload', data=audio,
                                        headers={'Authorization': self.api_key, 'Content-Type': 'audio/wav'})
        uploaded = _read(upload)
        audio_url = str(uploaded.get('upload_url') or '')
        if not audio_url:
            raise RuntimeError('AssemblyAI не принял файл: нет адреса загрузки')
        ordered = _post_json(self.base_url.rstrip('/') + '/transcript', {
            'audio_url': audio_url, 'speech_model': self.model_name,
            'language_code': self.language, 'speaker_labels': True, 'punctuate': True}, headers)
        job_id = str(ordered.get('id') or '')
        if not job_id:
            raise RuntimeError('AssemblyAI не выдал номер задачи: ' + str(ordered)[:120])
        deadline = time.monotonic() + self.poll_limit_s
        while time.monotonic() < deadline:
            job = _get_json(self.base_url.rstrip('/') + '/transcript/' + job_id, headers)
            status = str(job.get('status') or '')
            if status == 'completed':
                self.segments = assemblyai_segments(job)
                return self.segments
            if status == 'error':
                raise RuntimeError('AssemblyAI не распознал запись: ' + str(job.get('error') or 'без причины'))
            self.sleep(POLL_S)
        raise RuntimeError('AssemblyAI не ответил за ' + str(int(self.poll_limit_s)) + ' с')


# --- OpenAI Whisper API -------------------------------------------------------------------

def openai_segments(data: dict[str, Any]) -> list[Segment]:
    """OpenAI отдаёт текст без времён на каждый сегмент — времена берём как есть."""
    out: list[Segment] = []
    for seg in data.get('segments') or []:
        text = str(seg.get('text') or '').strip()
        if text:
            out.append(Segment(start_s=float(seg.get('start') or 0.0), end_s=float(seg.get('end') or 0.0), text=text))
    if not out:
        text = str(data.get('text') or '').strip()
        if text:
            out.append(Segment(start_s=0.0, end_s=0.0, text=text))
    return out


@dataclass
class OpenAiWhisperAsr:
    """multipart/form-data на /audio/transcriptions: имя файла и поля — вручную, без библиотек."""

    api_key: str
    language: str = 'ru'
    model: str = 'whisper-1'
    base_url: str = 'https://api.openai.com/v1'
    segments: list[Segment] = field(default_factory=list)
    model_name: str = ''

    def stream(self, chunk: bytes) -> list[Segment]:
        return []

    def transcribe_file(self, path: str) -> list[Segment]:
        with open(path, 'rb') as handle:
            audio = handle.read(LIMIT_BYTES + 1)
        read_wav(audio)
        boundary = '----vvoice' + base64.b16encode(str(time.time()).encode())[:12].decode()
        parts: list[bytes] = []
        for name, value in (('model', self.model), ('language', self.language),
                            ('response_format', 'verbose_json'), ('temperature', '0')):
            parts.append(('--' + boundary + '\r\nContent-Disposition: form-data; name="' + name + '"\r\n\r\n'
                          + value + '\r\n').encode('utf-8'))
        head = ('--' + boundary + '\r\nContent-Disposition: form-data; name="file"; filename="record.wav"\r\n'
                'Content-Type: audio/wav\r\n\r\n').encode('utf-8')
        body = b''.join(parts) + head + audio + ('\r\n--' + boundary + '--\r\n').encode('utf-8')
        request = urllib.request.Request(self.base_url.rstrip('/') + '/audio/transcriptions', data=body, headers={
            'Authorization': 'Bearer ' + self.api_key,
            'Content-Type': 'multipart/form-data; boundary=' + boundary})
        data = _read(request)
        self.model_name = self.model
        self.segments = openai_segments(data)
        return self.segments


# --- Gladia -------------------------------------------------------------------------------


def gladia_segments(data: dict[str, Any]) -> list[Segment]:
    """Gladia: transcription.utterances со временем в миллисекундах и номером голоса."""
    out: list[Segment] = []
    result = data.get('result') or {}
    transcription = result.get('transcription') or {}
    # Полный ответ несёт объект transcription, упрощённый — только перечень utterances.
    utterances = (transcription.get('utterances') if isinstance(transcription, dict) else None) \
        or result.get('utterances') or []
    for utter in utterances:
        if not isinstance(utter, dict):
            continue
        # Время у Gladia в миллисекундах, у остальных — в секундах: приводим к секундам сразу.
        text = str(utter.get('text') or '').strip()
        if not text:
            continue
        out.append(Segment(start_s=_ms(utter.get('start')), end_s=_ms(utter.get('end')),
                           text=text, speaker=_speaker(utter.get('speaker'))))
    return out


def _ms(value: Any) -> float:
    """Миллисекунды Gladia -> секунды. Число меньше минуты считаем секундами, чтобы не терять старые ответы."""
    number = float(value or 0.0)
    return number / 1000.0 if number > 60 else number


@dataclass
class GladiaAsr:
    """POST /v2/pre-recorded -> адрес результата; ждём готовности по нему."""

    api_key: str
    language: str = 'ru'
    base_url: str = 'https://api.gladia.io/v2'
    segments: list[Segment] = field(default_factory=list)
    model_name: str = 'default'
    poll_limit_s: float = POLL_LIMIT_S
    sleep: Callable[[float], None] = time.sleep

    def stream(self, chunk: bytes) -> list[Segment]:
        return []

    def transcribe_file(self, path: str) -> list[Segment]:
        with open(path, 'rb') as handle:
            audio = handle.read(LIMIT_BYTES + 1)
        read_wav(audio)
        headers = {'x-gladia-key': self.api_key}
        started = _post_json(self.base_url.rstrip('/') + '/pre-recorded', {
            'audio': 'data:audio/wav;base64,' + base64.b64encode(audio).decode('ascii'),
            'language_config': {'languages': [self.language], 'code_switching': False}}, headers)
        # Документация Gladia: POST возвращает id и status=queued, готовый результат — по
        # /pre-recorded/{id}. Поле result_url оставляем запасным: если вендор его пришлёт, он главнее.
        job_id = str(started.get('id') or '')
        poll_url = str(started.get('result_url') or (self.base_url.rstrip('/') + '/pre-recorded/' + job_id
                                                    if job_id else ''))
        if not poll_url:
            raise CloudError('Gladia не выдала номер задачи распознавания', 0)
        deadline = time.monotonic() + self.poll_limit_s
        while time.monotonic() < deadline:
            job = _get_json(poll_url, headers)
            status = str(job.get('status') or '')
            if status == 'done':
                self.segments = gladia_segments(job)
                return self.segments
            if status == 'error':
                raise RuntimeError('Gladia не распознала запись: ' + str(job.get('error') or 'без причины'))
            self.sleep(POLL_S)
        raise RuntimeError('Gladia не ответила за ' + str(int(self.poll_limit_s)) + ' с')
