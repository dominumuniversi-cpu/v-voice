import 'dart:async';

import 'package:flutter_test/flutter_test.dart';

import 'package:v_voice/src/recording_controller.dart';

/// Фейковый мост: повторяет контракт нативных реализаций, но без телефона.
class FakeBridge implements RecordingBridge {
  FakeBridge({this.startResult = 'ok'});

  final String startResult;

  /// Ограничивает ли телефон фон. По умолчанию нет: большинство тестов не про батарею.
  bool batteryLimited = false;
  int batteryAsked = 0;

  @override
  Future<bool> batteryRestricted() async {
    batteryAsked++;
    return batteryLimited;
  }

  @override
  Future<String> openBatterySettings() async => 'диалог';

  @override
  Future<void> noteStep(String text) async {}

  /// Версия приложения: в тестах без телефона.
  @override
  Future<String?> appVersion() async => '0.2.0 (2)';

  /// Журнал шагов: в тестах пусто, но контракт соблюдён.
  @override
  Future<String?> readSteps() async => '';

  /// Отчёт о сбое: в тестах ничего не сохраняем, но контракт соблюдаем.
  @override
  Future<String?> saveReport() async => '/tmp/report.txt';

  /// Записи на телефоне. Пусто: тесты про запись и состояние, не про файлы.
  @override
  Future<List<Map<String, Object>>> listRecordings() async => recovered;

  // Записи, которые будто лежат на телефоне — для теста восстановления после сбоя.
  final List<Map<String, Object>> recovered = [];
  final _events = StreamController<Map<String, dynamic>>.broadcast();
  int startCalls = 0;
  int stopCalls = 0;
  int pauseCalls = 0;
  int resumeCalls = 0;

  @override
  Future<void> pause() async {
    pauseCalls++;
  }

  @override
  Future<void> resume() async {
    resumeCalls++;
  }

  @override
  Stream<Map<String, dynamic>> get events => _events.stream;

  /// Что служба пришлёт после старта: по умолчанию подтверждение записи.
  /// Пустая строка — «служба промолчала», для проверки таймаута и отказа.
  String confirmState = 'recording';

  @override
  Future<String> start() async {
    startCalls++;
    if (startResult == 'ok' && confirmState.isNotEmpty) {
      // Служба отвечает событием, а не ответом метода: "ok" значит лишь «запущена».
      scheduleMicrotask(() => _events.add({'type': 'state', 'value': confirmState}));
    }
    return startResult;
  }

  @override
  Future<String> stop() async {
    stopCalls++;
    return 'ok';
  }

  int syncRequests = 0;
  String syncBase = '';
  String syncToken = '';
  /// Какой разговор служба записи уже довезла целиком. Пусто — ничего не довезла.
  String accepted = '';

  @override
  Future<void> requestSync() async {
    syncRequests++;
  }

  @override
  /// Какое состояние «служба» отдаёт на прямой вопрос. Тест может его подменить.
  String liveState = 'recording';

  @override
  Future<String> currentState() async => liveState;

  @override
  Future<void> putSyncConfig(String baseUrl, String deviceToken) async {
    syncBase = baseUrl;
    syncToken = deviceToken;
  }

  @override
  Future<String> acceptedSession() async => accepted;

  void push(Map<String, dynamic> event) => _events.add(event);
  Future<void> close() => _events.close();
}

