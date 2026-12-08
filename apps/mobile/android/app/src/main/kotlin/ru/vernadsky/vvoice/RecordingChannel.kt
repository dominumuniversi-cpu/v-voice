package ru.vernadsky.vvoice

import android.app.ForegroundServiceStartNotAllowedException
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Build
import android.util.Log
import io.flutter.plugin.common.BinaryMessenger
import io.flutter.plugin.common.EventChannel
import io.flutter.plugin.common.MethodCall
import io.flutter.plugin.common.MethodChannel

/**
 * MethodChannel "vvoice/recording" — единственная дверь между Flutter и нативным сервисом записи.
 *
 * Контракт (совпадает с iOS-частью, см. RecordingChannel.swift):
 *   start()  -> "ok" | "denied" | "not_allowed_in_background"
 *   stop()   -> "ok"
 *   state    -> "idle" | "recording" | "paused" | "stopped"
 *   events   -> поток состояний и ошибок в UI (state, error)
 */
class RecordingChannel(private val context: Context, messenger: BinaryMessenger) {

    private val channel = MethodChannel(messenger, CHANNEL)

    init {
        channel.setMethodCallHandler { call: MethodCall, result: MethodChannel.Result ->
            when (call.method) {
                "start" -> result.success(start())
                // Не stopService: служба должна сама дослать остаток и закрыть приём, а уже потом уйти.
                // Службы нет — сохраняем то, что лежит на диске, и говорим экрану путь
                // событием "saved": иначе разговор остался бы файлом, о котором никто не знает.
                "stop" -> {
                    val delivered = sendAction(RecordingService.ACTION_STOP)
                    if (!delivered) salvageRecording()
                    result.success("ok")
                }
                // Пауза обязана реально прекращать запись. Раньше действия ACTION_PAUSE/ACTION_RESUME
                // только меняли надпись состояния, микрофон продолжал писать — человек думал, что
                // запись встала, а она шла. Теперь сервис по этим действиям звук не пишет.
                "pause" -> { sendAction(RecordingService.ACTION_PAUSE); result.success("ok") }
                "resume" -> { sendAction(RecordingService.ACTION_RESUME); result.success("ok") }
                // Отвечаем ЖИВЫМ фактом службы, а не полем этого объекта. После падения процесса
                // канал создаётся заново, и его "idle" врал: служба писала, экран думал, что тихо,
                // и следующее нажатие поднимало вторую запись — «микрофон занят» от самого себя.
                "noteStep" -> {
                CrashLog.step(context, call.argument<String>("text") ?: "")
                result.success(null)
            }
            "state" -> result.success(liveState())
                // «Телефон разрешает нам работать в фоне» — на Xiaomi/Huawei/Oppo ответ часто нет,
                // и человек об этом не знает, пока не потеряет запись встречи.
                "batteryRestricted" -> result.success(batteryRestricted())
                "openBatterySettings" -> result.success(openBatterySettings())
                // Записи, лежащие на телефоне. Нужны после падения процесса: файл цел (заголовок
                // WAV обновляется на лету), но приложение о нём не знает — и разговор пропадает.
                "listRecordings" -> result.success(listRecordings())
                // Отчёт о сбое читается из системного журнала задним числом: упавшее
                // приложение себя описать не может. Путь к файлу вернётся в UI.
                "saveReport" -> result.success(DiagnosticReports.saveLogReport(context))
                // Номер версии и дата сборки прямо из пакета: человек должен видеть,
                // какая версия у него стоит, не заходя в настройки телефона.
                "appVersion" -> result.success(AppInfo.version(context))
                // Журнал шагов текстом: человек отдаёт его без поиска файла в проводнике.
                "readSteps" -> result.success(CrashLog.read(context))
                // Сессия, куда служба записи уже дослала звук целиком (пусто — ещё нет).
                "acceptedSession" -> result.success(RecordingLink.acceptedSession)
                // Когда последняя ошибка ушла экрану (мс с загрузки телефона, 0 — не было).
                // Экран спрашивает при открытии: событие он мог пропустить, пока его не было.
                "lastErrorAt" -> result.success(RecordingLink.lastErrorAt)
                // Догон звука: экран просит службу дослать накопленное (она живёт и в фоне).
                "requestSync" -> { sendAction(RecordingService.ACTION_SYNC); result.success("ok") }
                // Адрес сервера и ключ — службе: она досылает звук сама, даже когда экрана нет.
                // Живое состояние службы: экран спрашивает напрямую, если событие и ответ разошлись.
            "currentState" -> {
                val live = if (RecordingService.isRunning) {
                    if (RecordingService.isPausedNow) "paused" else "recording"
                } else {
                    state
                }
                result.success(live)
            }
            "putSyncConfig" -> {
                    putSyncConfig(call.argument<String>("base_url") ?: "", call.argument<String>("token") ?: "")
                    result.success("ok")
                }
                else -> result.notImplemented()
            }
        }
    }

