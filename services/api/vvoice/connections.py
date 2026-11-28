"""Список подключений: провайдеры моделей, которые человек добавил сам, и какое из них активно.

Зачем это отдельно от настроек: раньше выбор провайдера был «одно поле на весь сервер».
Человек не мог держать рядом DeepSeek и Mistral, не мог добавить свой шлюз и не видел, что уже
добавлено. Теперь есть СПИСОК: добавил запись один раз, потом только выбираешь активную.

Правила, за которые этот файл отвечает:
  - связки живут в памяти процесса: ключ никогда не ложится на диск;
  - безымянный ключ не отправляем: у шлюзов с Cookie это проверка типа «есть ли ключ»;
  - адрес шлюза обязан быть http(s): иначе запрос уйдёт неизвестно куда;
  - встроенные связки (дальше — «встроенные») не удаляются: иначе человек останется без выбора.
"""

from __future__ import annotations

import re
import threading
from urllib.parse import urlsplit, urlunsplit
import time
from dataclasses import dataclass, field
from typing import Any

# Виды записей. `llm` — разбор разговора, `asr` — распознавание речи.
KINDS = ('llm', 'asr')

# Протоколы запросов. Встроенные шлюзы на OpenAI-совместимом протоколе добавляются как `openai`.
PROTOCOLS: dict[str, str] = {
    'openai': 'OpenAI-совместимый (chat/completions)',
    'anthropic': 'Anthropic Messages',
    'ollama': 'Ollama (свой сервер)',
    'deepseek': 'DeepSeek',
    'zai': 'Z.AI (GLM)',
    'mistral': 'Mistral',
    'speechmatics': 'Speechmatics (облако)',
    'deepgram': 'Deepgram (облако)',
    'assemblyai': 'AssemblyAI (облако)',
    'openai_asr': 'OpenAI Whisper API (облако)',
    'gladia': 'Gladia (облако)',
    'yandex': 'Yandex SpeechKit (облако)',
    'sber': 'SaluteSpeech, Сбер (облако)',
    'whisper': 'Своя модель на нашем сервере',
}

# Какие протоколы бывают у какого вида связи. Экран «Добавить» берёт выпадающий список отсюда:
# человек выбирает провайдера для разбора или для речи, а не угадывает по общему списку.
# В скобках — что нужно ввести, кроме ключа: остальное приходит из пресета.
PROTOCOLS_BY_KIND: dict[str, tuple[tuple[str, str], ...]] = {
    'llm': (
        ('mistral', 'Mistral'),
        ('zai', 'Z.AI (GLM)'),
        ('deepseek', 'DeepSeek'),
        ('anthropic', 'Claude (Anthropic)'),
        ('openai', 'Свой шлюз (OpenAI-совместимый)'),
        ('ollama', 'Ollama (свой сервер)'),
    ),
    'asr': (
        ('whisper', 'Своя модель на нашем сервере — бесплатно, без ключа'),
        ('speechmatics', 'Speechmatics — пробный период'),
        ('deepgram', 'Deepgram — 200 $ на пробу'),
        ('assemblyai', 'AssemblyAI — бесплатные часы на пробу'),
        ('openai_asr', 'OpenAI Whisper API — платно за минуты'),
        ('gladia', 'Gladia — бесплатные часы на пробу'),
        ('yandex', 'Yandex SpeechKit — распознавание Яндекса'),
        ('sber', 'SaluteSpeech — распознавание Сбера'),
    ),
}

# Готовые пресеты: заполнен адрес и модель, человеку остаётся вставить ключ. Пустое поле
# «Адрес» в форме раньше заставляло угадывать, а модель приходилось писать руками — отсюда
# и рождались нерабочие связки.
_ID_RE = re.compile(r'^[a-z0-9][a-z0-9_-]{0,31}$')


