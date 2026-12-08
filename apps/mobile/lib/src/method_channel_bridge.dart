import 'dart:async';

import 'package:flutter/services.dart';

import 'recording_controller.dart';

/// Реальный мост к нативной записи. Контракт тот же, что в Android и iOS:
/// канал `vvoice/recording` (start/stop/state) и `vvoice/recording/events` (поток событий).
class MethodChannelBridge implements RecordingBridge {
  MethodChannelBridge() {
    _events = _channel.receiveBroadcastStream().map((dynamic event) => Map<String, dynamic>.from(event as Map));
  }

  static const _channel = EventChannel('vvoice/recording/events');
  static const _method = MethodChannel('vvoice/recording');
  late final Stream<Map<String, dynamic>> _events;

  @override
  Stream<Map<String, dynamic>> get events => _events;

  @override
  Future<String> start() async {
    final result = await _method.invokeMethod<String>('start');
    return result ?? 'engine_failed';
  }

  /// Пауза. Ошибку натива не глотаем молча: без неё экран показал бы «на паузе», а запись шла бы.
  @override
  Future<void> pause() async {
    await _method.invokeMethod<String>('pause');
  }

  /// Продолжение после паузы.
  @override
  Future<void> resume() async {
    await _method.invokeMethod<String>('resume');
  }

  /// «Стоп» в службу записи: она сохраняет запись, досылает остаток и гасит себя.
  ///
  /// Путь к сохранённому файлу приходит не возвратом, а событием "saved" — так же, как и
  /// при «Стоп» из шторки. Натив отвечает "ok" и тогда, когда службы уже нет: это норма,
  /// а не молчание (см. RecordingChannel, метод "stop").
  @override
  Future<String> stop() async {
    final result = await _method.invokeMethod<String>('stop');
    return result ?? 'engine_failed';
  }

  /// Спрашиваем систему. Ошибку не выдаём за «всё хорошо»: неизвестность — это false,
  /// но решение принимает экран, а не этот метод.
  /// Записи, лежащие на телефоне. Пустой список при любой ошибке: показать «ничего нет»
  /// безопаснее, чем уронить главный экран из-за отсутствия метода на старой версии натива.
  @override
  Future<List<Map<String, Object>>> listRecordings() async {
    try {
      final result = await _method.invokeListMethod<Map<Object?, Object?>>('listRecordings');
      return (result ?? const [])
          .map((m) => m.map((k, v) => MapEntry(k.toString(), v ?? '')))
          .toList();
    } catch (_) {
      return const [];
    }
  }

  @override
  /// Сохраняет отчёт о сбое в файл и возвращает путь (null — не вышло).
  /// Версия приложения из манифеста: человек должен видеть, что стоит новая сборка.
  Future<String?> appVersion() async {
    return _method.invokeMethod<String>('appVersion');
  }

  /// Журнал шагов записи текстом: его показывает экран, чтобы человек прислал его.
  Future<String?> readSteps() async {
    return _method.invokeMethod<String>('readSteps');
  }

  /// Дописать строку в журнал шагов: экран отмечает то, что видит сам, а не натив.
  @override
  Future<void> noteStep(String text) async {
    await _method.invokeMethod<void>('noteStep', {'text': text});
  }

  Future<String?> saveReport() async {
    return _method.invokeMethod<String>('saveReport');
  }

  Future<void> putSyncConfig(String baseUrl, String deviceToken) async {
    try {
      await _method.invokeMethod<String>('putSyncConfig', <String, String>{
        'base_url': baseUrl,
        'token': deviceToken,
      });
    } catch (_) {
      // Старая сборка натива настройку не знает: догон пойдёт из приложения, а не из службы.
    }
  }

  @override
  Future<void> requestSync() async {
    try {
      await _method.invokeMethod<String>('requestSync');
    } catch (_) {
      // Старая сборка натива метода не знает — догон всё равно идёт при возврате в приложение.
    }
  }

  /// Сессия, куда служба записи уже дослала звук целиком. Пусто — такой ещё нет.
  @override
  Future<String> acceptedSession() async {
    try {
      return (await _method.invokeMethod<String>('acceptedSession')) ?? '';
    } catch (_) {
      return '';
    }
  }

  /// Когда служба последний раз отчиталась об ошибке (мс с загрузки устройства), 0 — не было.
  /// Экран сравнивает с тем, что он уже показал: событие в момент старта он мог пропустить.
  @override
  Future<int> lastErrorAt() async {
    try {
      return (await _method.invokeMethod<int>('lastErrorAt')) ?? 0;
    } catch (_) {
      return 0;
    }
  }

  /// Живое состояние службы: прямой вопрос вместо ожидания события.
  @override
  Future<String> currentState() async {
    try {
      return (await _method.invokeMethod<String>('currentState')) ?? '';
    } catch (_) {
      return '';
    }
  }

  @override
  Future<bool> batteryRestricted() async {
    try {
      final result = await _method.invokeMethod<bool>('batteryRestricted');
      return result ?? false;
    } catch (_) {
      return false;
    }
  }

  @override
  /// Возвращает, что именно открылось: "диалог", "список", "недоступно" или "не_требуется".
  /// Override обязателен: интерфейс объявляет метод абстрактным с тем же именем.
  @override
  Future<String> openBatterySettings() async {
    try {
      return await _method.invokeMethod<String>('openBatterySettings') ?? 'неизвестно';
    } catch (_) {
      // Экрана может не быть на прошивке; молчать здесь честнее, чем падать.
      return 'недоступно';
    }
  }
}
