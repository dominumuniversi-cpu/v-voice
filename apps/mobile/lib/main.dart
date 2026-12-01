import 'dart:async';

import 'package:flutter/material.dart';

import 'src/api_client.dart';
import 'src/audio_file.dart';
import 'src/consent_model.dart';
import 'src/digest_loader.dart';
import 'src/consent_store.dart';
import 'src/prefs_key_value_store.dart' as prefs;
import 'src/method_channel_bridge.dart';
import 'src/prefs_server_store.dart';
import 'src/recording_controller.dart';
import 'src/server_progress.dart';
import 'src/level_meter.dart';
import 'src/recovered_screen.dart';
import 'src/server_error_text.dart';
import 'src/server_scope.dart';
import 'src/session_model.dart';
import 'src/settings_screen.dart';
import 'src/theme.dart';

/// Что человек выбрал в предупреждении об ограничениях батареи.
///
/// Отдельное значение на каждую кнопку, а не bool: «Разрешить» и «Всё равно начать» —
/// разные действия, и раньше оба сводились к одному, из-за чего настройки открывались
/// поверх живого диалога.
enum _BatteryChoice { later, startAnyway, openSettings }


/// Точка входа. Экран один: «Слушаю» -> живой текст -> выжимка и задачи.
void main() => runApp(const VoiceApp());

class VoiceApp extends StatelessWidget {
  const VoiceApp({super.key});

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: 'Умный диктофон',
      debugShowCheckedModeBanner: false,
      theme: VVTheme.dark(),
      home: ServerScopeLoader(
        store: PrefsServerStore(),
        tokenStore: PrefsTokenStore(),
        // Решение «доверять ли сертификату стенда» живёт там же, где адрес: одной строкой в памяти.
        trustStore: PrefsServerStore(key: 'server_trust_self_signed'),
        // Адрес и токен читаются до первого экрана: иначе настройки не действовали бы вовсе.
        child: (_) => ListenScreen(controller: RecordingController(MethodChannelBridge())),
      ),
    );
  }
}

/// Почему запись не ушла на сервер — словами, а не классом исключения.
///
/// Отдельная функция: одна и та же причина приходит из трёх мест экрана, и объяснять её
/// по-разному было бы нечестно. Сертификат — не «ошибка приложения», а решение человека,
/// которое он может принять в настройках, поэтому текст называет этот выход.
String _readProblem(Object error) {
  if (ServerErrorText.isCertificate(error)) return 'Запись не отправлена. ' + ServerErrorText.certificate;
  return 'Не удалось прочитать запись: ' + error.toString();
}

/// Главный экран. Правило интерфейса проекта: одна главная кнопка, индикатор записи
/// постоянно на виду, никаких подтверждений перед остановкой.
class ListenScreen extends StatefulWidget {
  const ListenScreen({super.key, required this.controller});

  final RecordingController controller;

  @override
  State<ListenScreen> createState() => _ListenScreenState();
}

class _ListenScreenState extends State<ListenScreen> with WidgetsBindingObserver {
  final SessionModel session = SessionModel();
  Timer? _ticker;

  /// Периодический догон звука на сервер: работает и в фоне, пока жив процесс приложения.
  Timer? _catchUpTimer;
  final ConsentStore consentStore = ConsentStore(store: prefs.PrefsKeyValueStore());

  /// Идёт отправка записи на сервер: кнопка разбора в это время не врёт «готово».
  bool _uploading = false;

  /// Идентификатор сессии на сервере для последней успешной отправки.
  String? _sessionId;

  /// Уже отправленных кусков: контроллер хранит только последний, поэтому сравниваем счётчик.
  int _sentChunks = 0;

  /// Сколько кусков оказались тишиной и не ушли в сеть.
  int _quietChunks = 0;

  /// Отправка идёт: не плодим параллельные запросы, иначе куски придут вразнобой.
  bool _sendingChunk = false;

  /// Идентификатор сессии для живого текста (открывается заранее, без записи).
  String? _liveSessionId;

  /// Забирает новый кусок звука у контроллера и отправляет на сервер.
  ///
  /// Почему по счётчику, а не по событию: контроллер уведомляет о любом изменении (уровень,
  /// состояние), и без защиты каждый тик отправлял бы один и тот же кусок заново.
  Future<void> _pumpLiveAudio() async {
    if (_sendingChunk) return;
    final received = widget.controller.audioChunksReceived;
    if (received <= _sentChunks) return;
    final chunk = widget.controller.lastAudioChunk;
    if (chunk == null || chunk.isEmpty) return;
    final scope = ServerScope.maybeOf(context);
    if (scope == null) return;
    final api = scope.config.api;
    // Тишину не гоняем через мобильный интернет: час молчания — это десятки мегабайт трафика
    // человека и ни одного слова в расшифровке.
    if (!api.isAudible(chunk)) {
      _sentChunks = received;
      _quietChunks += 1;
      return;
    }
    _sendingChunk = true;
    _sentChunks = received;
    try {
      _liveSessionId ??= await api.openSession();
      final id = _liveSessionId;
      if (id == null) return;
      var text = await api.sendLiveChunk(id, chunk);
      if (text == null) {
        // Одна повторная попытка: чаще всего это моргнувшая сеть, а не отказ сервера.
        // Терять сказанное молча нельзя — «умный диктофон», который пропускает слова, хуже диктофона.
        text = await api.sendLiveChunk(id, chunk);
        if (text == null) api.chunksLost += 1;
      }
      if (!mounted) return;
      final got = text;
      if (got != null && got.isNotEmpty) {
        setState(() => widget.controller.liveText = got);
      } else if (api.chunksLost > 0) {
        setState(() => widget.controller.liveWarning =
            'Часть звука не дошла до сервера (' + api.chunksLost.toString() + '). Текст может быть неполным.');
      }
    } finally {
      _sendingChunk = false;
    }
  }

