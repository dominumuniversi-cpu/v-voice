import 'dart:convert';
import 'dart:math' as math;

import 'package:flutter/foundation.dart' show debugPrint;

import 'digest_model.dart';

/// Транспорт HTTP: подменяется в тестах, поэтому логика клиента проверяется без сети.
abstract class HttpTransport {
  /// Возвращает (код ответа, тело).
  Future<(int, String)> post(String path, Map<String, dynamic> body, {Map<String, String>? headers});
  Future<(int, String)> get(String path, {Map<String, String>? headers});
}

/// Клиент нашего сервера (API v1).
///
/// Правила, которые здесь закреплены:
///  1. Любой ответ, кроме 200, превращается в понятную ошибку с кодом — приложение не молчит.
///  2. Тело читается как UTF-8: русский текст в ответах не должен превращаться в кракозябры.
///  3. Проверяемый ключ отправляется и НЕ сохраняется на телефоне: держим только в памяти экрана.
class ApiClient {
  ApiClient({required this.transport, required this.baseUrl, this.deviceToken = ''});

  /// Токен устройства: сервер пускает только своих. Пустой — сервер открыт (режим разработки).
  final String deviceToken;

  /// Заголовки доступа. Единственное место, где рождается токен, — иначе он появится
  /// в нескольких местах и в одном из них забудется.
  Map<String, String>? get _headers =>
      deviceToken.isEmpty ? null : {'Authorization': 'Bearer ' + deviceToken};

  /// Есть ли с кем говорить: задан адрес сервера.
  ///
  /// Зачем спрашивать ДО отправки: без адреса каждый тик открывал сессию наугад, и экран
  /// показывал «не добежало» вместо «сервер не настроен». Так человек видит причину, а не догадку.
  Future<bool> hasConnection() async => baseUrl.trim().isNotEmpty;

  /// Что сервер знает о моделях: готов ли разбор речи и понимание.
  ///
  /// Зачем это на телефоне: ключи живут на сервере, и человек должен видеть там ли их подключили,
  /// иначе он будет искать поле для ключа, которого больше нет.
  Future<Map<String, dynamic>?> fetchHealth() async {
    final (code, body) = await transport.get('/api/v1/health', headers: _headers);
    if (code != 200) return null;
    final data = _safeDecode(body);
    final settings = data['settings'];
    return settings is Map ? Map<String, dynamic>.from(settings) : null;
  }

  /// Отправляет одобренные человеком задачи во внешние системы.
  ///
  /// Почему сюда приходит уже одобренное: сервер отвергает неодобренное намеренно.
  /// Приложение не решает за человека, что попадёт в его задачник.
  Future<ExportResult> exportItems(
    String sessionId,
    List<Item> items,
    Map<String, String> targets,
  ) async {
    final approved = items.where((i) => i.approved).toList();
    if (approved.isEmpty) return const ExportResult(0, 0, 0, 'Ни одна задача не одобрена — отправлять нечего.');
    final (code, body) = await transport.post(
      '/api/v1/sessions/' + sessionId + '/export',
      {
        'targets': targets,
        'items': approved.map((i) => i.toJson()).toList(),
      },
      headers: _headers,
    );
    final data = _safeDecode(body);
    if (code != 200) {
      final message = (data['message'] ?? '').toString();
      return ExportResult(0, 0, 0, message.isNotEmpty ? message : 'Сервер ответил кодом ' + code.toString() + '.');
    }
    final sent = (data['sent'] is num) ? (data['sent'] as num).toInt() : 0;
    final failed = (data['failed'] is num) ? (data['failed'] as num).toInt() : 0;
    // Сервер отдельно считает задачи, которые НЕ ушли из-за отсутствия цитаты. Раньше это число
    // терялось, и человек считал, что ушли все одобренные. Молчать о потерянной задаче нельзя:
    // задача, которую он видел и одобрил, должна иметь судьбу.
    final skipped = (data['skipped'] is num) ? (data['skipped'] as num).toInt() : 0;
    final problems = <String>[];
    if (failed > 0) problems.add('Не дошли до ' + failed.toString() + ' адресатов.');
    if (skipped > 0) {
      problems.add('Не отправлено без цитаты: ' + skipped.toString() +
          '. Сервер не берёт задачу, у которой нет дословной фразы из разговора.');
    }
    return ExportResult(sent, failed, skipped, problems.join(' '));
  }