BUILTIN_CONNECTIONS: tuple[dict[str, Any], ...] = (
    # Вид связки: без модели не заработает ни понимание, ни расшифровка, поэтому адрес и модель
    # здесь обязательны — это и есть «правильная настройка», которую человек не должен искать.
    # --- понимание разговора -----------------------------------------------------------------
    {'id': 'deepseek', 'kind': 'llm', 'protocol': 'deepseek', 'title': 'DeepSeek',
     'base_url': 'https://api.deepseek.com', 'model': 'deepseek-chat',
     'cost': 'платно, копейки за встречу',
     'note': 'Ключ — на platform.deepseek.com. Хорошо разбирает русскую речь в задачи.'},
    {'id': 'zai', 'kind': 'llm', 'protocol': 'zai', 'title': 'Z.AI (GLM)',
     'base_url': 'https://api.z.ai/api/paas/v4', 'model': 'glm-4.6',
     'cost': 'платно, есть дешёвые модели',
     'note': 'Ключ — на z.ai. Адрес api.z.ai/api/paas/v4, модели GLM.'},
    {'id': 'mistral', 'kind': 'llm', 'protocol': 'mistral', 'title': 'Mistral',
     'base_url': 'https://api.mistral.ai/v1', 'model': 'mistral-small-latest',
     'cost': 'платно, есть бесплатный уровень с лимитом',
     'note': 'Ключ — на console.mistral.ai. Русский понимает, но слабее DeepSeek.'},
    {'id': 'anthropic', 'kind': 'llm', 'protocol': 'anthropic', 'title': 'Claude Sonnet',
     'base_url': 'https://api.anthropic.com', 'model': 'claude-sonnet-4-5',
     'cost': 'платно',
     'note': 'Ключ — на console.anthropic.com. Аккуратно отдаёт JSON.'},
    {'id': 'ollama-local', 'kind': 'llm', 'protocol': 'ollama', 'title': 'Ollama на своём сервере',
     'base_url': 'http://127.0.0.1:11434', 'model': 'qwen3:8b',
     'cost': 'бесплатно, работает на вашем железе',
     'note': 'Нужен запущенный ollama и скачанная модель. Адрес обязателен: из контейнера '
             '127.0.0.1 — это сам контейнер.'},
    # --- распознавание речи ------------------------------------------------------------------
    {'id': 'whisper-local', 'kind': 'asr', 'protocol': 'whisper', 'title': 'Своё распознавание (Whisper)',
     'base_url': 'http://voice-asr:8090', 'model': 'small',
     'cost': 'бесплатно, работает на нашем железе',
     'note': 'Открытая модель на процессоре рядом с сервером: ни ключа, ни оплаты за минуты. '
             'Качество ниже, чем у GigaAM-v3 (ему нужна видеокарта, которой у нас нет).'},
    {'id': 'speechmatics', 'kind': 'asr', 'protocol': 'speechmatics', 'title': 'Speechmatics',
     'base_url': 'wss://eu2.rt.speechmatics.com/v2',
     'cost': 'платно, есть пробный период',
     'note': 'Ключ — на portal.speechmatics.com. Бесплатного режима нет, после пробного — оплата.'},
    {'id': 'deepgram', 'kind': 'asr', 'protocol': 'deepgram', 'title': 'Deepgram',
     'base_url': 'https://api.deepgram.com/v1', 'model': 'nova-3',
     'cost': 'платно, 200 $ при регистрации',
     'note': 'Ключ — на console.deepgram.com. Быстро, хорошо держит русскую речь, дешёвые минуты.'},
    {'id': 'assemblyai', 'kind': 'asr', 'protocol': 'assemblyai', 'title': 'AssemblyAI',
     'base_url': 'https://api.assemblyai.com/v2', 'model': 'universal',
     'cost': 'платно, есть бесплатные часы',
     'note': 'Ключ — на assemblyai.com. Русский поддерживает, но уступает Deepgram по скорости.'},
    {'id': 'openai-asr', 'kind': 'asr', 'protocol': 'openai_asr', 'title': 'OpenAI Whisper API',
     'base_url': 'https://api.openai.com/v1', 'model': 'whisper-1',
     'cost': 'платно, 0,006 $ за минуту',
     'note': 'Ключ — на platform.openai.com. Тот же Whisper, но платно и по файлу целиком.'},
    {'id': 'gladia', 'kind': 'asr', 'protocol': 'gladia', 'title': 'Gladia',
     'base_url': 'https://api.gladia.io/v2', 'model': 'default',
     'cost': 'платно, есть бесплатные часы на пробу',
     'note': 'Ключ — на app.gladia.io. Много языков, включая русский, и готовые субтитры.'},
    {'id': 'yandex', 'kind': 'asr', 'protocol': 'yandex', 'title': 'Yandex SpeechKit',
     'base_url': 'https://stt.api.cloud.yandex.net/speech/v1/stt:recognize', 'model': 'ru-RU',
     'cost': 'платно, есть пробный грант',
     'note': 'Ключ — «ИД API-ключа» из Yandex Cloud (консоль → сервисный аккаунт → API-ключ). '
             'Время одной записи — до мегабайта звука; длиннее сервер ужимает сам.'},
    {'id': 'sber', 'kind': 'asr', 'protocol': 'sber', 'title': 'SaluteSpeech (Сбер)',
     'base_url': 'https://smartspeech.sber.ru/rest/v1', 'model': 'general',
     'cost': 'платно, есть пробный период',
     'note': 'Ключ авторизации — из кабинета developers.sber.ru → SaluteSpeech → ключ. '
             'Русский язык родной, длинные записи принимает файлом.'},
)