  /// Секунды как «1:36»: человек сверяет эту строку со временем разговора, а не с числом байт.
  /// Текст строки состояния записи: «<время> записано · на сервере N из M · отставание X».
  ///
  /// Таймер — это время записи; «на сервере» — сколько звука сервер принял. Две разные
  /// величины в одной строке нарочно: рядом видно, отстаёт ли отправка и насколько.
  String _statusLine(RecordingController c) {
    final progress = _serverProgress(c);
    final parts = <String>[];
    // «Записано» — из файла, а не из таймера: на паузе таймер идёт, а звук не прибавляется,
    // и цифра разошлась бы с «из M». Крупный таймер над строкой показывает другое — время
    // с начала сессии, включая паузы, и это видно по его ходу.
    if (c.localBytes > 0) parts.add('записано ' + mmss(c.localBytes));
    parts.add(progress.mainText());
    final lag = progress.lagText();
    if (lag != null) parts.add(lag);
    // «звук ещё на телефоне N» — подпись, ради которой server_progress и заведён:
    // отставание здесь выглядит очередью, а не сбоем.
    final phone = progress.phoneText();
    if (phone != null) parts.add(phone);
    if (c.phoneText.isNotEmpty) parts.add('телефон слышит: "' + c.phoneText + '"');
    return parts.join(' · ');
  }

  /// Цифры приёма для экрана: сколько на сервере и сколько всего записано.
  ///
  /// Итого — не таймер, а факт: размер файла записи на телефоне. Таймер врёт при
  /// паузах и обрывах, а файл — нет.
  ServerProgress _serverProgress(RecordingController c) =>
      ServerProgress(receivedBytes: c.serverReceivedBytes, totalBytes: c.localBytes);

  /// Открывает разбор: сначала убеждается, что запись отправлена, иначе разбирать нечего.
  Future<void> _openDigest(ApiClient api) async {
    final path = widget.controller.lastSavedPath;
    // Запись по ходу разговора уже едет на сервер кусками. Догоняем остаток и закрываем приём,
    // вместо того чтобы пересылать весь файл заново: именно эта пересылка обрывалась на длинной
    // записи, оставляя от часа «1:36».
    //
    // Служба записи может дослать разговор целиком без экрана (экран в фоне событий не получает).
    // Тогда сессия уже закрыта, и её идентификатор спрашиваем у службы, а не у памяти экрана.
    final accepted = await widget.controller.refreshAccepted();
    if (accepted.isNotEmpty && path.isNotEmpty) {
      if (mounted) setState(() => _uploading = true);
      final started = await api.startAnalysis(accepted);
      if (mounted) setState(() => _uploading = false);
      if (!started && mounted) widget.controller.lastError = api.lastAnalysisProblem;
      if (!mounted) return;
      final digestReady = await Navigator.of(context).push<bool>(
        MaterialPageRoute<bool>(builder: (_) => DigestLoader(api: api, sessionId: accepted)),
      );
      // Файл стираем только после показанного разбора — правило, общее для всех ветвей:
      // без него неудачный запуск разбора стоил бы человеку единственной копии разговора.
      final removed = digestReady == true ? await deleteRecording(path) : false;
      if (digestReady == true && !removed && mounted) {
        ScaffoldMessenger.of(context).showSnackBar(const SnackBar(
          content: Text('Разбор получен, но запись с телефона удалить не удалось — она останется в памяти приложения.'),
        ));
      }
      return;
    }
    final liveId = _liveSessionId;
    if (liveId != null && path.isNotEmpty) {
      if (mounted) setState(() => _uploading = true);
      // Смотрим на РЕЗУЛЬТАТ догона, а не на «последняя ошибка пуста»: неудачная отправка
      // тоже очищает поле, и запись без недоставленного хвоста удалили бы с телефона молча.
      final caughtUp = await _pumpRecordingAudio(api);
      if (mounted) setState(() => _uploading = false);
      if (caughtUp) {
        await api.finishRecordingAudio(liveId);
        final started = await api.startAnalysis(liveId);
        if (!started && mounted) widget.controller.lastError = api.lastAnalysisProblem;
        if (!mounted) return;
        final ready = await Navigator.of(context).push<bool>(
          MaterialPageRoute<bool>(builder: (_) => DigestLoader(api: api, sessionId: liveId)),
        );
        // Файл с телефона стираем только после показанного разбора: не удалось показать —
        // значит копия разговора нужна.
        if (ready == true) {
          final removed = await deleteRecording(path);
          if (!removed && mounted) {
            ScaffoldMessenger.of(context).showSnackBar(const SnackBar(
              content: Text('Разбор получен, но запись с телефона удалить не удалось — она останется в памяти приложения.'),
            ));
          }
        }
        return;
      }
    }
    // Куски не доехали целиком (место на сервере или долгий обрыв). Файл пробуем дослать одним
    // запросом под тем же идентификатором: «такая запись уже есть» — это успех, а не отказ.
    if (liveId != null && path.isNotEmpty) {
      try {
        final bytes = await readFileBytes(path);
        // 409 «уже есть» — это не отказ: звук уже лежит на сервере под этим же id.
        await api.uploadSession(bytes, sessionId: liveId, tolerateExisting: true);
      } catch (_) {
        // Не вышло и так — о разборе скажем словами ниже, а не оставим человека в догадках.
      }
      final started = await api.startAnalysis(liveId);
      if (!started && mounted) widget.controller.lastError = api.lastAnalysisProblem;
      if (!mounted) return;
      final ready = await Navigator.of(context).push<bool>(
        MaterialPageRoute<bool>(builder: (_) => DigestLoader(api: api, sessionId: liveId)),
      );
      if (ready == true) await deleteRecording(path);
      return;
    }
    _sessionId = null;
    if (path.isEmpty) {
      // Записи нет — экран разбора сам объяснит, чего не хватает, без выдумок.
      if (!mounted) return;
      await Navigator.of(context).push(
        MaterialPageRoute<void>(builder: (_) => DigestLoader(api: api)),
      );
      return;
    }
    // Живой режим: сессия открыта, но звук на сервере не сохранён (живой текст шёл кусками).
    // Файл записи — единственный путь к точному разбору, поэтому грузим его под тем же id.
    if (_sessionId != null && path.isNotEmpty) {
      setState(() => _uploading = true);
      try {
        final bytes = await readFileBytes(path);
        final id = await api.uploadSession(bytes, sessionId: _sessionId);
        if (!mounted) return;
        setState(() => _uploading = false);
        if (id == null) {
          widget.controller.lastError = api.lastUploadProblem;
        } else {
          // Разбор не начинается сам — ни после загрузки, ни по живому тексту.
          // Без этого живая встреча грузилась и навсегда оставалась «ещё не готов».
          final started = await api.startAnalysis(id);
          if (!started && mounted) widget.controller.lastError = api.lastAnalysisProblem;
        }
      } catch (e) {
        if (mounted) setState(() => _uploading = false);
        widget.controller.lastError = _readProblem(e);
      }
    }
    if (_sessionId == null) {
      setState(() => _uploading = true);
      try {
        final bytes = await readFileBytes(path);
        final id = await api.uploadSession(bytes);
        if (!mounted) return;
        if (id == null) {
          setState(() {
            _uploading = false;
            widget.controller.lastError = api.lastUploadProblem;
          });
          return;
        }
        _sessionId = id;
        // Запись на сервере есть, но разбор сам не начнётся: просим явно.
        // Ошибку запуска не глотаем — иначе экран покажет «ещё не готов» вместо настоящей причины.
        final started = await api.startAnalysis(id);
        if (!started && mounted) {
          setState(() {
            _uploading = false;
            widget.controller.lastError = api.lastAnalysisProblem;
          });
          return;
        }
      } catch (e) {
        if (mounted) {
          setState(() {
            _uploading = false;
            widget.controller.lastError = _readProblem(e);
          });
        }
        return;
      }
      if (mounted) setState(() => _uploading = false);
    }
    if (!mounted) return;
    final sessionId = _sessionId;
    // Экран вернёт true только если разбор ДЕЙСТВИТЕЛЬНО получен с сервера.
    final digestReady = await Navigator.of(context).push<bool>(
      MaterialPageRoute<bool>(builder: (_) => DigestLoader(api: api, sessionId: sessionId)),
    );
    // Файл стираем лишь после показанного разбора. Ошибка на сервере не повод удалять с телефона
    // единственную копию разговора: человек увидел бы «не удалось» и потерял запись навсегда.
    if (digestReady == true && sessionId != null && path.isNotEmpty) {
      // Неудачное удаление — не повод пугать, но и не повод молчать: место на телефоне
      // кончится ровно тогда, когда его будет жалко. Одна спокойная строка.
      final removed = await deleteRecording(path);
      if (!removed && mounted) {
        ScaffoldMessenger.of(context).showSnackBar(const SnackBar(
          content: Text('Разбор получен, но запись с телефона удалить не удалось — она останется в памяти приложения.'),
        ));
      }
    }
  }

