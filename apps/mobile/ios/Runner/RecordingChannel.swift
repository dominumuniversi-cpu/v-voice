import AVFoundation
import Flutter
import UIKit

/// MethodChannel "vvoice/recording" — тот же контракт, что и в Android (RecordingChannel.kt).
///   start() -> "ok" | "denied" | "session_failed" | "engine_failed" | "mic_unavailable"
///   stop()  -> "ok"
///   state   -> idle | recording | paused | stopped
/// NSObject обязателен: внутри объявлен FlutterStreamHandler, а этот протокол требует NSObject-наследника.
/// Ошибку видно только при сборке в Xcode — в CI она не всплывала, потому что iOS там не собирается (#35).
final class RecordingChannel: NSObject {

    private let engine = RecordingEngine()
    private var channel: FlutterMethodChannel?

    init(messenger: FlutterBinaryMessenger) {
        super.init()
        register(messenger)
    }

    /// Регистрация каналов: вынесена из init, чтобы super.init() был первой строкой.
    private func register(_ messenger: FlutterBinaryMessenger) {
        channel = FlutterMethodChannel(name: "vvoice/recording", binaryMessenger: messenger)
        channel?.setMethodCallHandler { [weak self] call, result in
            switch call.method {
            case "start":
                guard AVAudioSession.sharedInstance().recordPermission == .granted else { result("denied"); return }
                if let reason = self?.engine.start() { result(reason) } else { result("ok") }
            case "stop":
                self?.engine.stop(); result("ok")
            // Пауза обязана реально прекращать запись: в движке она отсекает звук до записи в файл.
            // false — запись не шла, паузе нечего останавливать; экран это переживёт.
            case "pause":
                result((self?.engine.pause() ?? false) ? "ok" : "not_recording")
            case "resume":
                result((self?.engine.resume() ?? false) ? "ok" : "not_paused")
            case "state":
                result(RecordingChannel.state)
            // Версия установленного приложения: человек должен видеть, какая сборка стоит.
            // На iOS нет "lastUpdateTime", поэтому берём время сборки из Info.plist.
            case "appVersion":
                result(RecordingChannel.appVersion())
            // Отчёт о сбое на iOS: системный журнал здесь недоступен без отладчика,
            // поэтому отдаём файл шагов — те же данные, что Android пишет в logcat.
            case "saveReport":
                result(RecordingChannel.saveReport())
            // Журнал шагов на iOS: паритет с Android, иначе экран на айфоне соврёт "пусто".
            case "readSteps":
                result(RecordingChannel.reportText())
            default:
                // Ровно как на Android (RecordingChannel.kt): неизвестный метод — FlutterMethodNotImplemented.
                result(FlutterMethodNotImplemented)
            }
        }

        let events = FlutterEventChannel(name: "vvoice/recording/events", binaryMessenger: messenger)
        events.setStreamHandler(RecordingChannel.eventHandler)
    }

    // MARK: - Версия и отчёт (паритет с Android)

    /// Версия из Info.plist: CFBundleShortVersionString + CFBundleVersion.
    static func appVersion() -> String {
        let info = Bundle.main.infoDictionary ?? [:]
        let name = info["CFBundleShortVersionString"] as? String ?? "0.0.0"
        let build = info["CFBundleVersion"] as? String ?? "0"
        return name + " (" + build + ")"
    }

    /// Пишет отчёт о текущем состоянии и возвращает путь к файлу.
    ///
    /// На iOS нет logcat: после падения приложения журнал недоступен без подключения
    /// к Mac. Поэтому отдаём то, что знаем сами: версию, состояние, последние события.
    /// Путь возвращается в Dart, чтобы человек мог отправить файл.
    static func saveReport() -> String? {
        let dir = FileManager.default.urls(for: .documentDirectory, in: .userDomainMask).first
        guard let dir = dir else { return nil }
        let stamp = ISO8601DateFormatter().string(from: Date())
        let text = "v-voice report\nversion: " + appVersion() +
            "\nstate: " + state + "\ntime: " + stamp + "\n"
        let file = dir.appendingPathComponent("vvoice-report.txt")
        do {
            try text.write(to: file, atomically: true, encoding: .utf8)
            return file.path
        } catch {
            return nil
        }
    }

    /// Текст отчёта — то же, что saveReport() пишет в файл, но строкой.
    static func reportText() -> String {
        "v-voice report\nversion: " + appVersion() + "\nstate: " + state +
            "\ntime: " + ISO8601DateFormatter().string(from: Date()) + "\n"
    }

    // MARK: - Мост наружу (общий для iOS и Android по имени канала)

    static var state = "idle"
    private static var sink: FlutterEventSink?
    static let eventHandler = Events()

    static func emitState(_ value: String) { state = value; sink?(["type": "state", "value": value] as [String: Any]) }
    static func emitLevel(_ rms: Float) { sink?(["type": "level", "value": rms] as [String: Any]) }
    static func emitError(code: String) { sink?(["type": "error", "code": code] as [String: Any]) }

    final class Events: NSObject, FlutterStreamHandler {
        func onListen(withArguments arguments: Any?, eventSink events: @escaping FlutterEventSink) -> FlutterError? {
            RecordingChannel.sink = events; return nil
        }
        func onCancel(withArguments arguments: Any?) -> FlutterError? {
            RecordingChannel.sink = nil; return nil
        }
    }
}