void main() {
  group('RecordingController', () {
    late FakeBridge bridge;
    late RecordingController controller;

    setUp(() {
      bridge = FakeBridge();
      controller = RecordingController(bridge)..bind();
    });

    tearDown(() async {
      await controller.dispose();
      await bridge.close();
    });

    test('старт переводит экран в состояние записи', () async {
      await controller.start();
      await pumpEventQueue(); // служба подтверждает старт событием
      expect(controller.state, RecordingState.recording);
      expect(bridge.startCalls, 1);
    });

    test('служба довезла разговор — экран это видит', () async {
      bridge.accepted = 'abc123';
      final session = await controller.refreshAccepted();
      expect(session, 'abc123');
      expect(controller.acceptedByServer, 'abc123');
    });

    test('новая запись забывает прошлое «всё на сервере»', () async {
      bridge.accepted = 'abc123';
      await controller.refreshAccepted();
      controller.forgetAccepted();
      expect(controller.acceptedByServer, isEmpty);
    });

    test('уровень микрофона доходит до экрана', () async {
      await controller.start();
      await pumpEventQueue(); // служба подтверждает старт событием
      bridge.push({'type': 'level', 'value': 0.42});
      await Future<void>.delayed(Duration.zero);
      expect(controller.level, closeTo(0.42, 0.001));
    });

    test('уровень обрезается в границах 0..1', () async {
      await controller.start();
      await pumpEventQueue(); // служба подтверждает старт событием
      bridge.push({'type': 'level', 'value': 2.5});
      await Future<void>.delayed(Duration.zero);
      expect(controller.level, 1.0);
      bridge.push({'type': 'level', 'value': -0.3});
      await Future<void>.delayed(Duration.zero);
      expect(controller.level, 0.0);
    });

    test('мусор вместо уровня не роняет поток событий', () async {
      await controller.start();
      await pumpEventQueue(); // служба подтверждает старт событием
      bridge.push({'type': 'level', 'value': 'громко'});
      await Future<void>.delayed(Duration.zero);
      expect(controller.level, 0.0);
      expect(controller.state, RecordingState.recording);
    });

    test('кусок звука доходит и не копится', () async {
      await controller.start();
      await pumpEventQueue(); // служба подтверждает старт событием
      bridge.push({'type': 'audio', 'pcm': [1, 2, 3, 4]});
      bridge.push({'type': 'audio', 'pcm': [5, 6]});
      await Future<void>.delayed(Duration.zero);
      expect(controller.audioChunksReceived, 2);
      // Хранится только последний кусок: память не растёт с длиной разговора.
      expect(controller.lastAudioChunk, [5, 6]);
    });

    test('пустой кусок звука не считается', () async {
      await controller.start();
      await pumpEventQueue(); // служба подтверждает старт событием
      bridge.push({'type': 'audio', 'pcm': <int>[]});
      await Future<void>.delayed(Duration.zero);
      expect(controller.audioChunksReceived, 0);
    });

    test('путь к записи доходит до экрана', () async {
      await controller.start();
      await pumpEventQueue(); // служба подтверждает старт событием
      bridge.push({'type': 'saved', 'path': '/data/seg/segment.wav', 'duration_ms': 12000});
      await Future<void>.delayed(Duration.zero);
      expect(controller.lastSavedPath, '/data/seg/segment.wav');
      expect(controller.lastDurationMs, 12000);
    });

    test('пустое событие не затирает сохранённый путь', () async {
      await controller.start();
      await pumpEventQueue(); // служба подтверждает старт событием
      bridge.push({'type': 'saved', 'path': '/data/a.wav', 'duration_ms': 1000});
      await Future<void>.delayed(Duration.zero);
      bridge.push({'type': 'saved', 'path': ''});
      await Future<void>.delayed(Duration.zero);
      expect(controller.lastSavedPath, '/data/a.wav');
    });

    test('двойное нажатие не создаёт вторую сессию', () async {
      await controller.start();
      await pumpEventQueue(); // служба подтверждает старт событием
      await controller.start();
      await pumpEventQueue(); // служба подтверждает старт событием
      expect(bridge.startCalls, 1);
    });

    test('отказ системы объясняется человеку и не оставляет «запись идёт»', () async {
      bridge = FakeBridge(startResult: 'not_allowed_in_background');
      controller = RecordingController(bridge)..bind();
      await controller.start();
      await pumpEventQueue(); // служба подтверждает старт событием
      expect(controller.state, RecordingState.idle);
      expect(controller.lastError, contains('только с открытого экрана'));
    });

    test('стоп срабатывает сразу и без подтверждения', () async {
      await controller.start();
      await pumpEventQueue(); // служба подтверждает старт событием
      await controller.stop();
      expect(controller.state, RecordingState.stopped);
      expect(bridge.stopCalls, 1);
    });

    test('живой текст приходит событиями моста, без опроса', () async {
      bridge.push({'type': 'live', 'value': 'Я отправлю смету'});
      await Future<void>.delayed(Duration.zero);
      expect(controller.liveText, 'Я отправлю смету');
    });

    test('обрыв связи с нативной частью виден на экране, а не проглатывается', () async {
      await controller.start();
      await pumpEventQueue(); // служба подтверждает старт событием
      await bridge.close();
      await Future<void>.delayed(const Duration(milliseconds: 50));
      expect(controller.state, RecordingState.unavailable);
      expect(controller.lastError, isNotEmpty);
    });
  });

  test('RecordingController кончившееся место объясняется человеку', () {
    // Проверка на смысл: при переполнении диска человек должен понять, что запись остановлена
    // и что уже записанное сохранено — иначе он будет ждать несуществующий файл.
    final text = RecordingError.explain('disk_full');
    expect(text.contains('место'), isTrue, reason: text);
    expect(text.contains('остановлена'), isTrue, reason: text);
  });

  test('RecordingController прерывание звонком объясняется человеку', () {
    final text = RecordingError.explain('recording_interrupted');
    expect(text.contains('прервана'), isTrue, reason: text);
  });

  test('мост сообщает об ограничении фона', () async {
    final bridge = FakeBridge()..batteryLimited = true;
    expect(await bridge.batteryRestricted(), isTrue);
    expect(bridge.batteryAsked, 1);
  });

  test('занятый микрофон объясняется словами', () {
    // Звонок забирает микрофон, запись превращается в тишину — об этом надо сказать сразу.
    final text = RecordingError.explain('audio_focus_lost');
    expect(text.contains('audio_focus_lost'), isFalse);
    expect(text, contains('Микрофон занят'));
  });

  test('отказ телефона объясняется человеку, а не сырым кодом', () {
    final text = RecordingError.explain('start_failed');
    expect(text.contains('start_failed'), isFalse);
    expect(text, contains('Телефон не дал включить запись'));
  });

  test('записи на телефоне видит контроллер', () async {
    final bridge = FakeBridge();
    bridge.recovered.add({'path': '/tmp/a.wav', 'name': 'a.wav', 'bytes': 48000, 'modified_ms': 0});
    final controller = RecordingController(bridge);
    final list = await controller.listRecordings();
    expect(list.length, 1);
    expect(list.first['name'], 'a.wav');
  });

  test('пауза переводит запись в paused и зовёт мост', () async {
    final bridge = FakeBridge();
    final controller = RecordingController(bridge)..bind();
    await controller.start();
    await pumpEventQueue(); // служба подтверждает старт событием
    await controller.pause();
    expect(controller.state, RecordingState.paused);
    expect(bridge.pauseCalls, 1);
  });

  test('продолжение возвращает запись', () async {
    final bridge = FakeBridge();
    final controller = RecordingController(bridge)..bind();
    await controller.start();
    await pumpEventQueue(); // служба подтверждает старт событием
    await controller.pause();
    await controller.resume();
    expect(controller.state, RecordingState.recording);
    expect(bridge.resumeCalls, 1);
  });

  test('пауза в покое ничего не делает', () async {
    final bridge = FakeBridge();
    final controller = RecordingController(bridge);
    await controller.pause();
    expect(controller.state, RecordingState.idle);
    expect(bridge.pauseCalls, 0);
  });
}
