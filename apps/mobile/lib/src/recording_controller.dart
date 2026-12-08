import 'dart:async';

import 'audio_file.dart';

/// Состояния записи. Единый словарь с Android/iOS: idle | recording | paused | stopped.
enum RecordingState { idle, preparing, recording, paused, stopped, unavailable }

/// Абстракция нативного моста записи.
///
/// У нас две нативные реализации (Android Kotlin, iOS Swift) с одним контрактом
/// `vvoice/recording`: start() -> "ok" | "denied" | "not_allowed_in_background" | "start_failed",
/// stop() -> "ok". Тесты подставляют фейковый мост, поэтому логика экрана проверяется
/// без телефона — это единственный способ проверить её здесь, где Flutter SDK нет.
abstract class RecordingBridge {
  Future<String> start();
  Future<String> stop();
  Stream<Map<String, dynamic>> get events;

  /// Ограничивает ли система работу приложения в фоне. На Xiaomi/Huawei/Oppo — часто да,
  /// и тогда запись обрывается без предупреждения. По умолчанию false: тестовые бриджи
  /// не обязаны знать про батарею.
  Future<bool> batteryRestricted() async => false;

  /// Пауза записи. Звук на паузе не пишется и не уходит на сервер.
  /// По умолчанию пусто: тестовый бридж не обязан уметь паузу, и это видно по отсутствию эффекта.
  Future<void> pause() async {}

  /// Продолжить с того места, где остановились.
  Future<void> resume() async {}

  /// Записи на телефоне. Пусто по умолчанию: тестовые бриджи не обязаны знать про файлы.
  Future<List<Map<String, Object>>> listRecordings() async => const [];

  /// Открыть системный экран, где человек снимает ограничение сам.
  /// Код исхода: "диалог" (системный запрос), "список" (общий список приложений),
  /// "недоступно" (прошивка не даёт ни того, ни другого).
  Future<String> openBatterySettings() async => 'недоступно';

  /// Просьба службе записи самой дослать звук на сервер. Пусто по умолчанию: тестовому
  /// бриджу нечего досылать, а экран от этого не должен ломаться.
  Future<void> requestSync() async {}

  /// Адрес сервера и ключ для догона в фоне: служба записи досылает звук сама.
  Future<void> putSyncConfig(String baseUrl, String deviceToken) async {}

  /// Отчёт о сбое: путь к сохранённому файлу или null. По умолчанию — ничего.
  Future<String?> saveReport() async => null;

  /// Версия приложения для показа на экране. По умолчанию пусто (тесты, настольные сборки).
  Future<String?> appVersion() async => null;

  /// Журнал шагов записи. По умолчанию пусто: на настольных сборках его нет.
  Future<String?> readSteps() async => null;

  /// Записать строку в тот же журнал шагов, что показывает readSteps.
  /// По умолчанию — ничего: тестовому бриджу журнал не нужен.
  Future<void> noteStep(String text) async {}

  /// Сессия, куда служба записи уже дослала звук целиком. Спрашиваем при открытии разбора:
  /// событие в этот момент экран мог пропустить, пока его самого не было на экране.
  Future<String> acceptedSession() async => '';

  /// Что служба делает прямо сейчас: idle, preparing, recording, paused, stopped.
  /// Нужно для честной сверки сразу после старта, когда событие и ответ идут вразнобой.
  Future<String> currentState() async => '';

  /// Когда служба последний раз сообщала об ошибке (мс устройства, 0 — не было).
  /// Тестовый бридж ошибок не хранит — и это видно по нулю.
  Future<int> lastErrorAt() async => 0;


}

