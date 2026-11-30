import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:v_voice/src/api_client.dart';

/// Транспорт, который изображает закрытую сессию: приём уже не открыть и кусок не дослать.
class _Closed implements HttpTransport {
  @override
  Future<(int, String)> get(String path, {Map<String, String>? headers}) async => (200, '{}');

  @override
  Future<(int, String)> post(String path, Map<String, dynamic> body, {Map<String, String>? headers}) async {
    if (path.endsWith('/audio/finish')) return (200, '{}');
    return (409, '{"error":"already_finished"}');
  }
}

/// Транспорт, который принимает куски и честно считает, сколько принял.
class _Open implements HttpTransport {
  int accepted = 0;

  @override
  Future<(int, String)> get(String path, {Map<String, String>? headers}) async => (200, '{}');

  @override
  Future<(int, String)> post(String path, Map<String, dynamic> body, {Map<String, String>? headers}) async {
    if (path.endsWith('/audio/start')) return (200, '{"offset":0}');
    if (path.endsWith('/audio/finish')) return (200, '{}');
    accepted += 64 * 1024;
    return (200, '{"received":' + accepted.toString() + '}');
  }
}

void main() {
  group('догон звука на сервер', () {
    test('кусок, пришедший после закрытия сессии, не возится вечно', () async {
      final server = _Closed();
      final api = ApiClient(transport: server, baseUrl: '');
      // Сервер уже закрыл приём (разбор запущен). Догон не должен считать это ошибкой
      // и повторять те же байты: иначе телефон будет возить файл без конца.
      final received = await api.appendRecordingAudio('aaaaaaaaaaaaaaaa', <int>[1, 2, 3], 0);
      expect(received, isNotNull);
      expect(received! > 1 << 30, isTrue);
      expect(api.lastAudioProblem, isEmpty);
    });

    test('открытие приёма после закрытия — тоже "всё принято"', () async {
      final server = _Closed();
      final api = ApiClient(transport: server, baseUrl: '');
      final offset = await api.startRecordingAudio('aaaaaaaaaaaaaaaa');
      expect(offset, isNotNull);
      expect(offset! > 1 << 30, isTrue);
    });

    test('обычный кусок отдаёт, сколько сервер принял', () async {
      final server = _Open();
      final api = ApiClient(transport: server, baseUrl: '');
      final offset = await api.startRecordingAudio('s');
      expect(offset, 0);
      final received = await api.appendRecordingAudio('s', List<int>.filled(128 * 1024, 0), 0);
      expect(received, isNotNull);
      expect(received! > 0, isTrue);
    });

    test('сеть пропала — догон получает null и повторит позже', () async {
      final api = ApiClient(transport: _BrokenServer(), baseUrl: '');
      expect(await api.appendRecordingAudio('s', <int>[1, 2, 3], 0), isNull);
    });
  });
}

class _BrokenServer implements HttpTransport {
  @override
  Future<(int, String)> get(String path, {Map<String, String>? headers}) async => (0, '');

  @override
  Future<(int, String)> post(String path, Map<String, dynamic> body, {Map<String, String>? headers}) async {
    throw const SocketException('нет связи');
  }
}