  /// Открывает сессию заранее, до появления записи.
  ///
  /// Зачем: живому тексту нужен идентификатор, а он раньше появлялся только при загрузке
  /// готового файла — то есть живой текст не мог начаться никогда.
  Future<String?> openSession() async {
    final (code, body) = await transport.post('/api/v1/sessions/open', {}, headers: _headers);
    final data = _safeDecode(body);
    if (code != 200) {
      lastLiveProblem = 'Сервер не открыл сессию (код ' + code.toString() + ').';
      return null;
    }
    final id = (data['session_id'] ?? '').toString();
    return id.isEmpty ? null : id;
  }

  /// Отправляет кусок звука и возвращает накопленный текст разговора.
  ///
  /// Молчаливый отказ при обрыве: живой текст вспомогательный, и падение одного куска
  /// не должно стирать то, что уже показано человеку.
  /// Сколько кусков звука не дошло до сервера. Показывается человеку — тишина в тексте
  /// не должна выглядеть как «там ничего не говорили».
  int chunksLost = 0;

  /// Громкость куска в RMS, 0..1, по PCM16. Считается ЗДЕСЬ, до отправки: тишину в конференции
  /// незачем гнать через мобильный интернет — час молчания стоит человеку ~110 МБ трафика.
  static double rmsOf(List<int> pcm16) {
    if (pcm16.length < 2) return 0;
    var sum = 0.0;
    var n = 0;
    for (var i = 0; i + 1 < pcm16.length; i += 2) {
      // Младший байт первым: так приходит PCM16 с Android и iOS.
      var s = (pcm16[i] & 0xFF) | ((pcm16[i + 1] << 8) & 0xFFFF);
      if (s >= 0x8000) s -= 0x10000;
      sum += s.toDouble() * s;
      n++;
    }
    if (n == 0) return 0;
    return math.sqrt(sum / n) / 32768.0;
  }

  /// Тише порога — тишина или гул комнаты: отправлять незачем.
  /// 0.006 RMS — примерно -44 dBFS: тихая речь громче, вентилятор и гул — тише.
  static const double audibleThreshold = 0.006;

  bool isAudible(List<int> pcm) => rmsOf(pcm) >= audibleThreshold;

  Future<String?> sendLiveChunk(String sessionId, List<int> pcm) async {
    if (pcm.isEmpty) return null;
    final (int code, String body) reply;
    try {
      reply = await transport.post(
        '/api/v1/sessions/' + sessionId + '/stream',
        {'pcm_base64': base64Encode(pcm)},
        headers: _headers,
      );
    } catch (_) {
      // Обрыв сети превращаем в обычный «кусок не дошёл», а не бросаем наружу. Раньше здесь
      // исключение вылетало наружу, счётчик потерь не рос, и человек видел замерший текст
      // без единого слова о том, что связь пропала.
      lastLiveProblem = 'Связь с сервером прервалась — часть текста может быть неполной.';
      return null;
    }
    final (code, body) = reply;
    if (code != 200) {
      lastLiveProblem = 'Сервер не принял кусок звука (код ' + code.toString() + ').';
      // Сервер при сбое распознавания отдаёт уже услышанное. Выбросить тело — значит стереть
      // с экрана весь текст разговора из-за одного неудачного куска.
      final kept = (_safeDecode(body)['text'] ?? '').toString();
      return kept.isEmpty ? null : kept;
    }
    final data = _safeDecode(body);
    final text = (data['text'] ?? '').toString();
    lastLiveProblem = '';
    return text.isEmpty ? null : text;
  }

  /// Почему последний кусок живого текста не прошёл. Пустая строка — всё хорошо.
  String lastLiveProblem = '';