  /// Сколько звука уже записано на телефоне — берётся из файла, а не из таймера.
  Future<void> _refreshLocalBytes() async {
    if (_audioPath.isEmpty) return;
    try {
      final size = await fileSizeOf(_audioPath);
      if (!mounted) return;
      // Заголовок WAV (44 байта) звуком не считается: без этой поправки лента начиналась
      // бы с «на телефоне 0:00», когда разговора ещё нет.
      final audio = size > 44 ? size - 44 : 0;
      if (audio != widget.controller.localBytes) {
        setState(() => widget.controller.localBytes = audio);
      }
    } catch (e) {
      // Файл мог исчезнуть между тиками (удалён, разобран) — не беда, следующий тик поправит.
    }
  }

  /// Сколько звука сервер уже принял: спрашиваем службу, если она везёт сама.
  ///
  /// Нужна именно служба: экран досылает только когда сам ведёт приём, а в фоне звук едет
  /// без него. Без этого вопроса главная цифра экрана врала бы — показывала бы меньше, чем есть.
  Future<void> _refreshAccepted() async {
    try {
      final session = await widget.controller.refreshAccepted();
      if (!mounted || session.isEmpty) return;
      // Служба закрыла приём: сколько звука принято — это размер потока минус заголовок.
      final bytes = await widget.controller.acceptedBytes();
      if (!mounted || bytes < 0) return;
      if (bytes != widget.controller.serverReceivedBytes) {
        setState(() => widget.controller.serverReceivedBytes = bytes);
      }
    } catch (e) {
      // Службы может не быть — тогда цифру ведёт собственный догон экрана.
    }
  }

  /// Отправляет на сервер звук, который уже записан на телефоне, но ещё не доехал.
  ///
  /// Зачем: телефон пишет разговор час и держит файл у себя. Раньше после «Стоп» весь файл шёл
  /// одним запросом — и не доезжал (человек видел «1:36» вместо часа). Теперь звук едет кусками
  /// по ходу записи: каждый следующий — только то, чего сервер ещё не имеет. Связь пропала —
  /// догон повторится, а запись на телефоне тем временем продолжается.
  Future<bool> _pumpRecordingAudio(ApiClient api) {
    // Один догон за раз: второй проход читал бы тот же указатель и слал бы те же куски.
    // Ждущий просто дождётся результата идущего — и получит его ответ.
    final current = _syncFuture;
    if (current != null) return current;
    final pending = _runningSync(api);
    _syncFuture = pending;
    return pending.whenComplete(() {
      if (identical(_syncFuture, pending)) _syncFuture = null;
    });
  }

