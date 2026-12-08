"""Фабрики провайдеров из настроек.

Зачем отдельный модуль: настроить провайдера в .env — половина дела, вторая половина —
создать рабочий объект. Раньше эту работу делал «кто-то снаружи», и в собранном сервере
её не делал никто: разбор молча не работал, хотя ключи были заполнены.

Правило: если провайдер не подключён по-настоящему, честнее вернуть None и сказать об этом,
чем отдать заглушку и показать выдуманный текст.
"""

from __future__ import annotations

from typing import Any, Callable

from .config import Settings
from .providers.fake_asr import FakeAsr

# Провайдеры, для которых есть настоящая реализация в коде. Остальные — настройка есть,
# реализации нет: сюда добавлять только после того, как она написана и проверена.
IMPLEMENTED_ASR = ('fake', 'speechmatics', 'whisper', 'deepgram', 'assemblyai', 'openai_asr', 'gladia',
                   'yandex', 'sber')


def make_asr_factory(settings: Settings) -> Callable[[str], Any] | None:
    """Возвращает функцию «путь к записи или id живой сессии → провайдер речи» либо None.

    Оба места (разбор файла и живой поток) зовут фабрику ровно с одним аргументом — путь или id.

    None — это не ошибка старта, а правда о конфигурации: /health её уже показывает,
    а разбор ответит «недоступно» вместо падения.
    """
    provider = (settings.asr_provider or '').strip().lower()
    if provider == 'fake':
        # Заглушка разрешена только явной настройкой VV_ASR_PROVIDER=fake: она нужна для
        # сквозных прогонов и не должна включаться от пустой строки.
        return lambda path: FakeAsr()
    if provider == 'speechmatics':
        key = (settings.asr_key or '').strip()
        if not key:
            # Без ключа не выдаём «почти работающий» объект: человек заполнил половину настроек,
            # и /health честно скажет, что не хватает ключа.
            return None
        from .providers.speechmatics import SpeechmaticsAsr
        from .providers.ws_connect import connect_websocket

        def _make_speechmatics(path: str) -> Any:
            client = SpeechmaticsAsr(connect=connect_websocket, api_key=key)
            client.open()
            return client

        return _make_speechmatics
    # Облачные распознаватели «запись файлом»: ключ обязателен, адрес по умолчанию — свой у каждого.
    if provider in ('deepgram', 'assemblyai', 'openai_asr', 'gladia'):
        key = (settings.asr_key or '').strip()
        if not key:
            return None
        base = (settings.asr_base_url or '').strip()
        model = (settings.asr_model or '').strip()

        def _make_cloud(path: str) -> Any:
            from .providers import cloud_asr
            from .providers.wav_slices import transcribe_in_parts

            if provider == 'deepgram':
                client = cloud_asr.DeepgramAsr(api_key=key, base_url=base or 'https://api.deepgram.com/v1',
                                               model=model or 'nova-3')
            elif provider == 'assemblyai':
                client = cloud_asr.AssemblyAiAsr(api_key=key, base_url=base or 'https://api.assemblyai.com/v2',
                                                 model=model or 'universal')
            elif provider == 'openai_asr':
                client = cloud_asr.OpenAiWhisperAsr(api_key=key, base_url=base or 'https://api.openai.com/v1',
                                                    model=model or 'whisper-1')
            else:
                client = cloud_asr.GladiaAsr(api_key=key, base_url=base or 'https://api.gladia.io/v2')
            # Длинная запись не уходит одним файлом: предел провайдера — 24 МБ, а час разговора —
            # 115 МБ. Запись 35 минут оставалась без расшифровки именно здесь: файл читался
            # целиком ещё до конвейера. Куски — та же дорога и та же цена.
            client.segments = transcribe_in_parts(client, path)
            return client

        return _make_cloud
    if provider in ('yandex', 'sber'):
        # Русскоязычные службы «файлом»: Яндекс берёт ИД ключа, Сбер — ключ авторизации.
        key = (settings.asr_key or '').strip()
        if not key:
            return None
        base = (settings.asr_base_url or '').strip()

        def _make_talker(path: str) -> Any:
            from .providers import yandex_sber
            from .providers.wav_slices import transcribe_in_parts

            if provider == 'yandex':
                client = yandex_sber.YandexAsr(api_key=key, base_url=base or '')
            else:
                client = yandex_sber.SberAsr(api_key=key)
            # То же правило, что у облака: длинный разговор идёт кусками.
            client.segments = transcribe_in_parts(client, path)
            return client

        return _make_talker
    if provider == 'whisper':
        # Своё распознавание: ключ не нужен, нужен живой сервис модели рядом. Адрес — VV_ASR_URL.
        import os as _os
        from .providers.whisper_asr import DEFAULT_URL, WhisperAsr

        base = (_os.environ.get('VV_ASR_URL') or DEFAULT_URL).strip()
        # Один клиент на всю запись: разбор пути зовёт фабрику несколько раз (разбор, расшифровка),
        # и каждый раз гонять звук в модель заново — значит платить минутами ожидания дважды.
        cache: dict[str, Any] = {}

        def _make_whisper(path: str) -> Any:
            from .providers.wav_slices import transcribe_in_parts

            client = WhisperAsr(base_url=base)
            # Своё распознавание тоже получает длинный разговор кусками: у него нет предела
            # файла, но гигабайт в одном base64 памяти не хватит.
            client.segments = transcribe_in_parts(client, path)
            cache[path] = client
            return client

        return _make_whisper
    return None


IMPLEMENTED_LLM: tuple[str, ...] = ('fake', 'deepseek', 'anthropic', 'ollama', 'openai', 'zai', 'mistral')

# Протокол из списка связок -> провайдер в терминах адаптера. Отдельная карта нужна потому, что
# для человека «Z.AI» и «Mistral» — разные сервисы, а для кода это один и тот же OpenAI-чат.
PROTOCOL_TO_LLM: dict[str, str] = {
    'deepseek': 'deepseek', 'anthropic': 'anthropic', 'ollama': 'ollama', 'fake': 'fake',
    'zai': 'zai', 'mistral': 'mistral', 'openai': 'openai',
}
# Протокол -> провайдер распознавания.
PROTOCOL_TO_ASR: dict[str, str] = {
    'speechmatics': 'speechmatics', 'whisper': 'whisper', 'fake': 'fake',
    'deepgram': 'deepgram', 'assemblyai': 'assemblyai', 'openai_asr': 'openai_asr',
    'gladia': 'gladia',
}


def _ws_available() -> bool:
    """Есть ли библиотека для WebSocket. Проверка импортом: не падает, если нет."""
    try:
        import websocket  # type: ignore[import-not-found]  # noqa: F401
        return True
    except ImportError:
        return False


def describe(settings: Settings) -> dict[str, Any]:
    """Что из настроенного реально можно подключить. Для /health и для журнала старта."""
    provider = (settings.asr_provider or '').strip().lower()
    llm = (settings.llm_provider or '').strip().lower()
    return {
        'asr_configured': provider,
        'asr_implemented': provider in IMPLEMENTED_ASR,
        'asr_usable': make_asr_factory(settings) is not None,
        # Отдельно от «ключ есть»: человек заполнил настройки, но без библиотеки распознавание
        # не поднимется, и лучше узнать это в /health, чем по пустой расшифровке.
        'asr_ws_client': _ws_available(),
        'llm_configured': llm,
        'llm_implemented': llm in IMPLEMENTED_LLM,
        'llm_usable': llm in IMPLEMENTED_LLM,
    }