PRESETS_BY_ID: dict[str, dict[str, Any]] = {p['id']: dict(p) for p in BUILTIN_CONNECTIONS}


@dataclass
class Connection:
    """Одна ЗАВЕДЁННАЯ человеком связка. Пустые заготовки провайдеров здесь не живут — они в каталоге."""

    id: str
    kind: str
    protocol: str
    title: str
    base_url: str = ''
    model: str = ''
    key: str = ''
    preset: str = ''
    note: str = ''
    cost: str = ''
    added: float = 0.0
    _touch: float = field(default=0.0, repr=False)

    def public(self) -> dict[str, Any]:
        """Что можно показать: ключ — только фактом «есть» и последними четырьмя символами."""
        return {
            'id': self.id, 'kind': self.kind, 'protocol': self.protocol, 'title': self.title,
            'base_url': self.base_url, 'model': self.model, 'preset': self.preset,
            'builtin': bool(self.preset),
            'note': self.note, 'cost': self.cost,
            'key_set': bool(self.key), 'key_hint': _hint(self.key),
        }


def _hint(key: str) -> str:
    """Хвост ключа: по нему человек узнаёт «тот ли ключ», но восстановить ключ нельзя."""
    if not key:
        return ''
    # Знаки выравнивания Base64 («=») хвостом ключа ничего не говорят: отличить один ключ
    # от другого по «…Mg==» нельзя. Берём последние четыре значащих символа.
    tail = key.rstrip('=')
    return ('…' + tail[-4:]) if len(tail) > 2 else 'задан'


def _check_url(url: str, protocol: str = '') -> str:
    """Адрес провайдера. Схему дописываем, если человек её не написал: «api.deepgram.com» — обычный
    адрес, и ругаться на него незачем. Отказ — только когда это не адрес, и с подсказкой, что писать."""
    url = (url or '').strip()
    if not url:
        return ''
    hint = 'это не похоже на адрес сервера: нужен вид «имя.домен», например api.deepgram.com'
    # Полу-схема — это буквы, двоеточие и косая черта; «localhost:8090» — это имя и порт, а не схема.
    if re.match(r'^[a-z0-9]+:/(?!/)', url.lower()):
        raise ValueError('адрес должен начинаться с http:// или https:// — в «' + url.split(':', 1)[0]
                         + ':/» не хватает второй косой черты. Можно писать и вовсе без схемы: api.deepgram.com')
    candidate = url if '://' in url else ('wss://' if protocol == 'speechmatics' else 'https://') + url
    # Порт читаем сами: иначе питоновское сообщение про int уходит человеку по-английски.
    try:
        parts = urlsplit(candidate)
    except ValueError:
        raise ValueError('не получилось разобрать адрес: скорее всего, в порту не число. ' + hint)
    allowed = ('http', 'https') + (('wss',) if protocol == 'speechmatics' else ())
    if parts.scheme not in allowed:
        raise ValueError('схема «' + parts.scheme + '://» не подойдёт: адрес должен начинаться с http:// или https:// — остальное мы не сможем '
                         'открыть. Можно писать и вовсе без схемы: api.deepgram.com')
    # Хост разбираем по частям, а не строкой: «http:/api.deepgram.com» — это уже не адрес, хоть и
    # начинается похоже, а «localhost» и «voice-app» — обычные имена своего сервера.
    host = parts.hostname or ''
    if not host or any(ch.isspace() for ch in host) or '/' in host:
        raise ValueError(hint)
    if parts.port is not None and not 0 < parts.port < 65536:
        raise ValueError('порт в адресе должен быть числом от 1 до 65535.')
    return urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, parts.fragment))


