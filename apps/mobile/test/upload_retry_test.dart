import 'dart:convert';

import 'package:flutter_test/flutter_test.dart';

import 'package:v_voice/src/api_client.dart';

/// Проверки правила «звук записи не теряется при мигающей сети».
///
/// История дефекта: экран отправлял кусок один раз. Если ответа не было (обрыв) или сервер
/// отвечал сбоем, кусок тихо пропускался — указатель уходил за него. На сервере образовывалась
/// дыра, но запись с телефона всё равно считалась «всё доехало» и стиралась. При часе разговора
/// в итоге на сервере оказывалось полторы минуты.
void main() {
  group('кусок записи повторяется, когда ответа нет', () {
    test('обрыв сначала: повтор того же куска доходит', () async {
      final transport = _Flaky(failures: 1);
      final api = ApiClient(transport: transport, baseUrl: 'http://test');
      // Первый вызов — обрыв: причина названа словами, а не пустой строкой.
      expect(await api.appendRecordingAudio('s1', [1, 2, 3, 4], 0), isNull);
      expect(api.lastAudioProblem.isNotEmpty, isTrue);
      // Повтор того же куска с тем же смещением: сервер увидит повтор, а не дыру.
      expect(await api.appendRecordingAudio('s1', [1, 2, 3, 4], 0), 4);
      expect(api.lastAudioProblem, isEmpty);
      expect(transport.appendOffsets, <int>[0, 0]);
    });

    test('сбой сервера назван причиной, а не пустотой', () async {
      final transport = _Flaky(failures: 0, serverError: true);
      final api = ApiClient(transport: transport, baseUrl: 'http://test');
      expect(await api.appendRecordingAudio('s1', [1, 2, 3, 4], 128), isNull);
      expect(api.lastAudioProblem.contains('502'), isTrue);
      expect(transport.appendOffsets.single, 128);
    });

    test('закрытый приём не выдаёт себя за сетевую ошибку', () async {
      final transport = _Closed();
      final api = ApiClient(transport: transport, baseUrl: 'http://test');
      expect(await api.appendRecordingAudio('s1', [1, 2, 3, 4], 0), isNull);
      expect(api.alreadyFinished, isTrue);
    });
  });
}

/// Транспорт с первыми [failures] обрывами: дальше отвечает как настоящий сервер.
///
/// Счёт ведётся здесь, в обработчике: состояние «сколько раз уже вызвали» не зависит от
/// того, когда его прочтёт тест, и ожидания не разъезжаются с порядком вызовов.
class _Flaky implements HttpTransport {
  _Flaky({required this.failures, this.serverError = false});

  final int failures;
  final bool serverError;
  final List<int> appendOffsets = <int>[];
  int calls = 0;

  @override
  Future<(int, String)> get(String path, {Map<String, String>? headers}) async => (200, '{}');

  @override
  Future<(int, String)> post(String path, Map<String, dynamic> body, {Map<String, String>? headers}) async {
    if (!path.endsWith('/audio/append')) return (200, '{}');
    final offset = body['offset'] as int;
    appendOffsets.add(offset);
    if (serverError) return (502, jsonEncode(<String, String>{'error': 'stream_failed'}));
    calls += 1;
    if (calls <= failures) throw Exception('нет сети');
    final pcm = base64Decode(body['pcm_base64'] as String);
    return (200, jsonEncode(<String, int>{'received': offset + pcm.length}));
  }
}

/// Сервер, который закрыл приём: дописывать в запись больше нельзя.
class _Closed implements HttpTransport {
  @override
  Future<(int, String)> get(String path, {Map<String, String>? headers}) async => (200, '{}');

  @override
  Future<(int, String)> post(String path, Map<String, dynamic> body, {Map<String, String>? headers}) async =>
      (409, jsonEncode(<String, Object>{'error': 'already_finished', 'offset': 0}));
}