    /**
     * Старт записи. Разрешён только из видимого UI: Android 12+ запрещает создавать
     * микрофонный foreground-сервис из фона, Android 14+ — вообще требование платформы.
     * Возвращаем причину, чтобы приложение показало человеку понятный экран, а не «ничего не произошло».
     */
    /**
     * Передаёт действие сервису записи. Без этого вызова команда из Dart никого не достигает.
     *
     * Пауза законна и из фона: сервис уже работает, поэтому startService безопасен.
     * На Android 12+ startForegroundService из фона даёт исключение — не ловим им паузу.
     */
    private fun sendAction(action: String): Boolean {
        // Действие не дошло. Экран по «false» сам пойдёт нативным путём (сохранить уже
        // записанное), а не останется с кнопкой «Стоп» и молчание.
        // Будить службу незачем, только если она и правда мертва (isCreated): флаг isRunning
        // снимается уже на остановке записи, когда служба жива и ещё досылает остаток —
        // именно тогда «Стоп» пришёл бы «не вовремя», и его нельзя терять.
        if ((action == RecordingService.ACTION_SYNC || action == RecordingService.ACTION_STOP) &&
            !RecordingService.isRunning && !RecordingService.isAlive) return false
        val intent = Intent(context, RecordingService::class.java).setAction(action)
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) context.startForegroundService(intent)
            else context.startService(intent)
        } catch (e: Exception) {
            // Сервис не работает — будить нечего. Молча: нечего чинить человеку.
            Log.w(TAG, "action " + action + " not delivered: " + e.message)
            return false
        }
        return true
    }

    /// Служба мертва, а на диске лежит запись: чиним заголовок и отдаём путь экрану.
    ///
    /// Заголовок WAV служба обновляла на лету, но последние две секунды в нём могли не значиться —
    /// без этого плеер считал бы разговор короче, а разбор читал бы не весь звук.
    /// Берём только свежий файл: старые доставит догон, а не эта кнопка.
    private fun salvageRecording() {
        try {
            val dir = RecordingPaths.sessionDir(context)
            val fresh = dir.listFiles()
                ?.filter { it.isFile && it.name.endsWith(".wav") && it.length() > 44 }
                ?.maxByOrNull { it.lastModified() } ?: return
            if (System.currentTimeMillis() - fresh.lastModified() > SALVAGE_WINDOW_MS) return
            RecordingPaths.finalizeWav(fresh, 16_000)
            RecordingChannel.emitSaved(fresh.absolutePath, fresh.length() / 32L)
        } catch (e: Exception) {
            Log.w(TAG, "запись с диска не восстановлена: " + e.message)
        }
    }

    /** true — система ограничивает фон, запись может оборваться без предупреждения. */
    /** Все записи на телефоне, свежие сверху. Только имя, путь, размер и время — без чтения звука. */
    private fun listRecordings(): List<Map<String, Any>> {
        val dir = RecordingPaths.sessionDir(context)
        val files = dir.listFiles() ?: return emptyList()
        return files.filter { it.isFile && it.name.endsWith(".wav") && it.length() > 44 }
            .sortedByDescending { it.lastModified() }
            .map {
                mapOf("path" to it.absolutePath, "name" to it.name,
                      "bytes" to it.length(), "modified_ms" to it.lastModified())
            }
    }

    /** Что происходит на самом деле: живая служба важнее сохранённого поля. */
    private fun liveState(): String {
        if (RecordingService.isRunning) return if (RecordingService.isPausedNow) "paused" else "recording"
        return state
    }

    private fun batteryRestricted(): Boolean {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.M) return false
        val pm = context.getSystemService(Context.POWER_SERVICE) as android.os.PowerManager
        return !pm.isIgnoringBatteryOptimizations(context.packageName)
    }

    /** Снимает ограничение батареи. Сам ничего не разрешает: решает человек в системном диалоге. */
    private fun openBatterySettings(): String {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.M) return "не_требуется"
        // Сначала прямой запрос именно для нашего приложения. Так делает и battery_plus, и любое
        // приложение с постоянной записью: система показывает ОДИН диалог «Разрешить?...».
        // Общий список настроек (ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS) — запасной путь:
        // в нём сотни строк, нужную на Samsung ещё и искать по нескольким экранам, поэтому
        // человек видел «там уже всё разрешено» и возвращался ни с чем.
        val direct = Intent(android.provider.Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS)
            .setData(Uri.parse("package:" + context.packageName))
            .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        try {
            context.startActivity(direct)
            return "диалог"
        } catch (e: Exception) {
            Log.w(TAG, "direct battery request unavailable: " + e.message)
        }
        val list = Intent(android.provider.Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS)
            .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        try {
            context.startActivity(list)
            return "список"
        } catch (e: Exception) {
            // Некоторые прошивки не имеют и этого экрана — молча падать нельзя, но и падать незачем.
            Log.w(TAG, "battery settings unavailable: " + e.message)
            return "недоступно"
        }
    }

    private fun start(): String {
        // Строка в журнале: без неё после вылета видно, что приложение запустилось и разрешения
        // выданы, но не видно главного — дошло ли дело до запуска записи.
        CrashLog.step(context, "старт записи, микрофон разрешён: " + RecordingPermissions.hasMicrophone(context))
        if (!RecordingPermissions.hasMicrophone(context)) return "denied"
        // Устройство без микрофона или «лишний» микрофон (не в воде, а занят звонком) не даёт
        // открыть звук. Отказ говорим ДО подъёма службы: иначе телефон пять секунд висит
        // с «Готовлю…», а служба потом гаснет и человек не знает почему.
        if (!RecordingPermissions.microphoneAvailable(context)) {
            CrashLog.step(context, "старт записи: микрофона на устройстве нет")
            emitError("mic_unavailable")
            return "mic_unavailable"
        }
        RecordingLink.lastErrorAt = 0L
        val intent = Intent(context, RecordingService::class.java)
        return try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) context.startForegroundService(intent)
            else context.startService(intent)
            state = "recording"
            CrashLog.step(context, "старт записи: служба поднимается")
            "ok"
        } catch (e: ForegroundServiceStartNotAllowedException) {
            Log.w(TAG, "start denied by system: " + e.message)
            emitError("not_allowed_in_background")
            "not_allowed_in_background"
        } catch (e: Exception) {
            // На Android 8–11 этого исключения нет, но бывают SecurityException и лимит сервисов.
            // Без общего перехвата метод падал бы целиком, и человек видел бы «ничего не произошло».
            Log.w(TAG, "start failed: " + e.message)
            emitError("start_failed")
            "start_failed"
        }
    }

    companion object {
        private const val TAG = "RecordingChannel"
        /** Настройки, которые приложение кладёт перед записью: адрес сервера и ключ устройства. */
        const val PREFS = "vvoice_sync"
        const val KEY_API = "api"
        const val KEY_TOKEN = "token"
        const val CHANNEL = "vvoice/recording"
        /** Свежесть файла для спасения «Стоп»: старше трёх минут — это прошлые разговоры. */
        private const val SALVAGE_WINDOW_MS = 3L * 60 * 1000
        var state: String = "idle"
            private set

        /** Контекст приложения: настройки догона читаются и из службы, где экрана нет. */
        private var appContext: Context? = null

        private var eventSink: EventChannel.EventSink? = null
        private var eventsChannel: EventChannel? = null

        fun attach(context: Context, messenger: BinaryMessenger) {
            appContext = context.applicationContext
            // ВАЖНО: это EventChannel, а не MethodChannel. Flutter при подписке присылает метод
            // listen/onListen и ждёт onListen-событие — на MethodChannel события не придут никогда.
            eventsChannel = EventChannel(messenger, CHANNEL + "/events")
            eventsChannel?.setStreamHandler(object : EventChannel.StreamHandler {
                override fun onListen(arguments: Any?, events: EventChannel.EventSink?) {
                    eventSink = events
                    appContext?.let { ctx ->
                        // Живое состояние службы, а не сохранённое поле: запись могла уже идти
                        // к моменту подписки — тогда экран застревал в «Готовлю…».
                        val now = if (RecordingService.isRunning) {
                            if (RecordingService.isPausedNow) "paused" else "recording"
                        } else state
                        CrashLog.step(ctx, "подписка готова, отдаю состояние: " + now)
                        events?.success(mapOf("type" to "state", "value" to now))
                    }
                }

                override fun onCancel(arguments: Any?) {
                    eventSink = null
                }
            })
        }

        /** Адрес сервера, заданный в приложении. Сервер настраивается на экране, а не в коде. */
        fun apiBase(context: Context): String? {
            val prefs = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
            return prefs.getString(KEY_API, null)?.trim()?.trimEnd('/')?.ifEmpty { null }
        }

        /** Ключ устройства: сервер пускает только своих. Пустая строка — открытый стенд. */
        fun deviceKey(context: Context): String {
            val prefs = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
            return prefs.getString(KEY_TOKEN, null)?.trim() ?: ""
        }

        /** Запоминает адрес сервера и ключ так, чтобы их увидела служба записи. */
        fun putSyncConfig(baseUrl: String, token: String) {
            val ctx = appContext ?: return
            val prefs = ctx.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
            prefs.edit().putString(KEY_API, baseUrl.trim().trimEnd('/')).putString(KEY_TOKEN, token.trim()).apply()
        }

        /**
         * Единственная дверь событий в Dart.
         *
         * Почему так: служба записи живёт в своём потоке (Thread-8), а Flutter принимает
         * сообщения канала ТОЛЬКО из главного потока. Прямой вызов из фонового потока давал
         * RuntimeException «Methods marked with @UiThread must be executed on the main thread»
         * и ронял процесс ровно в момент старта записи — человек видел вылет по кнопке «Слушаю».
         */
        private fun emitToFlutter(event: Map<String, Any>) {
            val main = android.os.Handler(android.os.Looper.getMainLooper())
            if (android.os.Looper.myLooper() == android.os.Looper.getMainLooper()) {
                eventSink?.success(event)
            } else {
                main.post { eventSink?.success(event) }
            }
        }

        /** Сервер уже принял весь звук этого файла: экран не должен возить его заново. */
        fun emitServerAccepted(sessionId: String) {
            emitToFlutter(mapOf("type" to "server_accepted", "session" to sessionId))
        }

        fun emitState(newState: String) {
            state = newState
            appContext?.let { ctx -> CrashLog.step(ctx, "событие: state=" + newState + ", подписчик: " + (eventSink != null)) }
            emitToFlutter(mapOf("type" to "state", "value" to newState))
        }
        /**
         * Ошибка записи словами-кодом — сразу и экрану, и в последнюю ошибку.
         *
         * Делаем оба: событие теряется, если экран ещё не подписался (на Android подписка
         * EventChannel приходит чуть позже onResume), а последняя ошибка живёт и ждёт вопроса.
         */
        fun emitError(code: String) {
            RecordingLink.lastErrorAt = android.os.SystemClock.elapsedRealtime()
            emitToFlutter(mapOf("type" to "error", "code" to code))
        }

        /** Уровень 0..1 для индикатора — тот же формат и имя поля, что в iOS. */
        fun emitLevel(rms: Float) { emitToFlutter(mapOf("type" to "level", "value" to rms)) }

        /**
         * Запись сохранена: путь к файлу и длительность.
         * Зачем событием, а не возвратом из stop(): stop() уже отдаёт "ok" и эту форму знает iOS;
         * ломать общий контракт ради пути дороже, чем добавить ещё одно событие.
         */
        /**
         * Кусок звука для онлайн-распознавания (PCM 16 бит, 16 кГц, моно).
         *
         * Почему через EventChannel, а не через поток Flutter: звук идёт десятки раз в секунду,
         * а канал событий уже используется для состояния — второй механизм добавил бы стык,
         * которого нет смысла проверять отдельно.
         */
        fun emitAudio(pcm: ByteArray) {
            emitToFlutter(mapOf("type" to "audio", "pcm" to pcm))
        }

        fun emitSaved(path: String, durationMs: Long) {
            emitToFlutter(mapOf("type" to "saved", "path" to path, "duration_ms" to durationMs))
        }

        /**
         * Фраза, распознанная самим телефоном (Android SpeechRecognizer).
         *
         * Зачем отдельный тип: этот текст не требует сети и не стоит денег, а сервер получает
         * его своим маршрутом. Смешивать с "live" нельзя — там приходит ответ облака.
         */
        fun emitPhoneText(text: String, startS: Double, endS: Double, final: Boolean) {
            emitToFlutter(mapOf(
                "type" to "phone_text", "text" to text,
                "start_s" to startS, "end_s" to endS, "final" to final,
            ))
        }

        /** Свободное место на телефоне: меньше — раньше предупредим человека. */
        fun emitStorage(freeBytes: Long) {
            emitToFlutter(mapOf("type" to "storage", "free_bytes" to freeBytes))
        }
    }
}