  /// Сам проход догона. Возвращает true, если весь звук записи на сервере.
  Future<bool> _runningSync(ApiClient api) async {
    final path = widget.controller.lastSavedPath;
    if (path.isEmpty) return true;
    // Запись сменилась (новый файл) — старый указатель про другую запись ничего не значит.
    // Сначала это, потом «всё уже на сервере»: служба могла закрыть ПРОШЛУЮ сессию, и с новым
    // файлом это означало бы «отправлять нечего» — а новая встреча осталась бы на телефоне.
    if (_audioPath != path) _forgetAudioStream();
    _audioPath = path;
    // Служба записи дослала этот файл сама — второй раз те же байты на сервер не отправляем.
    if (widget.controller.acceptedByServer.isNotEmpty && _audioOffset == null) return true;
    // Без адреса сервера и ключа гнать звук некуда: стартовать сессию наугад — это лишний запрос
    // и ложное «сессия открыта». Такой же отказ, как «сервер не ответил», и наверх пойдёт
    // честное «ещё не всё на сервере», а запись останется на телефоне.
    if (!await api.hasConnection()) return false;
    final sessionId = _liveSessionId ??= await api.openSession();
    if (sessionId == null) return false;
    // Тип явный и не «int?»: компилятор Dart иначе выводит из «??=» тип int?, и все проверки
    // ниже в этом теле считались «возможно null» — сборка APK падала на «offset < size».
    // Такое ловит только настоящая компиляция: наши проверки форматирования этого не видели.
    final started = await api.startRecordingAudio(sessionId);
    if (started == null) {
      if (api.alreadyFinished) {
        // Сессию уже закрыли, а новая запись ждёт своей: открываем свежую, иначе звук
        // второй записи уехал бы в чужой разбор или не уехал вовсе.
        _forgetAudioStream();
        _audioPath = path;
        return false;
      }
      _audioOffset = null;
      return false;
    }
    var offset = _audioOffset = started;
    var size = await fileSizeOf(path);
    var closedByService = false;
    // Сколько кусков подряд не прошло на этом проходе без объяснения от сервера.
    var silentFailures = 0;
    // Заголовок WAV не звук: сервер принимает его, но длину записи считает по данным.
    while (offset < size) {
      final (chunk, next) = await readChunkFrom(path, offset, _audioChunkBytes);
      if (chunk.isEmpty) break;
      // Куска не должно ждать следующего тика: при отставании на десятки мегабайт
      // один тик в секунду отправил бы 128 КБ в секунду — двадцать пять минут на час записи.
      final sentFrom = next - chunk.length;
      var received = await api.appendRecordingAudio(sessionId, chunk, sentFrom);
      if (received == null && !api.alreadyFinished) {
        // Один повтор того же куска: чаще всего это моргнувшая сеть, а не отказ сервера.
        // Без него тик тихо пропускал кусок, указатель уходил вперёд, и на сервере оставалась
        // дыра — при часе разговора в итоге там оказывалось полторы минуты.
        received = await api.appendRecordingAudio(sessionId, chunk, sentFrom) ??
            await api.appendRecordingAudio(sessionId, chunk, sentFrom);
      }
      if (received == null) {
        if (api.alreadyFinished) {
          // Сессию уже закрыли — скорее всего сама служба, дослав остаток в фоне.
          // Не говорим «всё дошло», пока не спросим службу: иначе файл стёрли бы с телефона.
          closedByService = true;
          break;
        }
        // Сервер назвал причину (место кончилось, кусок не годится) — повторять внутри тика
        // бессмысленно: одинаковый отказ крутил бы один и тот же кусок без конца.
        if (api.lastAudioProblem.isNotEmpty) {
          if (mounted) setState(() => widget.controller.liveWarning = api.lastAudioProblem);
          return false;
        }
        // Сеть моргнула без ответа. Указатель остаётся на куске, поэтому следующий проход
        // повторит его, а не пропустит. Но проходов без единого успеха больше трёх подряд
        // не продолжаем: связь пропала целиком, и крутить десятки мегабайт вхолостую незачем.
        silentFailures += 1;
        if (silentFailures >= 3) return false;
        continue;
      }
      // Тип называем явно и объявляем один раз на весь кусок: у переменной, которой присвоили
      // «??» выше, компилятор видит int?, и объявить её позже места использования нельзя.
      final int accepted = received;
      if (received < sentFrom + chunk.length) {
        // Сервер не принял хвост целиком — просим его байты на следующем заходе.
        offset = _audioOffset = accepted;
        size = await fileSizeOf(path);
        continue;
      }
      offset = _audioOffset = accepted;
      if (mounted) setState(() => widget.controller.serverReceivedBytes = accepted);
      size = await fileSizeOf(path);
    }
    if (closedByService) {
      final accepted = await widget.controller.refreshAccepted();
      if (accepted.isNotEmpty) return true;
      // Приём закрыли, а служба о доставке ничего не знает: считаем недосланным,
      // файл остаётся на телефоне, и человек его не потеряет.
      _forgetAudioStream();
      _audioPath = path;
      return false;
    }
    // Фразы, распознанные самим телефоном, тоже уходят на сервер: без них тихие минуты
    // пропадут из итоговой расшифровки. Отправляем после звука — они про этот же звук.
    if (widget.controller.phoneSegments.isNotEmpty) {
      final sent = await api.pushPhoneText(sessionId, List<Map<String, dynamic>>.from(widget.controller.phoneSegments));
      if (sent) widget.controller.phoneSegments.clear();
    }
    // Дошли до конца файла — значит на сервере весь звук, а не «последний кусок прошёл».
    return true;
  }

  /// Сколько байт звука отправлять за раз. 128 КБ — это четыре секунды: при обрыве теряется
  /// максимум столько, а обрывов при мобильной сети много.
  static const int _audioChunkBytes = 128 * 1024;


  /// Сколько байт записи сервер уже принял. null — приём ещё не начинался.
  int? _audioOffset;

  /// К какому файлу относится счётчик [_audioOffset]. Новая запись — новый приём с нуля.
  String _audioPath = '';

  /// Забывает приём: следующая запись начнёт его заново, а не продолжит чужой.
  void _forgetAudioStream() {
    _audioOffset = null;
    _liveSessionId = null;
    _audioPath = '';
    // «Звук уже на сервере» — про прошлую запись: к новой оно не относится.
    widget.controller.forgetAccepted();
    // И цифра в строке тоже: иначе первые секунды новой встречи экран показывал бы
    // «на сервере 22:00» от прошлого разговора — ровно та ложь, которую мы убираем.
    widget.controller.serverReceivedBytes = -1;
    widget.controller.localBytes = 0;
  }

  /// Идущий догон звука. Второй проход не запускается — ждущий получает этот же результат.
  Future<bool>? _syncFuture;