/// Ошибки записи в человеческом виде: человек должен понимать, что случилось.
class RecordingError {
  static String explain(String code) {
    switch (code) {
      case 'denied':
        return 'Микрофон запрещён. Разрешите доступ в настройках телефона.';
      case 'not_allowed_in_background':
        return 'Запись можно начать только с открытого экрана приложения. Откройте его и нажмите «Слушаю» снова.';
      case 'audio_focus_lost':
        // Звонок или другой диктофон забрали микрофон. Запись может продолжаться как тишина —
        // человек должен узнать это сразу, а не при разборе пустого файла.
        return 'Микрофон занят: идёт звонок или другое приложение записывает звук. Пока так, разговор может не записаться.';
      case 'start_failed':
        // Android 8–11 не знает о запрете запуска из фона, но система может отказать иначе.
        // Причина без объяснения читается как «ничего не произошло».
        return 'Телефон не дал включить запись. Закройте другие приложения и нажмите «Слушаю» ещё раз.';
      case 'mic_unavailable':
        return 'Микрофон недоступен: его нет на устройстве или он занят другим приложением. Закройте его и нажмите «Слушаю» ещё раз.';
      case 'mic_silent':
        // Android 11+ не отдаёт микрофон приложению с признаком тревоги (звонок, другой
        // диктофон): AudioRecord при этом «работает», но отдаёт нули. Человек должен
        // узнать это сразу, а не по пустой расшифровке через час.
        return 'Микрофон отдаёт тишину: его держит звонок или другое приложение. Завершите звонок и нажмите «Слушаю» ещё раз.';
      case 'session_failed':
      case 'engine_failed':
        return 'Не удалось включить запись на этом устройстве. Перезапустите приложение.';
      case 'write_failed':
      case 'disk_full':
        return 'Место на телефоне закончилось или память недоступна — запись остановлена. Освободите место и начните заново: уже записанное сохранено.';
      case 'recording_interrupted':
        return 'Запись прервана звонком или будильником. Если система разрешит, она продолжится сама.';
      case 'input_lost':
        return 'Пропал микрофон: отключились наушники или микрофон занят. Подключите его и начните заново.';
      case 'resume_failed':
        return 'Не удалось продолжить запись после звонка. Начните новую.';
      case 'paused':
        return 'Запись на паузе.';
      default:
        return 'Ошибка записи: ' + code;
    }
  }
}

/// Логика экрана «Слушаю».
///
/// Правила, которые здесь закреплены (и проверяются тестом):
///  1. Нельзя начать запись второй раз, пока идёт первая — двойное нажатие не создаёт две сессии.
///  2. При любом отказе состоянии остаётся idle, человеку показывается причина.
///  3. Живой текст обновляется только по событиям моста — никакого опроса таймером.
///  4. Остановка мгновенная: «Стоп» не спрашивает подтверждения и не блокирует экран.
class RecordingController {
  RecordingController(this.bridge);

  final RecordingBridge bridge;
  RecordingState state = RecordingState.idle;

  /// Уровень сигнала 0..1 из нативного слоя. Ноль — «ничего не слышим», не «тихо».
  /// Пока натив не присылает уровень, значение остаётся 0.
  double level = 0;
  String lastError = '';

  /// Сессия, звук которой служба записи уже дослала целиком и закрыла. Пусто — ещё не закрыта.
  String acceptedByServer = '';

  /// Записи, лежащие на телефоне (после сбоя их видно и можно разобрать).
  Future<List<Map<String, Object>>> listRecordings() => bridge.listRecordings();

  /// Что делать, когда служба записи просит дослать звук. Ставит экран, пока он открыт:
  /// в фоне экрана нет, но служба всё равно догоняет — она живёт дольше него.
  void Function()? syncListener;

  /// Сказать службе записи: «догоняй сейчас».
  Future<void> requestNativeSync() => bridge.requestSync();

  /// Отдать службе адрес сервера и ключ. Без них фоновый догон не знает, куда слать звук.
  Future<void> putSyncConfig(String baseUrl, String deviceToken) =>
      bridge.putSyncConfig(baseUrl, deviceToken);

  /// Сохраняет отчёт о сбое на телефон и возвращает путь к файлу.
  Future<String?> saveReport() => bridge.saveReport();

