import Flutter
import UIKit

/// Точка входа iOS-приложения.
///
/// Без этого файла канал записи на iOS не регистрируется вообще: приложение собралось бы,
/// но кнопка «Слушаю» молча ничего не делала бы — Dart видит «канал не найден» и получает
/// невнятную ошибку. Android-половина регистрирует канал в MainActivity, iOS должен здесь.
@main
@objc class AppDelegate: FlutterAppDelegate {
    /// Держим ссылку: канал обязан жить, пока живо приложение, иначе обработчик вызовов умирает.
    private var recordingChannel: RecordingChannel?

    override func application(
        _ application: UIApplication,
        didFinishLaunchingWithOptions launchOptions: [UIApplication.LaunchOptionsKey: Any]?
    ) -> Bool {
        // Сначала Flutter (и его плагины), потом канал записи. Раньше было наоборот: на старте
        // window ещё не готов, контроллер выходил nil, и канал записи не регистрировался вовсе —
        // кнопка «Слушаю» на iOS молча ничего не делала. Ошибку не было видно, пока iOS не собирался.
        GeneratedPluginRegistrant.register(with: self)
        let ready = super.application(application, didFinishLaunchingWithOptions: launchOptions)
        if let controller = window?.rootViewController as? FlutterViewController {
            recordingChannel = RecordingChannel(messenger: controller.binaryMessenger)
        }
        return ready
    }
}