  /// Сколько звука сервер уже принял по этой сессии. Ноль — запись ещё не начиналась.
  ///
  /// Зачем отдельно от живого текста: телефон пишет разговор ЧАС и держит файл у себя.
  /// Пересылать этот файл целиком после «Стоп» нельзя — один запрос на час звука не доезжает,
  /// и человек видит «1:36» вместо разговора. Звук идёт кусками по ходу, а сервер склеивает.
  Future<int?> startRecordingAudio(String sessionId) async {
    final (code, body) = await transport.post(
      '/api/v1/sessions/' + sessionId + '/audio/start', <String, dynamic>{}, headers: _headers);
    final data = _safeDecode(body);
    if (code == 409 && data['error'] == 'already_finished') {
      // Сессию уже закрыли разбором: начать приём заново нельзя. Для догона это «делать
      // нечего», и телефон не будет возить звук без конца.
      lastLiveProblem = '';
      alreadyFinished = true;
      return null;
    }
    if (code != 200) {
      lastLiveProblem = 'Сервер не открыл запись (код ' + code.toString() + ').';
      return null;
    }
    final offset = data['offset'];
    return offset is int ? offset : 0;
  }

  /// Докладывает кусок звука. offset — сколько байт звука телефон уже отправил до этого куска.
  ///
  /// Возвращает "сколько принято" или null, если не дошло. Повтор ящика после обрыва безопасен:
  /// сервер не пишет один и тот же звук дважды.
  Future<int?> appendRecordingAudio(String sessionId, List<int> pcm, int offset) async {
    final (int code, String body) reply;
    try {
      reply = await transport.post(
        '/api/v1/sessions/' + sessionId + '/audio/append',
        {'pcm_base64': base64Encode(pcm), 'offset': offset},
        headers: _headers,
      );
    } catch (e) {
      // Сервер не ответил вовсе. Причину называем словами: пустое поле выглядело как «всё
      // хорошо», и вызывающий не отличал обрыв связи от отказа сервера. Саму ошибку тоже
      // называем — без неё в телефоне не понять, что это было: отказ DNS, таймаут или сброс.
      lastAudioProblem = 'Сервер не ответил — звук пока не ушёл.';
      debugPrint('[vvoice] append offset=' + offset.toString() + ' не ушёл: ' + e.toString());
      return null;
    }
    final (code, body) = reply;
    final data = _safeDecode(body);
    if (code == 409 && data['error'] == 'already_finished') {
      // Сессию уже закрыли — досылать некуда. Говорим это прямо, а не числом-обманкой:
      // «сколько принято» идёт и в счётчик на экране, и «почти бесконечность» там врёт.
      alreadyFinished = true;
      return null;
    }
    if (code != 200) {
      // Место на сервере кончилось — это не «сеть моргнула». Говорим прямо, иначе человек
      // будет ждать записи, которой уже не будет.
      if (code == 507) {
        lastAudioProblem = (data['message'] ?? 'На сервере кончилось место.').toString();
      } else {
        lastAudioProblem = 'Сервер не принял звук (код ' + code.toString() + ').';
      }
      return null;
    }
    lastAudioProblem = '';
    final received = data['received'];
    return received is int ? received : null;
  }

  /// Завершает приём: сервер проставляет длины в заголовке записи.
  Future<bool> finishRecordingAudio(String sessionId) async {
    final (code, body) = await transport.post(
      '/api/v1/sessions/' + sessionId + '/audio/finish', <String, dynamic>{}, headers: _headers);
    return code == 200;
  }

  /// Почему звук не дошёл до сервера. Пустая строка — сервер ещё ничего не сказал.
  ///
  /// Пустая строка значит «причина не в сервере» (обрыв назван отдельной фразой), а не
  /// «причина неизвестна»: вызывающий повторяет кусок только тогда, когда отказа сервера нет.
  String lastAudioProblem = '';

  /// Сервер закрыл приём по этой сессии: досылать больше некуда. Ставится ответом 409.
  bool alreadyFinished = false;