  Future<String?> appVersion() => bridge.appVersion();

  Future<String?> readSteps() => bridge.readSteps();

  Future<void> noteStep(String text) => bridge.noteStep(text);

  /// Открыть системный экран ограничений. Код исхода — как у моста.
  Future<String> openBatterySettings() => bridge.openBatterySettings();

  /// Запоминает, что звук этой записи уже целиком на сервере. Экран больше не возит её заново.
  ///
  /// Привязка к файлу ставится здесь же: цифра «на сервере» относится к конкретной записи,
  /// и брать её от прошлого разговора нельзя — на экране вышло бы «на сервере 22:00 из 0:03».
  void markAccepted(String session) {
    if (session.isEmpty) return;
    acceptedByServer = session;
    acceptedPath = lastSavedPath;
  }

  /// Новая запись — новые счётчики: прошлое «всё на сервере» к ней не относится.
  void forgetAccepted() {
    acceptedByServer = '';
    acceptedPath = '';
  }

  /// Сколько звука сервер уже принял по записям, которые дослала служба, байт.
  ///
  /// Считается только для закрытого приёма: пока звук идёт, честного объёма у службы нет.
  /// -1 — «нельзя узнать», и тогда экран оставляет свою цифру как есть.
  Future<int> acceptedBytes() async {
    if (acceptedByServer.isEmpty) return -1;
    final path = await _lastAcceptedPath();
    if (path.isEmpty) return -1;
    // Принят другой разговор? Тогда про эту запись служба ничего не знает, и подставлять
    // размер прошлого файла в цифру «на сервере» нельзя: новая запись покажется уже доехавшей.
    if (path != acceptedPath) return -1;
    final size = await fileSizeOf(path);
    return size > 44 ? size - 44 : 0;
  }

  /// Путь к записи, которую служба довезла целиком (его же она отдала событием "saved").
  Future<String> _lastAcceptedPath() async => lastSavedPath;

  /// Спросить у службы, что она делает прямо сейчас.
  ///
  /// Зачем: событие state=recording приходит изнутри start(), а ответ на старт — после него.
  /// Экран мог перерисоваться по старому состоянию и откатить полученное. Прямой вопрос
  /// у службы расставляет всё по местам, и журнал это подтверждает словами.
  Future<String> refreshState() async {
    try {
      final live = await bridge.currentState();
      if (live.isNotEmpty) {
        final parsed = RecordingState.values.firstWhere(
          (s) => s.name == live,
          orElse: () => state,
        );
        if (parsed != state) {
          state = parsed;
          _changes.add('state');
        }
      }
    } catch (e) {
      // Служба не ответила: оставляем как есть, событие всё равно придёт.
    }
    return state.name;
  }

  /// Спросить у службы, дослала ли она разговор целиком, и запомнить ответ.
  Future<String> refreshAccepted() async {
    final session = await bridge.acceptedSession();
    if (session.isNotEmpty) markAccepted(session);
    return acceptedByServer;
  }

  /// Путь к последней сохранённой записи (пустой, пока ничего не сохранено).
  /// Нужен, чтобы разбор знал, какую запись отправлять на сервер.
  String lastSavedPath = '';

  /// Какой файл служба признала принятым целиком. Служит привязкой для acceptedBytes():
  /// цифра «на сервере» относится к конкретной записи, а не к приложению вообще.
  String acceptedPath = '';

  /// Последний кусок звука от натива (PCM 16 бит) и счётчик полученных кусков.
  /// Верхний слой забирает кусок и отправляет его на сервер; контроллер сам ничего не отправляет.
  List<int>? lastAudioChunk;

  /// Сколько кусков звука пришло. Ноль при включённой записи означает тишину в канале.
  int audioChunksReceived = 0;

  /// Длительность последней записи в миллисекундах.
  int lastDurationMs = 0;
  String liveText = '';