  /// Отправляет на разбор запись, найденную на телефоне.
  ///
  /// Отдельно от [_openDigest]: тот берёт последнюю запись контроллера, а здесь файл выбран
  /// человеком, и живого режима у него нет — только «загрузить и разобрать».
  Future<void> _analyzeRecovered(ApiClient api, String path) async {
    setState(() => _uploading = true);
    String? id;
    try {
      final bytes = await readFileBytes(path);
      id = await api.uploadSession(bytes);
      if (id == null) {
        widget.controller.lastError = api.lastUploadProblem;
      } else {
        final started = await api.startAnalysis(id);
        if (!started) widget.controller.lastError = api.lastAnalysisProblem;
      }
    } catch (e) {
      widget.controller.lastError = _readProblem(e);
    }
    if (!mounted) return;
    setState(() => _uploading = false);
    await Navigator.of(context).push(
      MaterialPageRoute<void>(builder: (_) => DigestLoader(api: api, sessionId: id)),
    );
  }

  /// Показывает записи на телефоне и даёт отправить любую на разбор.
  ///
  /// Зачем: после падения процесса файл остаётся целым, но экран о нём не знает.
  /// Раньше такой разговор было не вернуть — он лежал рядом и пропадал.
  Future<void> _openRecordings(ApiClient api) async {
    final list = await widget.controller.listRecordings();
    if (!mounted) return;
    await Navigator.of(context).push(
      MaterialPageRoute<void>(
        builder: (ctx) => RecoveredScreen(
          recordings: list,
          onOpen: (path) {
            Navigator.of(ctx).pop();
            _analyzeRecovered(api, path);
          },
          onDelete: (path) async {
            await deleteRecording(path);
            if (ctx.mounted) Navigator.of(ctx).pop();
          },
        ),
      ),
    );
  }

  /// Согласие на запись: приложение слушает чужие голоса, и человек должен знать это заранее.
  ConsentModel consent = ConsentModel(
    version: '2026-11-01',
    terms: const [
      'Приложение слушает разговор через микрофон и сохраняет расшифровку.',
      'Текст и записи хранятся на указанном вами сервере, а не пересылаются третьим лицам без вашего ведома.',
      'Запись разговора может требовать согласия его участников — это ваша ответственность, приложение не заменяет её.',
    ],
  );

  /// Старт с проверкой согласия: без него запись не начинается вовсе.
  Future<void> _startWithConsent() async {
    // Повторное нажатие, пока идёт подготовка, ничего не запускает: иначе два прохода
    // подряд поднимают две службы, и вторая честно получает «микрофон занят».
    if (_starting) return;
    setState(() => _starting = true);
    try {
      await _startWithConsentInner();
    } finally {
      // Флаг снимаем ВСЕГДА, даже когда экрана уже нет: иначе он остался бы поднятым,
      // и кнопка «Слушаю» навсегда показывала бы «Готовлю…» — приложение, которое
      // больше не может начать запись. Перерисовка — только если экран жив.
      _starting = false;
      if (mounted) setState(() {});
    }
  }

  Future<void> _startWithConsentInner() async {
    if (!consent.canRecord) {
      final accepted = await showDialog<bool>(
        context: context,
        builder: (ctx) => AlertDialog(
          title: const Text('Перед записью'),
          content: Column(
            mainAxisSize: MainAxisSize.min,
            crossAxisAlignment: CrossAxisAlignment.start,
            children: consent.terms
                .map((line) => Padding(
                      padding: const EdgeInsets.only(bottom: 8),
                      child: Text('• ' + line),
                    ))
                .toList(),
          ),
          actions: [
            TextButton(onPressed: () => Navigator.of(ctx).pop(false), child: const Text('Отмена')),
            FilledButton(onPressed: () => Navigator.of(ctx).pop(true), child: const Text('Понимаю, начать')),
          ],
        ),
      );
      if (accepted != true) return;
      if (!mounted) return;
      setState(() => consent = consent.accept());
      await consentStore.save(consent);
    }
    // Телефон может убить запись в фоне — предупреждаем ДО, а не объясняем после потери встречи.
    if (!await _warnIfBatteryRestricted()) return;
    if (!mounted) return;
    _forgetAudioStream();
    await widget.controller.start();
  }

  /// Проверка ограничений батареи перед записью.
  ///
  /// Возвращает true, если начинать можно. Запись здесь НЕ запускается: запуск — дело
  /// вызывающего кода, после закрытия диалога.
  ///
  /// Почему так: раньше «Разрешить» и «Всё равно начать» звали controller.start() прямо из
  /// onPressed, пока диалог ещё жил. Экран перестраивался под работающей нативной службой,
  /// приложение вылетало, а служба продолжала держать микрофон — следующая попытка получала
  /// «микрофон занят». Кроме того batteryRestricted() читался сразу после открытия настроек,
  /// когда человек ещё ничего не нажал, и предупреждение возвращалось бесконечно.
  Future<bool> _warnIfBatteryRestricted() async {
    final bridge = widget.controller.bridge;
    final restricted = await bridge.batteryRestricted();
    if (!restricted || !mounted) return true;
    if (_batteryAsked) return true;

    // 1. Решение принимает человек. Диалог только возвращает выбор, ничего не запуская.
    final choice = await _askBatteryChoice();
    if (!mounted) return false;
    _batteryAsked = true;

    switch (choice) {
      case _BatteryChoice.later:
        return false;
      case _BatteryChoice.startAnyway:
        return true;
      case _BatteryChoice.openSettings:
        // 2. Настройки открываем ПОСЛЕ закрытия диалога: иначе поверх экрана настроек
        //    оставался бы наш диалог, и возврат в приложение выглядел бы как «ничего не произошло».
        _waitingForBatterySettings = true;
        final opened = await bridge.openBatterySettings();
        // Прошивка не дала системный диалог — открылся общий список, где приложение нужно найти
        // руками. Без подсказки человек видит экран, которого не просил, и возвращается ни с чем.
        if (opened == 'список' && mounted) {
          _batteryListHint = true;
        }
        return false;
      case null:
        return false;
    }
  }