@dataclass
class ConnectionList:
    """Список связок с активной записью для каждого вида. Потокобезопасен простым замком."""

    items: list[Connection] = field(default_factory=list)
    active: dict[str, str] = field(default_factory=dict)
    _lock: Any = field(default_factory=threading.Lock, repr=False)

    # --- чтение -------------------------------------------------------------

    def all(self) -> list[dict[str, Any]]:
        with self._lock:
            return [c.public() for c in self.items]

    def find(self, conn_id: str) -> Connection | None:
        with self._lock:
            for c in self.items:
                if c.id == conn_id:
                    return c
        return None

    def active_for(self, kind: str) -> Connection | None:
        """Связка вида, которой сервер работает сейчас. Нет выбранной — None, а не «какая-нибудь».

        Раньше здесь отдавалась первая связка вида. Это давало работу без выбора человека:
        достаточно было открыть список, и сервер уже звал незаказанного провайдера.
        """
        with self._lock:
            want = self.active.get(kind)
            if not want:
                return None
            for c in self.items:
                if c.id == want and c.kind == kind:
                    return c
        return None

    def snapshot(self) -> dict[str, Any]:
        """Всё состояние связок для записи на диск. Ключи здесь есть — наружу этот снимок не отдаётся."""
        with self._lock:
            return {'items': [{'id': c.id, 'kind': c.kind, 'protocol': c.protocol, 'title': c.title,
                               'base_url': c.base_url, 'model': c.model, 'key': c.key,
                               'preset': c.preset, 'note': c.note, 'cost': c.cost, 'added': c.added}
                              for c in self.items],
                    'active': dict(self.active)}

    def restore(self, items: list[dict[str, Any]], active: dict[str, str]) -> None:
        """Возвращает связки с диска при старте. Мусор пропускаем: файл мог править человек."""
        with self._lock:
            for raw in items:
                try:
                    conn = Connection(**{name: raw[name] for name in
                                         ('id', 'kind', 'protocol', 'title', 'base_url', 'model', 'key',
                                          'preset', 'note', 'cost', 'added') if name in raw})
                except (TypeError, ValueError):
                    continue
                self.items.append(conn)
            for kind, conn_id in active.items():
                if any(c.id == conn_id and c.kind == kind for c in self.items):
                    self.active[kind] = conn_id

    def view(self) -> dict[str, Any]:
        """Всё, что нужно экрану: список, активные и что из этого работает без ключа."""
        with self._lock:
            # «Активная» — та, которой сервер РАБОТАЕТ, а не только имя выбранной строки.
            # active_for отдаёт первую связку вида, если выбор сбросился (удалили активную) —
            # экран должен показывать то же, что идёт в работу, иначе человек видит одну,
            # а работает другая. Считаем по self.items напрямую: active_for берёт тот же замок,
            # и RLock из фонового потока дал бы дедлок на запросе /health.
            in_work: dict[str, str] = {}
            # Активных подключений по умолчанию НЕТ: пока человек сам не нажал «Работать этой»,
            # сервер не берёт ни провайдера по привычке, ни «первую попавшуюся» связку.
            # Иначе панель обещает работу, которой человек не выбирал.
            for kind in ('llm', 'asr'):
                want = self.active.get(kind)
                if want and any(c.id == want and c.kind == kind for c in self.items):
                    in_work[kind] = want
            return {'items': [c.public() for c in self.items],
                    'active': dict(self.active),
                    'in_work': in_work,
                    'protocols': {kind: [{'value': v, 'title': t} for v, t in pairs]
                                  for kind, pairs in PROTOCOLS_BY_KIND.items()},
                    # Каталог: из него экран формы «Добавить» берёт провайдера, модель и адрес.
                    # Он не список настроек — ничего не работает, пока человек не нажал «Добавить».
                    'presets': [dict(p) for p in BUILTIN_CONNECTIONS]}

    # --- изменение ----------------------------------------------------------

    def seed(self, connection: Connection) -> None:
        """Заготовка каталога в список не попадает: список — только то, что человек завёл сам.

        Метод оставлен для совместимости с прежним API и намеренно ничего не добавляет.
        """
        return None

    def add(self, raw: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """Заводит связку по выбору человека. Пустая заготовка провайдера связкой не считается."""
        kind = str(raw.get('kind') or '').strip().lower()
        if kind not in KINDS:
            return 400, {'error': 'bad_kind', 'message': 'Неизвестный вид связи: ' + (kind or 'пусто')
                                    + '. Ожидается llm (разбор) или asr (распознавание).'}
        protocol = str(raw.get('protocol') or '').strip().lower()
        # Выбор «готового провайдера» из каталога даёт модель, адрес и пояснение сразу: пустая
        # заготовка в списке — это то, чего владелец не просил.
        preset = PRESETS_BY_ID.get(str(raw.get('preset') or '').strip().lower(), {})
        if preset:
            protocol = str(preset['protocol'])
            kind = str(preset['kind'])
        if protocol not in PROTOCOLS:
            return 400, {'error': 'bad_protocol',
                         'message': 'Неизвестный протокол «' + (protocol or 'пусто') + '». Доступно: '
                                    + ', '.join(sorted(PROTOCOLS)) + '.'}
        title = str(raw.get('title') or preset.get('title') or '').strip()
        if not title:
            return 400, {'error': 'bad_title', 'message': 'Дайте связке имя — по нему вы будете её узнавать. '
                                                         'Например: «Mistral (мой ключ)».'}
        base_url = str(raw.get('base_url') or preset.get('base_url') or '').strip()
        if '/' not in base_url and '.' in base_url:
            base_url = preset.get('base_url') or base_url
        model = str(raw.get('model') or preset.get('model') or '').strip()
        # Модель и адрес из каталога — это не настройка человека: без ключа провайдер всё равно
        # не ответит. Работать заводим только то, что готово, — свой сервер без ключа считаем
        # готовым по адресу; своя модель whisper ключа не требует.
        key = str(raw.get('key') or '').strip()
        note = str(preset.get('note') or 'добавлено вами')
        cost = str(raw.get('cost') or preset.get('cost') or 'условия у провайдера').strip()
        # Без ключа работает только своя модель на нашем сервере. Свой сервер (Ollama) живёт адресом,
        # шлюз OpenAI-совместимый — ключом: без него он ответит отказом, и «работает» было бы ложью.
        # Адрес проверяем сразу, до любых «а ключ вставлен?»: иначе мусор сохраняется вместе с ключом.
        try:
            base_url = _check_url(base_url, protocol)
        except ValueError as exc:
            return 400, {'error': 'bad_url', 'message': 'Адрес не принят: ' + str(exc) + '.'}
        if protocol != 'whisper' and not key and not (protocol == 'ollama' and base_url):
            return 400, {'error': 'nothing_set',
                         'message': 'Вставьте ключ провайдера' + (' или укажите адрес' if protocol == 'ollama' else '')
                                    + ': без него связка не заработает, а в списке будет обещать работу.'}
        conn_id = str(raw.get('id') or '').strip().lower()
        if not conn_id:
            conn_id = self._slug(title)
        if not _ID_RE.match(conn_id):
            return 400, {'error': 'bad_id',
                         'message': 'Имя для ссылки («' + conn_id + '») может содержать только латинские буквы, '
                                    'цифры, дефис и подчёркивание.'}
        if protocol in ('openai', 'anthropic') and not base_url:
            return 400, {'error': 'need_url',
                         'message': 'Для своего шлюза нужен адрес: без него непонятно, куда отправлять запрос.'}
        with self._lock:
            if any(c.id == conn_id for c in self.items):
                return 409, {'error': 'already_exists', 'id': conn_id,
                             'message': 'Связка с таким именем уже есть. Выберите другое имя.'}
            # Готовность считаем по СВОИМ значениям человека, а не по модели из каталога:
            # модель из каталога стоит у всех, а без ключа провайдер не ответит.
            # Своё распознавание работает без ключа, свой сервер — по адресу.
            ready = bool(key) or protocol == 'whisper' or (protocol == 'ollama' and bool(base_url))
            conn = Connection(id=conn_id, kind=kind, protocol=protocol, title=title, base_url=base_url,
                              model=model, key=key, preset=str(raw.get('preset') or '').strip().lower(),
                              note=note, cost=cost, added=time.time())
            self.items.append(conn)
            # Первая ГОТОВАЯ связка вида сразу становится рабочей: иначе человек добавил и «ничего не
            # произошло». Неготовая ждёт ключа, а не изображает работу.
            if ready and not self.active.get(kind):
                self.active[kind] = conn_id
            return 201, {'connection': conn.public(), 'active': dict(self.active),
                         'message': 'Связка «' + title + '» добавлена.'}

    def update_key(self, conn_id: str, key: str, model: str | None = None,
                   base_url: str | None = None, title: str | None = None) -> tuple[int, dict[str, Any]]:
        """Меняет ключ/модель/адрес/имя у записи. Пустой ключ значит «стереть прежний»."""
        with self._lock:
            conn = next((c for c in self.items if c.id == conn_id), None)
            if conn is None:
                return 404, {'error': 'not_found', 'message': 'Такой связки нет.'}
            # Адрес проверяем до изменений: отказ не должен оставлять связку наполовину переписанной.
            new_url = conn.base_url
            if base_url is not None:
                try:
                    new_url = _check_url(base_url, conn.protocol)
                except ValueError as exc:
                    return 400, {'error': 'bad_url', 'message': 'Адрес не принят: ' + str(exc) + '.'}
            if key:
                conn.key = key.strip()
            else:
                # Пустой ключ — «уберите прежний»: человек не должен остаться с чужим ключом,
                # который он не может увидеть и потому не может проверить.
                conn.key = ''
            if model is not None:
                conn.model = model.strip()
            if title is not None:
                conn.title = title.strip() or conn.title
            conn.base_url = new_url
            return 200, {'connection': conn.public(), 'message': 'Сохранено.'}

    def remove(self, conn_id: str) -> tuple[int, dict[str, Any]]:
        """Удаляет связку, которую завёл человек. Заготовка провайдера остаётся в каталоге."""
        with self._lock:
            conn = next((c for c in self.items if c.id == conn_id), None)
            if conn is None:
                return 404, {'error': 'not_found', 'message': 'Такой связки нет.'}
            self.items = [c for c in self.items if c.id != conn_id]
            if self.active.get(conn.kind) == conn_id:
                # Удалили рабочую — вид остаётся без рабочей связки. Подставлять первую попавшуюся
                # нельзя: человек не выбирал её, и сервер молча пошёл бы звать чужого провайдера.
                self.active[conn.kind] = ''
            return 200, {'removed': conn_id, 'active': dict(self.active),
                         'message': 'Связка «' + conn.title + '» удалена.'}

    def activate(self, kind: str, conn_id: str) -> tuple[int, dict[str, Any]]:
        """Делает связку активной — то есть именно ею сервер будет работать."""
        with self._lock:
            conn = next((c for c in self.items if c.id == conn_id), None)
            if conn is None or conn.kind != kind:
                return 404, {'error': 'not_found',
                             'message': 'Такой связки для ' + ('разбора' if kind == 'llm' else 'распознавания')
                                        + ' нет.'}
            self.active[kind] = conn_id
            return 200, {'active': dict(self.active),
                         'message': 'Активная связка: «' + conn.title + '».'}

    def _slug(self, title: str) -> str:
        """Имя для ссылок из названия: латиница и цифры, остальное — дефис."""
        table = str.maketrans({'а': 'a', 'б': 'b', 'в': 'v', 'г': 'g', 'д': 'd', 'е': 'e', 'ё': 'e', 'ж': 'zh',
                               'з': 'z', 'и': 'i', 'й': 'y', 'к': 'k', 'л': 'l', 'м': 'm', 'н': 'n', 'о': 'o',
                               'п': 'p', 'р': 'r', 'с': 's', 'т': 't', 'у': 'u', 'ф': 'f', 'х': 'h', 'ц': 'c',
                               'ч': 'ch', 'ш': 'sh', 'щ': 'sch', 'ъ': '', 'ы': 'y', 'ь': '', 'э': 'e', 'ю': 'yu',
                               'я': 'ya'})
        slug = title.lower().translate(table)
        slug = re.sub(r'[^a-z0-9]+', '-', slug).strip('-')[:32]
        if slug and _ID_RE.match(slug) and not any(c.id == slug for c in self.items):
            return slug
        return 'conn-' + str(int(time.time() * 1000))[-8:]