  /// Фразы, распознанные самим телефоном. Складываются по ходу записи и уходят на сервер:
  /// без них итоговая расшифровка не увидит сказанного за тихие минуты.
  final List<Map<String, dynamic>> phoneSegments = <Map<String, dynamic>>[];

  /// Последняя законченная фраза с телефона — чтобы человек видел текст, даже если облако молчит.
  String phoneText = '';

  /// Свободное место на телефоне, байт. -1 — ещё не спрашивали.
  int freeBytes = -1;

  /// Час разговора — это около 115 МБ. Предупреждаем за час до конца, а не за минуту.
  bool get storageLow => freeBytes >= 0 && freeBytes < bytesPerHour * 1.5;

  /// Сколько запись занимает за час: 16 кГц, 16 бит, моно.
  static const int bytesPerHour = 16000 * 2 * 3600;

  /// «Место на телефоне: останется около 1 ч 10 мин». Пустая строка — места достаточно.
  String storageHint() {
    if (!storageLow) return '';
    final hours = freeBytes / bytesPerHour;
    final h = hours.floor();
    final m = ((hours - h) * 60).round();
    final left = h > 0 ? h.toString() + ' ч ' + m.toString() + ' мин' : m.toString() + ' мин';
    return 'На телефоне осталось ' + (freeBytes ~/ (1024 * 1024)).toString() + ' МБ — хватит примерно на ' + left + '.';
  }

  /// Сколько звука сервер уже принял по текущей записи, байт. -1 — приём ещё не начинался.
  ///
  /// Зачем показывать: при обрыве связи запись на телефоне продолжается, а до сервера доезжает
  /// позже. Без этой строки человек видит «пишется» и не знает, что часть звука ещё в пути.
  int serverReceivedBytes = -1;

  /// Сколько байт записи уже лежит на телефоне. Растёт по ходу — по нему видно, что пишется.
  ///
  /// Считается из фактического размера файла, а не из таймера: таймер идёт и на паузе, и при
  /// обрыве, а файл показывает ровно то, что человек уже записал.
  int localBytes = 0;

  /// Часы:минуты записи для строки состояния. Пусто — запись ещё не началась.
  ///
  /// Имя без глагола проверка связности не видит: она ищет вызовы функций, а выглядит это
  /// как поле. Всё, что может быть вызвано, называется глаголом — так ищем.
  String text() {
    final total = (lastDurationMs / 1000).round();
    final h = total ~/ 3600;
    final m = (total % 3600) ~/ 60;
    final s = total % 60;
    String two(int v) => v < 10 ? '0' + v.toString() : v.toString();
    return h > 0 ? h.toString() + ':' + two(m) + ':' + two(s) : two(m) + ':' + two(s);
  }

  /// Честное предупреждение о проблеме, из-за которой текст может быть неполным.
  /// Отдельно от liveText: человек должен видеть и сам текст, и оговорку к нему.
  String liveWarning = '';

  final StreamController<String> _changes = StreamController<String>.broadcast();
  Stream<String> get changes => _changes.stream;
  StreamSubscription<Map<String, dynamic>>? _sub;