  /// Спрашивает, что делать с ограничением батареи. Возвращает выбор, но ничего не выполняет.
  Future<_BatteryChoice?> _askBatteryChoice() {
    return showDialog<_BatteryChoice>(
      context: context,
      builder: (ctx) => AlertDialog(
        title: const Text('Телефон может оборвать запись'),
        content: const Text(
            'Система ограничивает работу приложений в фоне. На Xiaomi, Huawei и части Samsung запись '
            'может остановиться, когда экран погаснет.'),
        actions: [
          TextButton(
            onPressed: () => Navigator.of(ctx).pop(_BatteryChoice.later),
            child: const Text('Позже'),
          ),
          TextButton(
            onPressed: () => Navigator.of(ctx).pop(_BatteryChoice.startAnyway),
            child: const Text('Всё равно начать'),
          ),
          // Главная кнопка — безопасная: ошибиться пальцем в сторону потери записи нельзя.
          FilledButton(
            onPressed: () => Navigator.of(ctx).pop(_BatteryChoice.openSettings),
            child: const Text('Разрешить'),
          ),
        ],
      ),
    );
  }

  @override
  void initState() {
    super.initState();
    widget.controller.bind();
    // Согласие поднимается из хранилища: спрашивать одно и то же каждый пуск — значит добиться,
    // чтобы его перестали читать.
    consentStore.load(consent).then((loaded) {
      if (mounted) setState(() => consent = loaded);
    });
    // Тик раз в секунду: время записи — факт, который человек проверяет глазами.
    // Пока экран горит, догон идёт по изменениям контроллера. В фоне эти изменения
    // не доставляются, и звук копился в файле: 22 минуты записи, 1:47 на сервере.
    // Поэтому на выходе из фона явно догоняем недосланное, а раз в 20 с пробуем снова.
    WidgetsBinding.instance.addObserver(this);
    // Пока экран открыт, просьбу «дослать звук» сразу передаём службе записи: она живёт
    // и в фоне, и её догон не зависит от того, доставляются ли события экрану.
    // Службе записи нужны адрес сервера и ключ: она досылает звук сама, без экрана.
    final initial = ServerScope.maybeOf(context);
    if (initial != null) widget.controller.putSyncConfig(initial.serverUrl, initial.deviceToken);
    widget.controller.syncListener = () => widget.controller.requestNativeSync();
    _catchUpTimer = Timer.periodic(const Duration(seconds: 20), (_) {
      final scope = ServerScope.maybeOf(context);
      if (scope != null) {
        _pumpRecordingAudio(scope.config.api);
        // Служба могла уже унести звук сама — тогда догон экрана ничего не отправит,
        // но обязан узнать принятый объём, иначе цифра «на сервере» стоит на месте.
        _refreshAccepted();
      }
    });
    _ticker = Timer.periodic(const Duration(seconds: 1), (_) {
      if (!mounted) return;
      setState(() => session.tick(recording: widget.controller.state == RecordingState.recording));
      // Факт с диска: сколько звука записано. Таймер для этого не годится — он идёт и на
      // паузе; файл показывает ровно то, что человек уже записал.
      _refreshLocalBytes();
    });
    widget.controller.changes.listen((_) {
      if (mounted) setState(() {});
      _pumpLiveAudio();
      // Звук едет на сервер по ходу записи. Один догон за тик: больше — значит параллельные
      // отправки одних и тех же байт и каша в порядке кусков.
      final scope = ServerScope.maybeOf(context);
      if (scope != null) _pumpRecordingAudio(scope.config.api);
    });
  }

  @override
  void didChangeDependencies() {
    super.didChangeDependencies();
    // Адрес сервера мог смениться на экране настроек, а служба досылает звук сама:
    // без свежего адреса и ключа её догон стучался бы в старый сервер.
    final scope = ServerScope.maybeOf(context);
    if (scope != null) widget.controller.putSyncConfig(scope.serverUrl, scope.deviceToken);
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    // Возврат на экран и уход в фон — оба момента хороши для догона: человек либо сейчас
    // смотрит, либо как раз оставил телефон в кармане, и звуку незачем копиться.
    if (state == AppLifecycleState.resumed || state == AppLifecycleState.paused ||
        state == AppLifecycleState.inactive) {
      final scope = ServerScope.maybeOf(context);
      if (scope != null) _pumpRecordingAudio(scope.config.api);
    }
    // Вернулись из настроек ограничений — перечитываем факт. Раньше проверка шла сразу после
    // startActivity(), человек ничего не успевал нажать, и предупреждение возвращалось бесконечно:
    // настройки открыты «уже всё разрешено», а приложение всё равно жалуется.
    if (state == AppLifecycleState.resumed && _waitingForBatterySettings) {
      _waitingForBatterySettings = false;
      if (_batteryListHint) {
        _batteryListHint = false;
        ScaffoldMessenger.maybeOf(context)?.showSnackBar(const SnackBar(
          content: Text('Системный диалог недоступен: найдите это приложение в списке и разрешите работу в фоне.'),
        ));
      }
      _checkBatteryAfterReturn();
    }
  }

  /// Человек уже ответил на вопрос об ограничении батареи в этом запуске.
  /// «Позже» — решение, а не приглашение спросить ещё раз: раньше при каждом нажатии
  /// «Слушаю» диалог возвращался, и это выглядело как «предупреждение выводится снова».
  bool _batteryAsked = false;

  /// Идёт запуск записи. Кнопка «Слушаю» остаётся нажимаемой всё время подготовки —
  /// согласие, предупреждение, системные настройки, — и каждое повторное нажатие запускало
  /// второй проход. Две службы разом: вторая получала «микрофон занят» от первой.
  bool _starting = false;

  /// Ждём возврата из системных настроек ограничений — только тогда их чтение осмысленно.
  bool _waitingForBatterySettings = false;

  /// Прошивка не показала системный диалог и открыла общий список: после возврата объясняем,
  /// что там надо найти приложение. Флаг живёт до следующей проверки.
  bool _batteryListHint = false;

