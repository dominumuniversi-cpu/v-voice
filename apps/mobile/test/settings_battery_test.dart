import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:v_voice/src/recording_controller.dart';
import 'package:v_voice/src/settings_screen.dart';

/// Мост-заглушка: запоминает, что его попросили открыть, и отвечает нужным кодом.
class _Bridge extends RecordingBridge {
  _Bridge(this.answer);
  final String answer;
  int calls = 0;

  @override
  Future<String> start() async => 'ok';

  @override
  Future<String> stop() async => 'ok';

  @override
  Stream<Map<String, dynamic>> get events => const Stream.empty();

  @override
  Future<String> openBatterySettings() async {
    calls += 1;
    return answer;
  }
}

Widget _screen(_Bridge bridge) => MaterialApp(
      home: SettingsScreen(
        recorder: RecordingController(bridge),
        initialServerUrl: 'https://stand.example',
        store: null,
      ),
    );

void main() {
  testWidgets('кнопка фоновой работы зовёт мост и объясняет исход', (tester) async {
    // Главное: нажатие доходит до натива, и человек узнаёт, что делать дальше.
    final bridge = _Bridge('список');
    await tester.pumpWidget(_screen(bridge));
    await tester.pumpAndSettle();

    final button = find.text('Разрешить фоновую работу');
    expect(button, findsOneWidget);

    await tester.tap(button);
    await tester.pumpAndSettle();

    expect(bridge.calls, 1, reason: 'мост должен получить ровно один вызов');
    expect(find.textContaining('Найдите это приложение'), findsOneWidget);
  });

  testWidgets('уже разрешено — экран так и говорит', (tester) async {
    final bridge = _Bridge('не_требуется');
    await tester.pumpWidget(_screen(bridge));
    await tester.pumpAndSettle();

    await tester.tap(find.text('Разрешить фоновую работу'));
    await tester.pumpAndSettle();

    expect(find.textContaining('Уже разрешено'), findsOneWidget);
  });
}
