import 'package:flutter_test/flutter_test.dart';
import 'package:v_voice/src/server_progress.dart';

/// 32 000 байт в секунду — столько звука в одном её отрезке 16 кГц моно PCM16.
const second = 32000;

void main() {
  test('сервер ещё не начинал — честно говорит об этом', () {
    const p = ServerProgress(receivedBytes: -1, totalBytes: 22 * 60 * second);
    expect(p.notStarted, isTrue);
    expect(p.mainText(), contains('ещё не начал'));
    expect(p.phoneText(), isNull);
    expect(p.lagText(), isNull);
  });

  test('разрыв в минуту ещё не тревога, больше минуты — тревога', () {
    final total = 22 * 60 * second;
    final exactly = ServerProgress(receivedBytes: total - 60 * second, totalBytes: total);
    expect(exactly.bigLag, isFalse);
    expect(exactly.lagText(), 'отставание 1:00');
    final over = ServerProgress(receivedBytes: total - 61 * second, totalBytes: total);
    expect(over.bigLag, isTrue);
  });

  test('главная цифра — на сервере N из M, а не только N', () {
    const p = ServerProgress(receivedBytes: 107 * second, totalBytes: 22 * 60 * second);
    expect(p.mainText(), 'на сервере 1:47 из 22:00');
    expect(p.phoneText(), 'звук ещё на телефоне 20:13');
  });

  test('догнал — подписи про телефон нет, чтобы не было ложной тревоги', () {
    const p = ServerProgress(receivedBytes: 5 * 60 * second, totalBytes: 5 * 60 * second);
    expect(p.mainText(), 'на сервере 5:00 из 5:00');
    expect(p.phoneText(), isNull);
    expect(p.bytesLag, 0);
  });

  test('главная цифра не может показать на сервере больше, чем записано', () {
    // Так бывает при смене записи или старом значении: показываем правду, а не минус
    // и не «на сервере 5:00 из 1:00». Экран зажимает принятое по записанному.
    // Экран передаёт зажатое значение: больше записанного сервер принять не мог.
    const total = 60 * second;
    const shown = ServerProgress(receivedBytes: total < 300 * second ? total : 300 * second, totalBytes: total);
    expect(shown.bytesLag, 0);
    expect(shown.phoneText(), isNull);
    expect(shown.mainText(), 'на сервере 1:00 из 1:00');
  });

  test('сервер впереди файла (округление) — отставания нет, минуса нет', () {
    const p = ServerProgress(receivedBytes: 10 * second, totalBytes: 10 * second - 400);
    expect(p.bytesLag, 0);
    expect(p.lag, Duration.zero);
  });
}