  /// Человек побывал в настройках. Спрашиваем систему заново и, если разрешение выдано,
  /// начинаем запись сразу: возвращаться к кнопке ему незачем.
  Future<void> _checkBatteryAfterReturn() async {
    // Тот же флаг, что и у обычного старта: запуск после настроек — это тот же запуск,
    // а не отдельный случай, которому защита не нужна.
    if (_starting) return;
    _starting = true;
    try {
      await _checkBatteryAfterReturnInner();
    } finally {
      _starting = false;
      if (mounted) setState(() {});
    }
  }

  Future<void> _checkBatteryAfterReturnInner() async {
    final stillRestricted = await widget.controller.bridge.batteryRestricted();
    if (!mounted) return;
    if (!stillRestricted) {
      _forgetAudioStream();
      await widget.controller.start();
      return;
    }
    // Не выдал — объясняем один раз и больше не переспрашиваем при каждом нажатии.
    if (!mounted) return;
    final anyway = await showDialog<bool>(
      context: context,
      builder: (ctx) => AlertDialog(
        title: const Text('Разрешение не выдано'),
        content: const Text(
            'Запись начнётся, но система может остановить её, когда экран погаснет. '
            'Можно разрешить позже в настройках телефона.'),
        actions: [
          TextButton(onPressed: () => Navigator.of(ctx).pop(false), child: const Text('Отмена')),
          TextButton(onPressed: () => Navigator.of(ctx).pop(true), child: const Text('Начать всё равно')),
        ],
      ),
    );
    if (anyway != true || !mounted) return;
    _forgetAudioStream();
    await widget.controller.start();
  }

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    widget.controller.syncListener = null;
    _catchUpTimer?.cancel();
    _ticker?.cancel();
    widget.controller.dispose();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final scope = ServerScope.maybeOf(context)!;
    final c = widget.controller;
    final recording = c.state == RecordingState.recording;

