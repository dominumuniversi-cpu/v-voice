import 'dart:io';
import 'dart:typed_data';

/// Читает запись с диска.
///
/// Отдельная функция: экран не знает про файловую систему, а тесты подменяют чтение
/// без настоящего диска. Пустой файл — это ошибка, а не «отправлено успешно».
Future<Uint8List> readFileBytes(String path) async {
  if (path.trim().isEmpty) {
    throw const FormatException('Путь к записи пуст.');
  }
  final file = File(path);
  if (!await file.exists()) {
    throw FileSystemException('Запись не найдена', path);
  }
  final bytes = await file.readAsBytes();
  if (bytes.isEmpty) {
    throw const FormatException('Файл записи пуст.');
  }
  return bytes;
}

/// Читает кусок записи начиная с байта from. Возвращает прочитанное и новый указатель.
///
/// Почему не `readFileBytes`: час разговора — это сотни мегабайт. Загрузить их целиком в память
/// телефона нельзя, а держать в памяти всю запись ради отправки — верный способ уронить приложение
/// на длинной встрече. Здесь читается ровно один кусок.
Future<(Uint8List, int)> readChunkFrom(String path, int from, int size) async {
  final file = File(path);
  if (!await file.exists()) {
    throw FileSystemException('Запись не найдена', path);
  }
  final handle = await file.open();
  try {
    await handle.setPosition(from);
    final chunk = await handle.read(size);
    return (chunk, from + chunk.length);
  } finally {
    await handle.close();
  }
}

/// Сколько байт в записи: по нему видно, всё ли отправлено.
Future<int> fileSizeOf(String path) async {
  final file = File(path);
  if (!await file.exists()) return 0;
  return file.length();
}

/// Удаляет запись с телефона после того, как она стала не нужна.
///
/// Вызывать ТОЛЬКО когда запись уже разобрана и сервер её сохранил: иначе человек,
/// у которого закончилось место, потеряет разговор ради двух мегабайт.
/// Возвращает false, если удалить не удалось — это не ошибка, просто придётся повторить позже.
Future<bool> deleteRecording(String path) async {
  if (path.trim().isEmpty) return false;
  try {
    final file = File(path);
    if (!await file.exists()) return true;
    await file.delete();
    return true;
  } on FileSystemException {
    return false;
  }
}