  /// Докладывает текст, распознанный самим телефоном (без сети и без оплаты).
  ///
  /// Зачем: на телефоне распознавание уже есть, и оно слышит даже тихие минуты, которые
  /// облачный поток пропускает как шум. Без этого итоговая расшифровка после «Стоп» не увидит
  /// сказанного за эти минуты вовсе.
  Future<bool> pushPhoneText(String sessionId, List<Map<String, dynamic>> segments) async {
    if (segments.isEmpty) return true;
    final (code, _body) = await transport.post(
      '/api/v1/sessions/' + sessionId + '/live-text',
      {'segments': segments}, headers: _headers);
    return code == 200;
  }

  /// Просит сервер разобрать загруженную запись.
  ///
  /// Почему отдельный шаг: разбор может идти минуты, и держать экран в ожидании одного запроса —
  /// значит получить таймаут там, где всё работает. Здесь только запуск; результат читается отдельно.
  /// «Разбирать только участников»: чужие голоса остаются в расшифровке, но не превращаются в задачи.
  /// По умолчанию выключено — на командной встрече иначе коллегам не досталось бы задач.
  bool membersOnly = false;

  Future<bool> startAnalysis(String sessionId) async {
    lastAnalysisProblem = '';
    final (code, body) = await transport.post(
      '/api/v1/sessions/' + sessionId + '/analyze',
      membersOnly ? {'members_only': true} : {},
      headers: _headers,
    );
    final data = _safeDecode(body);
    // 200 — запущено; 503/404/502 — настоящая проблема, о ней говорим честно.
    if (code == 200) return true;
    final message = (data['message'] ?? '').toString();
    lastAnalysisProblem = message.isNotEmpty ? message : 'Сервер ответил кодом ' + code.toString() + '.';
    return false;
  }

  /// Почему разбор не удалось запустить. Пустая строка — всё хорошо или запуска не было.
  String lastAnalysisProblem = '';

  /// Отправляет запись на сервер и возвращает идентификатор сессии (или null с причиной в lastUploadProblem).
  ///
  /// Почему base64: транспорт уже проверен на JSON-путях, и отдельный двоичный протокол
  /// означал бы ещё один непроверенный кусок. Цена — примерно треть лишнего объёма, которую
  /// платим только в момент загрузки.
  /// tolerateExisting — «такой разговор уже есть» (409) считать успехом: звук уже лежит
  /// на сервере под этим id, и повтор после обрыва не должен выглядеть отказом.
  Future<String?> uploadSession(List<int> audioBytes, {String? sessionId, bool tolerateExisting = false}) async {
    // sessionId задан — дозаписываем звук в сессию, открытую под живой текст. Без этого
    // у живой встречи не было файла, и разбор отвечал «записи нет».
    lastUploadProblem = '';
    if (audioBytes.isEmpty) {
      lastUploadProblem = 'Запись пустая — отправлять нечего.';
      return null;
    }
    final encoded = base64Encode(audioBytes);
    final payload = <String, dynamic>{'audio_base64': encoded};
    if (sessionId != null && sessionId.isNotEmpty) payload['session_id'] = sessionId;
    final (code, body) = await transport.post('/api/v1/sessions', payload, headers: _headers);
    final data = _safeDecode(body);
    if (code == 409 && tolerateExisting) {
      // «Такой разговор уже есть» — это не отказ: звук уже на сервере под этим же id,
      // и повторная отправка после обрыва не должна выглядеть ошибкой.
      final kept = (data['session_id'] ?? sessionId ?? '').toString();
      return kept.isEmpty ? null : kept;
    }
    if (code != 200) {
      final message = (data['message'] ?? '').toString();
      lastUploadProblem = message.isNotEmpty ? message : 'Сервер ответил кодом ' + code.toString() + '.';
      return null;
    }
    final id = (data['session_id'] ?? '').toString();
    if (id.isEmpty) {
      lastUploadProblem = 'Сервер не вернул идентификатор сессии.';
      return null;
    }
    return id;
  }

  /// Почему последняя загрузка не удалась. Пустая строка — всё хорошо или загрузки не было.
  String lastUploadProblem = '';

  /// Почему последний запрос разбора ничего не вернул.
  /// Пустая строка — всё в порядке или запроса ещё не было.
  /// Без этого экран показывал пустоту, и человек читал её как «приложение не поняло разговор».
  String lastDigestProblem = '';