    return Scaffold(
      backgroundColor: VVTheme.bg,
      body: SafeArea(
        child: Padding(
          padding: const EdgeInsets.all(24),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              Row(
                children: [
                  const Text('Умный диктофон', style: TextStyle(fontSize: 20, fontWeight: FontWeight.w600)),
                  const Spacer(),
                  // Индикатор записи обязателен и виден всегда (правило UI-канона).
                  RecordingDot(active: recording),
                  // Уровень сигнала считался и раньше, но никуда не выводился: человек узнавал,
                  // что его не слышно, только по пустой расшифровке.
                  if (recording) ...[
                    const SizedBox(width: 8),
                    LevelMeter(level: widget.controller.level),
                  ],
                  const SizedBox(width: 8),
                  // Записи, оставшиеся после сбоя: показать — единственный способ не потерять разговор.
                  IconButton(
                    tooltip: 'Записи на телефоне',
                    icon: const Icon(Icons.folder_open, size: 20, color: VVTheme.inkMuted),
                    onPressed: () => _openRecordings(scope.config.api),
                  ),
                  const SizedBox(width: 8),
                  IconButton(
                    tooltip: 'Подключение моделей',
                    icon: const Icon(Icons.tune, size: 20, color: VVTheme.inkMuted),
                    onPressed: () => Navigator.of(context).push(
                      MaterialPageRoute<void>(
                        builder: (_) => SettingsScreen(
                          // Отчёт о сбое живёт в нативной части: экран берёт его у контроллера.
                          recorder: widget.controller,
                          api: scope.config.api,
                          initialServerUrl: scope.serverUrl,
                          store: PrefsServerStore(),
                          // Ключ устройства уже хранился (PrefsTokenStore), но вписать его было негде:
                          // сервер с замком отвечал 401, и человек видел только «не удалось подключиться».
                          deviceKeyStore: PrefsTokenStore(),
                          initialDeviceKey: scope.config.deviceToken,
                          initialTrustSelfSigned: scope.trustSelfSigned,
                          trustStore: PrefsServerStore(key: 'server_trust_self_signed'),
                          // Без хранилища отзыв согласия жил бы до закрытия экрана — то есть не жил.
                          consentStore: consentStore,
                        ),
                      ),
                    ),
                  ),
                ],
              ),
              const SizedBox(height: 8),
              Row(
                children: [
                  Text(session.clock, style: const TextStyle(fontSize: 34, fontWeight: FontWeight.w300, fontFeatures: [FontFeature.tabularFigures()])),
                  const Spacer(),
                  if (recording || c.state == RecordingState.paused)
                    OutlinedButton.icon(
                      // Пауза останавливает и запись, и живой текст: молчащая запись с идущим
                      // таймером — худший вид обмана в диктофоне.
                      onPressed: () async {
                        if (c.state == RecordingState.paused) {
                          await c.resume();
                        } else {
                          await c.pause();
                        }
                        if (mounted) setState(() {});
                      },
                      icon: Icon(c.state == RecordingState.paused ? Icons.fiber_manual_record : Icons.pause, size: 18),
                      label: Text(c.state == RecordingState.paused ? 'Продолжить' : 'Пауза'),
                    ),
                  if (recording)
                    OutlinedButton.icon(
                      onPressed: () => setState(() => session.mark()),
                      icon: const Icon(Icons.bookmark_add_outlined, size: 18),
                      label: const Text('Метка'),
                    ),
                  if (c.state == RecordingState.paused)
                    const Padding(
                      padding: EdgeInsets.only(left: 8),
                      // Видимое подтверждение паузы: человек должен отличать «на паузе» от «идёт запись».
                      child: Text('На паузе', style: TextStyle(fontSize: 12, color: VVTheme.warn)),
                    ),
                ],
              ),
              if (session.marks.isNotEmpty)
                Padding(
                  padding: const EdgeInsets.only(top: 6),
                  child: Text(
                    'Метки: ' + session.marks.map((m) => m.clock).join(', '),
                    style: const TextStyle(color: VVTheme.inkMuted, fontSize: 12),
                  ),
                ),
              if (session.hint != null)
                Padding(
                  padding: const EdgeInsets.only(top: 6),
                  child: Text(session.hint!, style: const TextStyle(color: VVTheme.warn, fontSize: 12)),
                ),
              const SizedBox(height: 16),
              Expanded(
                child: SingleChildScrollView(
                  child: Text(
                    c.liveText.isNotEmpty
                        ? c.liveText
                        : (c.state == RecordingState.paused
                            // На паузе текст пуст не потому, что «тихо» и не потому, что не начали.
                            ? 'Запись на паузе: всё, что скажут сейчас, не попадёт ни в файл, ни в задачи.'
                            : 'Пока тихо. Нажмите «Слушаю» — я начну расшифровывать.'),
                    style: TextStyle(fontSize: 16, height: 1.5, color: c.liveText.isEmpty ? VVTheme.inkMuted : VVTheme.ink),
                  ),
                ),
              ),
              if (recording && _quietChunks >= 4)
                const Padding(
                  padding: EdgeInsets.only(top: 8),
                  child: Text(
                    'Пока слишком тихо — проверьте, что микрофон не закрыт.',
                    style: TextStyle(color: VVTheme.warn, fontSize: 12),
                  ),
                ),
              if (recording && (ServerScope.maybeOf(context)?.config.api.lastLiveProblem.isNotEmpty ?? false))
                Padding(
                  padding: const EdgeInsets.only(top: 12),
                  child: Text(
                    // Молчать нельзя: «пока тихо» и «сервер не принимает звук» — разные причины,
                    // и человек должен знать, какая из них.
                    'Живая расшифровка не идёт: ' +
                        (ServerScope.maybeOf(context)?.config.api.lastLiveProblem ?? ''),
                    style: const TextStyle(fontSize: 13, color: VVTheme.warnSoft),
                  ),
                ),
              if (c.liveWarning.isNotEmpty)
                Padding(
                  padding: const EdgeInsets.only(top: 12),
                  child: Text(c.liveWarning,
                      style: const TextStyle(fontSize: 13, color: VVTheme.warnSoft)),
                ),
              // Пока идёт запись: главная цифра — «на сервере N из M», рядом таймер записи.
              // Раньше показывалось только N, без «из M»: отставание выглядело как сбой.
              // Строка одна: новых элементов на экране не заводим, только уточняем текст.
              if (recording && c.state == RecordingState.recording)
                Padding(
                  padding: const EdgeInsets.only(top: 8),
                  child: Text(
                    _statusLine(c),
                    style: TextStyle(
                      fontSize: 13,
                      // Разрыв больше минуты — подпись заметная, но без красного крика:
                      // запись при этом пишется, звук никуда не делся.
                      color: _serverProgress(c).bigLag ? VVTheme.warnSoft : VVTheme.inkMuted,
                    ),
                  ),
                ),
              // Место на телефоне: предупреждаем заранее, за час до конца, а не за минуту.
              if (c.storageHint().isNotEmpty)
                Padding(
                  padding: const EdgeInsets.only(top: 8),
                  child: Text(c.storageHint(),
                      style: const TextStyle(fontSize: 13, color: VVTheme.warnSoft)),
                ),
              if (scope.storageProblem != null)
                Padding(
                  padding: const EdgeInsets.only(bottom: 12),
                  child: Text(
                    'Настройки не прочитались, приложение работает на умолчаниях. '
                    'Откройте настройки и укажите адрес сервера заново. Причина: ' + scope.storageProblem!,
                    style: const TextStyle(color: VVTheme.warn, fontSize: 13),
                  ),
                ),
              if (c.lastError.isNotEmpty)
                Padding(
                  padding: const EdgeInsets.only(bottom: 16),
                  child: Text(c.lastError, style: const TextStyle(color: VVTheme.warn, fontSize: 14)),
                ),
              // Разбор становится доступен после первой записи: до этого разбирать нечего.
              if (session.seconds > 0 && !recording)
                Padding(
                  padding: const EdgeInsets.only(bottom: 12),
                  child: OutlinedButton(
                    onPressed: () => _openDigest(scope.config.api),
                    child: Text(_uploading ? 'Отправляю запись…' : 'Открыть разбор'),
                  ),
                ),
                            // Одна главная кнопка: действие зависит от состояния, без второй «кнопки отмены».
              SizedBox(
                height: 64,
                child: FilledButton(
                  style: FilledButton.styleFrom(backgroundColor: recording ? VVTheme.live : VVTheme.accent),
                  // Пока идёт подготовка (согласие, предупреждение, настройки), кнопка молчит
                  // и выглядит занятой: иначе человек жмёт повторно от растерянности,
                  // и второй проход спорит с первым за микрофон.
                  onPressed: _starting
                      ? null
                      : recording
                      ? () async {
                          await c.stop();
                          if (mounted) setState(() {});
                          // Последний догон сразу после «Стоп»: иначе хвост разговора доедет
                          // только когда человек откроет разбор, а телефон к тому времени
                          // может уйти в сон и оборвать сеть.
                          if (!context.mounted) return;
                          final scope2 = ServerScope.maybeOf(context);
                          if (scope2 != null) await _pumpRecordingAudio(scope2.config.api);
                        }
                      : _startWithConsent,
                  child: Text(_starting ? 'Готовлю…' : (recording ? 'Стоп' : 'Слушаю'), style: const TextStyle(fontSize: 18, fontWeight: FontWeight.w600)),
                ),
              ),
            ],
          ),
        ),
      ),
    );
  }
}

/// Точка-индикатор уровня (пульсация уровня сигнала в концепции «Signal»).
class RecordingDot extends StatelessWidget {
  const RecordingDot({super.key, required this.active});

  final bool active;

  @override
  Widget build(BuildContext context) {
    return Row(
      mainAxisSize: MainAxisSize.min,
      children: [
        Container(
          width: 10,
          height: 10,
          decoration: BoxDecoration(color: active ? VVTheme.live : VVTheme.inkMuted, shape: BoxShape.circle),
        ),
        const SizedBox(width: 8),
        Text(active ? 'Идёт запись' : 'Не записываю', style: const TextStyle(fontSize: 13, color: VVTheme.inkMuted)),
      ],
    );
  }
}
