/// Цифры приёма звука сервером: одна правда для экрана, уведомления и тестов.
///
/// Зачем отдельный класс: экран раньше собирал их из трёх разных полей и врал при
/// расхождении — например, показывал «записано 22:00 · на сервере 1:47» без слова
/// «отставание». Здесь считаются все три цифры одинаково.
class ServerProgress {
  /// Сколько звука сервер принял (в байтах звука, без WAV-заголовка).
  final int receivedBytes;

  /// Сколько звука телефон уже записал на диск (тоже без заголовка).
  final int totalBytes;

  /// Принятое не может превышать записанное: сервер не примет больше, чем ему дали.
  ///
  /// Зажим живёт здесь, а не на экране: экран один, а считать по этим цифрам могут
  /// и уведомление, и журнал. Заодно его видит тест — на глаз такое не проверишь.
  const ServerProgress({required int receivedBytes, required this.totalBytes})
      : receivedBytes = receivedBytes < 0
            ? -1
            : (receivedBytes > totalBytes ? totalBytes : receivedBytes);

  /// Сервер пока не начинал принимать: строке «на сервере» ещё нечего показывать.
  bool get notStarted => receivedBytes < 0;

  /// Насколько сервер отстаёт от файла. Ноль, если догнал или ещё не начал.
  Duration get lag {
    if (bytesLag <= 0) return Duration.zero;
    return Duration(seconds: bytesLag ~/ 32000);
  }

  /// Разрыв больше минуты: звук копится на телефоне, а не теряется.
  bool get bigLag => lag > const Duration(minutes: 1);

  /// Байты на телефоне, которых на сервере ещё нет. Отрицательное — нет данных.
  int get bytesLag {
    if (notStarted) return -1;
    final left = totalBytes - receivedBytes;
    return left < 0 ? 0 : left;
  }

  /// «на сервере 1:47 из 22:00» — главная цифра экрана.
  String mainText() {
    if (notStarted) return 'сервер ещё не начал принимать';
    return 'на сервере ' + mmss(receivedBytes) + ' из ' + mmss(totalBytes);
  }

  /// «звук ещё на телефоне 20:13» — честная подпись под главной цифрой.
  ///
  /// Без неё отставание выглядело как сбой, а не как очередь на отправку.
  String? phoneText() {
    if (notStarted || bytesLag <= 0) return null;
    return 'звук ещё на телефоне ' + mmss(bytesLag);
  }

  /// «отставание 20:13» — для уведомления и журнала, где места мало.
  String? lagText() {
    if (notStarted || bytesLag <= 0) return null;
    return 'отставание ' + mmss(bytesLag);
  }
}

/// Байты звука 16 кГц моно PCM16 → «мин:сек».
String mmss(int bytes) {
  final seconds = bytes ~/ 32000;
  final m = seconds ~/ 60;
  final s = seconds % 60;
  return m.toString() + ':' + (s < 10 ? '0' : '') + s.toString();
}