  void bind() {
    _sub ??= bridge.events.listen((event) {
      if (event['type'] == 'state') {
        state = _parse(event['value'] as String?);
        // Служба подтвердила старт (или что-то иное) — ждать больше нечего.
        _confirmTimer?.cancel();
        _confirmTimer = null;
        _emit();
      } else if (event['type'] == 'error') {
        lastError = RecordingError.explain(event['code'] as String? ?? 'unknown');
        _emit();
      } else if (event['type'] == 'live') {
        // Живой текст может прийти и от натива (если распознавание пойдёт на устройстве),
        // и от серверного потока через тот же мост. Пустая строка не затирает сказанное.
        final text = event['value'] as String?;
        if (text != null && text.isNotEmpty) liveText = text;
        _emit();
      } else if (event['type'] == 'audio') {
        // Кусок звука для онлайн-распознавания. Не копим: держать в памяти всю запись —
        // верный способ уронить телефон на длинном разговоре.
        final pcm = event['pcm'];
        if (pcm is List<int> && pcm.isNotEmpty) {
          lastAudioChunk = pcm;
          audioChunksReceived++;
        }
      } else if (event['type'] == 'saved') {
        // Файл готов: путь приходит от натива сразу после финализации WAV.
        final path = event['path'] as String?;
        if (path != null && path.isNotEmpty) {
          lastSavedPath = path;
          acceptedPath = path;
          final ms = event['duration_ms'];
          lastDurationMs = ms is num ? ms.toInt() : 0;
          _emit();
        }
      } else if (event['type'] == 'server_accepted') {
        // Служба записи сама дослала звук и закрыла приём. Экран отпускает файл: снова
        // открывать к нему сессию нельзя, а повторять пересылку того же звука — вредно.
        final session = event['session'] as String?;
        if (session != null && session.isNotEmpty) {
          acceptedByServer = session;
          _emit();
        }
      } else if (event['type'] == 'phone_text') {
        // Телефон расшифровал фразу сам: без сети и без оплаты. Это не ответ облака —
        // складываем отдельно, чтобы потом доложить на сервер и показать в итоге.
        final text = (event['text'] as String?)?.trim() ?? '';
        if (text.isNotEmpty) {
          final start = (event['start_s'] as num?)?.toDouble() ?? 0.0;
          final end = (event['end_s'] as num?)?.toDouble() ?? start;
          phoneSegments.add(<String, dynamic>{
            'text': text,
            'start_s': start,
            'end_s': end,
            'final': event['final'] == true,
          });
          // Показать сразу: человек должен видеть, что тихие минуты не потеряны.
          if (event['final'] == true) phoneText = text;
          _emit();
        }
      } else if (event['type'] == 'storage') {
        final raw = event['free_bytes'];
        if (raw is int) {
          freeBytes = raw;
          _emit();
        }
      } else if (event['type'] == 'level') {
        // Натив присылает RMS (0..1). Неизвестный формат не должен ронять поток.
        final raw = event['value'];
        if (raw is num) level = raw.toDouble().clamp(0, 1).toDouble();
        _emit();
      }
    }, onError: (Object error) {
      lastError = 'Связь с записью потеряна: ' + error.toString();
      state = RecordingState.unavailable;
      _emit();
    }, cancelOnError: false);
    // Поток событий закрылся без явной ошибки — нативная часть «отвалилась». Молча оставлять
    // «запись идёт» нельзя: человек должен видеть, что его больше не слушают.
    _sub!.onDone(() {
      if (state == RecordingState.recording || state == RecordingState.paused) {
        lastError = 'Нативная часть записи остановилась. Проверьте, что приложение не выгружено системой.';
        state = RecordingState.unavailable;
        _emit();
      }
    });
  }

  /// Возвращает ответ натива ("ok" | "denied" | …): экран объясняет отказ человеку,
  /// а не молчит. Раньше результат терялся здесь, и «нажал — ничего не произошло»
  /// было буквальным описанием поведения.
  /// Страховка на случай, если служба не подтвердит старт.
  Timer? _confirmTimer;

  /// Сколько ждать подтверждения: служба поднимается за доли секунды,
  /// пять секунд — заведомо больше, чтобы не рубить честный старт на медленном телефоне.
  static const int confirmTimeoutMs = 5000;

  /// Когда началась текущая подготовка: по ней «Готовлю…» перестаёт быть вечным.
  DateTime? _preparingSince;

