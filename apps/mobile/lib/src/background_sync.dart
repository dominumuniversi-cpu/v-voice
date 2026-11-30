import 'dart:convert';
import 'dart:io';

import 'api_client.dart';

/// Догон звука на сервер, который работает без экрана.
///
/// Зачем отдельно от экрана: 30.11.2026 человек записал 22 минуты, а на сервере оказалось
/// 1:47. Пока телефон в кармане и экран погашен, события экрану не приходят, и звук копился
/// в файле. Служба записи спрашивает этот догон раз в 20 секунд — ей всё равно, горит экран
/// или нет, и запись идёт дальше, пока куски уходят.
class BackgroundSync {
  BackgroundSync({required this.client, required this.syncRoot});

  /// Сервер. Тот же адрес и тот же ключ, что у экрана: второй клиент читал бы другие настройки.
  final ApiClient client;

  /// Каталог с журналами незакрытых приёмов. Служба записи кладёт туда `<id>.json`
  /// с путём к файлу звука; экран этот каталог не показывает — путь живёт внутри приложения.
  final String syncRoot;

  /// Записи, чей звук уже целиком на сервере. Иначе после закрытия сессии (< 13 символов id)
  /// телефон снова и снова открывал бы новую сессию и возил тот же файл.
  final Set<String> _closed = <String>{};

  /// Пробегает по незакрытым приёмам и досылает всё, чего на сервере ещё нет.
  ///
  /// Возвращает, сколько байт дослано за этот проход — по этому числу тест и человек
  /// видят, что работа идёт, а не «догон запускался».
  Future<int> run() async {
    int sent = 0;
    final journal = await _journal();
    for (final entry in journal.entries) {
      try {
        sent += await _flush(entry.key, entry.value);
      } catch (_) {
        // Сеть пропала — оставляем как есть: следующий проход продолжит с того же места.
      }
    }
    return sent;
  }

  /// Что лежит в журнале: id сессии -> путь к файлу записи.
  Future<Map<String, String>> _journal() async {
    final dir = Directory(syncRoot);
    if (!await dir.exists()) return <String, String>{};
    final result = <String, String>{};
    await for (final item in dir.list()) {
      final name = item.path.split(Platform.pathSeparator).last;
      if (!name.endsWith('.json')) continue;
      final id = name.substring(0, name.length - 5);
      if (_closed.contains(id)) continue;
      try {
        final data = jsonDecode(await File(item.path).readAsString());
        final path = (data is Map ? data['path'] : null)?.toString() ?? '';
        if (path.isNotEmpty) result[id] = path;
      } catch (_) {
        // Битый файл журнала — пропускаем: один испорченный не должен держать остальные.
      }
    }
    return result;
  }

  /// Досылает один файл. Возвращает принятый объём этого прохода.
  Future<int> _flush(String sessionId, String path) async {
    final file = File(path);
    if (!await file.exists()) return 0;
    var offset = await client.startRecordingAudio(sessionId);
    if (offset == null) return 0;
    var size = await file.length();
    var sent = 0;
    while (offset < size) {
      final start = offset;
      final handle = await file.open();
      try {
        await handle.setPosition(start);
        final chunk = await handle.read(128 * 1024);
        if (chunk.isEmpty) break;
        final received = await client.appendRecordingAudio(sessionId, chunk, start);
        if (received == null) return sent;
        sent += chunk.length;
        offset = received > size ? size : received;
      } finally {
        await handle.close();
      }
      size = await file.length();
    }
    await client.finishRecordingAudio(sessionId);
    _closed.add(sessionId);
    return sent;
  }
}
