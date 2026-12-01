"""Запуск разбора сохранённой записи.

Зачем отдельно от маршрута: маршрут только принимает байты, а здесь — вся последовательность
(найти запись, распознать, разобрать, сохранить). Так проверки могут подставить заранее
записанный звук и синтетический ответ модели, не обращаясь ни к одному внешнему сервису.

Правила:
  1. Нет записи — понятный отказ, а не пустой разбор.
  2. Провайдер упал — разбор не сохраняется частично.
  3. Успех — разбор сохраняется и сразу доступен по тому же идентификатору.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .errors import explain_digest_failure, scrub
from .digest_store import DigestStore
from .pipeline import AsrFailure, run_session
from .records import records_dir
from .storage import AudioStore


@dataclass
class JobResult:
    status: int
    body: dict[str, Any]


def _streamed(root: Path, session_id: str) -> Any:
    """Запись, сложенная приёмом потока кусков. Нет файла — None, а не выдумка."""
    from .audio_stream import HEADER_SIZE, StreamState
    from .storage import Stored

    if not session_id or not all(ch.isalnum() or ch in '_-' for ch in session_id):
        return None
    path = Path(root) / (session_id + '.wav')
    if not path.exists() or path.stat().st_size <= HEADER_SIZE:
        return None
    return Stored(path=path, size=path.stat().st_size)


# Меньше половины секунды звука — распознавать нечего. Такая запись — не сбой провайдера.
_SILENT_BYTES = 16000

# Заголовок WAV и скорость звука приёма кусками: 16 кГц, моно, 16 бит.
_WAV_HEADER = 44
_BYTES_PER_SECOND = 32000


def _mmss(seconds: float) -> str:
    """Секунды как мин:сс — человек сверяет это со временем разговора, а не с байтами."""
    total = int(max(0.0, seconds))
    return str(total // 60) + ":" + ("0" + str(total % 60) if total % 60 < 10 else str(total % 60))


def _streamed_span(session_id: str) -> str:
    """Где начинается и кончается звук собранного потоком файла, одной строкой.

    Почему отдельно: дыра в начале записи (телефон не дослал первые минуты) не видна ни
    по размеру файла, ни по расшифровке — там просто тишина. В журнале она должна называться.
    """
    try:
        path = records_dir() / (session_id + ".wav")
        if not path.exists():
            return ""
        body = path.read_bytes()[_WAV_HEADER:]
        if not body:
            return "звука нет"
        # Дыра заливается ровно нулями по два байта (PCM16). Тихая речь и гул комнаты дают
        # ненулевые байты, поэтому поиск от края показывает, с какой секунды звук реально есть.
        first = next((i for i in range(0, len(body), 2) if body[i:i + 2] != b"\x00\x00"), -1)
        if first < 0:
            return "одна тишина"
        last = len(body) - next((i for i in range(0, len(body), 2)
                                 if body[len(body) - 2 - i:len(body) - i] != b"\x00\x00"), 0)
        return "звук с " + _mmss(first / _BYTES_PER_SECOND) + " по " + _mmss(last / _BYTES_PER_SECOND)
    except Exception:  # журнал не должен мешать разбору
        return ""


def _log_analyze(session_id: str, stored: Any) -> None:
    """Печатает в журнал, сколько звука доехало до разбора и с какой минуты он начинается.

    Зачем: у сборки прошли все шаги приёма, но звук в файле кончался на первой минуте. Без
    этой строки такое кажется сбоем разбора, а на деле это недоставленный звук.
    """
    try:
        seconds = max(0, stored.size - _WAV_HEADER) / float(_BYTES_PER_SECOND)
        # Расхождение часов и звука: человек говорит «записал 10 минут», а в файле две. Если в
        # заголовке заявлено больше звука, чем лежит в данных, файл пришёл обрезанным — это и есть
        # первый признак, что запись на устройстве короче, чем думал человек.
        declared = ""
        try:
            head = stored.path.read_bytes()[:_WAV_HEADER]
            if len(head) == _WAV_HEADER:
                import struct

                declared_bytes = struct.unpack("<I", head[40:44])[0] if head[:4] == b"RIFF" else 0
                if declared_bytes > stored.size - _WAV_HEADER:
                    declared = (" (в заголовке заявлено " + _mmss(declared_bytes / float(_BYTES_PER_SECOND))
                                + " — файл пришёл обрезанным)")
        except Exception:  # журнал не должен мешать разбору
            declared = ""
        print("[stream] разбор " + session_id + ": звука " + _mmss(seconds)
              + " (" + str(stored.size) + " байт) " + _streamed_span(session_id) + declared)
    except Exception:  # журнал не должен мешать разбору
        pass


def analyze(
    session_id: str,
    *,
    store: AudioStore | None,
    digests: DigestStore | None,
    provider_factory: Callable[[Path], Any],
    call_llm: Callable[[str, str], dict],
    gate: Any = None,
    members_only: bool = False,
) -> JobResult:
    """Полный разбор записи: запись -> конвейер -> сохранённый разбор."""
    # Любой неожиданный сбой разбора — это ответ 502 с причиной, а не оборванное соединение.
    # Без этой сетки исключение вылетало из обработчика, и человек получал от прокси пустую
    # страницу Bad Gateway вместо слов и сохранённой записи.
    try:
        return _analyze(session_id, store=store, digests=digests, provider_factory=provider_factory,
                        call_llm=call_llm, gate=gate, members_only=members_only)
    except Exception as exc:  # noqa: BLE001 — разбор не должен ронять соединение
        return JobResult(502, dict({"error": "digest_failed", "kind": "internal",
                                    "detail": scrub(str(exc) or type(exc).__name__)[:300]},
                                   **explain_digest_failure(exc)))


def _analyze(
    session_id: str,
    *,
    store: AudioStore | None,
    digests: DigestStore | None,
    provider_factory: Callable[[Path], Any],
    call_llm: Callable[[str, str], dict],
    gate: Any = None,
    members_only: bool = False,
) -> JobResult:
    """Тело разбора. Звать только через analyze: здесь может упасть что угодно."""
    if digests is None:
        return JobResult(503, {"error": "storage_unavailable",
                                "message": "Сервер не настроен хранить записи и разборы."})
    # Запись могла быть собрана из кусков: тогда в хранилище целых файлов её нет, но файл на диске есть.
    # Раньше этот путь срабатывал только без хранилища вовсе, а на сервере хранилище есть всегда —
    # и собранная запись отвечала «такой сессии нет».
    stored = store.find(session_id) if store is not None else None
    if stored is None:
        stored = _streamed(records_dir(), session_id)
    if stored is None:
        return JobResult(404, {"error": "session_not_found",
                                "message": "Записи с таким идентификатором нет."})
    # Метка разбора — оно длиннее заголовка без звука, поэтому «с какой минуты пришёл звук».
    _log_analyze(session_id, stored)
    if stored.size <= _SILENT_BYTES:
        # Пустая запись — это не сбой сервиса распознавания: распознавать нечего. Отвечаем как
        # о негодной записи (4xx), иначе человек ищет поломку провайдера там, где её нет.
        return JobResult(422, {"error": "audio_empty",
                                "message": "Запись пустая или почти пустая — распознавать нечего. Включите микрофон и запишите разговор."})
    ready = digests.load(session_id)
    if ready is not None:
        # Повторный разбор стоит денег: уже посчитанное отдаём как есть.
        return JobResult(200, dict(ready, cached=True))
    # Распознавание речи и понимание разговора ломаются по-разному и чинятся в разных местах:
    # ключ ASR, ключ модели, лимит. Раньше оба случая давали одно сообщение «не удалось связаться
    # с моделью или сервисом распознавания», и человек не знал, какой из двух ключей проверять.
    try:
        provider = provider_factory(stored.path)
    except Exception as exc:
        # Провайдер получается с ключом и адресом — частые причины тут «ключ не принят» и «нет связи».
        return JobResult(502, dict({"error": "asr_failed", "kind": "asr", "detail": scrub(str(exc))[:300]},
                                   **explain_digest_failure(exc)))
    try:
        result = run_session(provider, [], call_llm, gate=gate, members_only=members_only,
                             audio_path=stored.path)
    except AsrFailure as exc:
        # Речь не распознали — это не «непонятый разговор», а отсутствие текста вообще.
        return JobResult(502, dict({"error": "asr_failed", "kind": "asr",
                                    "message": "Не удалось распознать речь: сервис распознавания не ответил "
                                               "или отказал. Запись сохранена — звук на месте, разбор можно повторить.",
                                    "detail": scrub(str(exc))[:300]}))
    except Exception as exc:  # разбор не должен ронять сервер и не должен сохраняться частично
        # str(exc) не годится для экрана: там бывает URL с ключом и текст из чужой библиотеки.
        # Наружу — фраза человека и вид сбоя, техническая подробность — вычищенной.
        return JobResult(502, dict({"error": "digest_failed"}, **explain_digest_failure(exc)))
    # Сохраняем и отдаём САМ разбор, а не обёртку конвейера. Раньше сюда попадал весь result
    # (с live_text, transcript, digest внутри), и /digest возвращал объект, у которого нет summary:
    # экран разбора показывал пустоту при полностью успешном разборе.
    # Разбор кладём наверх, а реплики и текст держим рядом: /transcript берёт из этого же файла
    # (без utterances скачивание расшифровки нечем наполнить), а /digest отдаёт разбор без обёртки.
    digest = result.get("digest", result)
    if isinstance(digest, dict):
        saved = dict(digest)
        for key in ("transcript", "utterances", "speakers"):
            if key in result:
                saved.setdefault(key, result[key])
        digests.save(session_id, saved)
    else:
        digests.save(session_id, digest)
    return JobResult(200, result)