  final HttpTransport transport;
  final String baseUrl;

  /// Проверка ключа провайдера (FR-24).
  Future<(String verdict, String message)> probe(String provider, String apiKey) async {
    final (code, body) = await transport.post('/api/v1/probe', {'provider': provider, 'api_key': apiKey}, headers: _headers);
    if (code == 200) {
      final data = jsonDecode(body) as Map<String, dynamic>;
      return ((data['verdict'] ?? 'unknown').toString(), (data['message'] ?? '').toString());
    }
    if (code == 400) {
      final data = _safeDecode(body);
      return ('rejected', (data['message'] ?? 'Сервер отклонил запрос проверки.').toString());
    }
    return ('rejected', 'Сервер ответил кодом ' + code.toString() + '.');
  }

  /// Проверка элемента разбора против расшифровки — тем же правилом, что на сервере.
  Future<(bool ok, String reason)> validateItem(Map<String, dynamic> item, String transcript) async {
    final (code, body) = await transport.post('/api/v1/items/validate', {'item': item, 'transcript': transcript}, headers: _headers);
    if (code == 200) return (true, '');
    final data = _safeDecode(body);
    if (code == 422) return (false, (data['reason'] ?? 'цитаты нет в расшифровке').toString());
    return (false, (data['message'] ?? 'Ошибка сервера: ' + code.toString()).toString());
  }

  /// Готовый разбор с сервера. Возвращает null, если сервер не дал выжимку — приложение не выдумывает.
  /// Расшифровка в выбранном формате: txt, md, srt, vtt. Возвращает текст файла как есть.
  ///
  /// Почему не через fetchDigest: расшифровка — это файл, а не JSON. Человеку нужен тот же текст,
  /// который он потом откроет в заметках или смонтирует в видео, а не обёртка вокруг него.
  Future<(String? text, String problem)> fetchTranscript(String sessionId, String format) async {
    // Заголовки обязательны: с включённым замком сервер без токена ответит 401, и человек
    // увидит «не удалось» вместо своей расшифровки.
    final (code, body) = await transport
        .get('/api/v1/sessions/' + sessionId + '/transcript?format=' + format, headers: _headers);
    if (code != 200) {
      final failed = _safeDecode(body);
      final message = (failed['message'] ?? '').toString();
      return (null, message.isNotEmpty ? message : 'Сервер ответил кодом ' + code.toString() + '.');
    }
    return (body, '');
  }

  Future<Digest?> fetchDigest(String sessionId) async {
    final (code, body) = await transport.get('/api/v1/sessions/' + sessionId + '/digest', headers: _headers);
    if (code != 200) {
      // Не молчим: пустой экран без причины человек читает как «приложение не поняло».
      final failed = _safeDecode(body);
      final message = (failed['message'] ?? '').toString();
      lastDigestProblem = message.isNotEmpty ? message : 'Сервер ответил кодом ' + code.toString() + '.';
      return null;
    }
    var data = _safeDecode(body);
    if (data.isEmpty) {
      lastDigestProblem = 'Сервер прислал пустой ответ.';
      return null;
    }
    // Старые серверы отдавали обёртку конвейера, где разбор лежал во вложенном поле. Без этой
    // развёртки экран показывал пустоту при успешном разборе — и понять, что виноват формат, было некому.
    final nested = data['digest'];
    if (nested is Map && !data.containsKey('summary')) {
      data = Map<String, dynamic>.from(nested);
    }
    return Digest.fromJson(data);
  }

  Map<String, dynamic> _safeDecode(String body) {
    try {
      final decoded = jsonDecode(body);
      return decoded is Map<String, dynamic> ? decoded : <String, dynamic>{};
    } catch (_) {
      return <String, dynamic>{};
    }
  }
}

/// Итог отправки в задачник: сколько ушло, сколько не дошло, сколько отброшено и почему.
class ExportResult {
  const ExportResult(this.sent, this.failed, this.skipped, this.problem);
  final int sent;
  final int failed;
  final int skipped;
  final String problem;
}