  Future<String> start() async {
    if (state == RecordingState.recording) return 'ok';
    // Готовка висит дольше шести секунд — службы не дождались. Раньше экран запирал
    // кнопку навсегда («возврат раньше, чем служба подтвердила старт»), и приложение
    // выглядело мёртвым. Теперь повтор разрешён, а счётчик просто сбрасывается.
    final since = _preparingSince;
    if (state == RecordingState.preparing &&
        (since == null || DateTime.now().difference(since).inSeconds > 6)) {
      _preparingSince = null;
    }
    // Идёт подготовка, которая ещё не застряла, — второй проход не нужен, и «Готовлю…»
    // остаётся честным. Застрявшую разрешаем пропустить: она уже соврала человеку.
    if (state == RecordingState.preparing && _preparingSince != null) return 'preparing';
    lastError = '';
    // «Готовлюсь» ставим ДО вызова натива: служба может подтвердить старт раньше,
    // чем вернётся ответ, и поздняя установка перетёрла бы уже пришедшее "recording".
    state = RecordingState.preparing;
    _preparingSince = DateTime.now();
    _awaitServiceConfirmation();
    _emit();
    final result = await bridge.start();
    _preparingSince = null;
    if (result == 'ok') {
      // Служба отвечает "ok" сразу после startForegroundService — до того, как откроется
      // микрофон. Если за пару секунд она не сказала ни "recording", ни ошибку, спрашиваем
      // её напрямую: иначе экран остался бы на «Готовлю…» и человек решил бы, что запись
      // не началась, хотя она идёт (или наоборот — что идёт, хотя уже упала).
      Future<void>.delayed(const Duration(milliseconds: 1500), () async {
        if (state != RecordingState.preparing) return;
        final live = await refreshState();
        if (!_changes.isClosed) _changes.add(live);
      });
    } else {
      state = RecordingState.idle;
      lastError = RecordingError.explain(result);
    }
    _emit();
    return result;
  }

  /// Ждёт подтверждения от службы: без него кнопка не должна показывать «пишу».
  ///
  /// Если событие не пришло за [confirmTimeoutMs], экран возвращает кнопку и объясняет:
  /// зависшее «Готовлю…» хуже честного «не получилось».
  void _awaitServiceConfirmation() {
    _confirmTimer?.cancel();
    _confirmTimer = Timer(const Duration(milliseconds: confirmTimeoutMs), () {
      if (state != RecordingState.preparing) return;
      state = RecordingState.idle;
      lastError = 'Запись не подтвердилась: служба не сообщила о старте. Попробуйте ещё раз.';
      _emit();
    });
  }

  /// Пауза. Состояние меняется только после ответа натива: показать «на паузе», когда запись
  /// на самом деле идёт, — худшая из ошибок для диктофона.
  Future<void> pause() async {
    if (state != RecordingState.recording) return;
    await bridge.pause();
    state = RecordingState.paused;
    _emit();
  }

  /// Продолжение после паузы.
  Future<void> resume() async {
    if (state != RecordingState.paused) return;
    await bridge.resume();
    state = RecordingState.recording;
    _emit();
  }

  /// «Стоп». Запись ведёт нативная служба, поэтому здесь один вызов и одно состояние.
  ///
  /// Остановленная запись (служба уже прислала "stopped") второй раз не останавливается:
  /// звук к этому моменту сохранён, повторный вызов только разбудил бы службу — а старт
  /// из фона с микрофоном платформа может запретить.
  Future<void> stop() async {
    // Остановленная запись второй раз не останавливается: повтор ничего не меняет, а нативный
    // вызов зря будил бы службу (старт из фона с микрофоном платформа может запретить).
    if (state != RecordingState.recording && state != RecordingState.paused) return;
    try {
      await bridge.stop();
    } finally {
      // Служба могла уже прислать "stopped" своим событием: состояние не младше правды.
      if (state != RecordingState.stopped) {
        state = RecordingState.stopped;
        _emit();
      }
    }
  }

  RecordingState _parse(String? value) {
    switch (value) {
      case 'recording':
        return RecordingState.recording;
      case 'paused':
        return RecordingState.paused;
      case 'stopped':
        return RecordingState.stopped;
      default:
        return RecordingState.idle;
    }
  }

  void _emit() {
    if (!_changes.isClosed) _changes.add(state.name);
  }

  Future<void> dispose() async {
    await _sub?.cancel();
    await _changes.close();
  }
}
