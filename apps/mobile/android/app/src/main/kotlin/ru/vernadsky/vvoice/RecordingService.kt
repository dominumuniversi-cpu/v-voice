package ru.vernadsky.vvoice

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.os.PowerManager
import android.content.pm.ServiceInfo
import android.media.AudioFormat
import android.media.AudioAttributes
import android.media.AudioFocusRequest
import android.media.AudioManager
import android.media.AudioRecord
import android.media.MediaRecorder
import android.os.Build
import android.os.Bundle
import android.os.IBinder
import android.speech.RecognitionListener
import android.speech.RecognizerIntent
import android.speech.SpeechRecognizer
import android.util.Log
import java.net.HttpURLConnection
import java.net.URL
import org.json.JSONObject
import java.io.File
import java.io.FileOutputStream

/**
 * Фоновый сервис записи микрофона.
 *
 * Правила, ради которых сервис написан именно так (docs/RESEARCH/RESEARCH-2026-11.md §1.2):
 *  - тип foreground-сервиса "microphone" обязателен на Android 14+;
 *  - `startForeground` вызывается сразу после `onStartCommand` — система убивает сервис, если этого
 *    не сделать в течение нескольких секунд;
 *  - уведомление постоянное: пользователь всегда видит, что его слушают;
 *  - старт возможен только из видимого UI. Если система отказала (`ForegroundServiceStartNotAllowedException`),
 *    `RecordingChannel` возвращает ошибку в UI, а не падает молча.
 */
// Предел — только чтобы система не прибила сессию слишком рано. Двенадцать часов вместо четырёх:
// совещание или лекция могут идти часами, и человек не должен упираться в наш потолок.
private const val MAX_RECORDING_MS = 12L * 60 * 60 * 1000

/// Что служба записи успела рассказать другим частям приложения.
///
/// Отдельный объект, а не поле в классе: RecordingChannel — не служба, и держать там
/// состояние записи было бы вторым хозяином одних и тех же данных.
object RecordingLink {
    /// Когда последняя ошибка записи ушла экрану (монотонные миллисекунды), 0 — не было.
    ///
    /// Зачем: экран может быть закрыт или ещё не построен, когда служба говорит «микрофон
    /// не создан». Событие уходило в пустоту, и человек видел «Готовлю…» без причины.
    /// По этой отметке новый экран сам спрашивает последнюю ошибку.
    @Volatile
    var lastErrorAt: Long = 0L
        internal set

    /// Путь к файлу записи, чей звук досылается. Пусто — записи нет.
    @Volatile
    var currentPath: String = ""
        internal set

    /// Запись остановлена: файл дописан, догону можно отдать его целиком и закрыть приём.
    @Volatile
    var recordingClosed: Boolean = false
        internal set

    /// Сессия на сервере, к которой привязан звук. Пусто — ещё открывается.
    @Volatile
    var session: String = ""
        internal set

    /// Сколько байт записи сервер уже принял.
    @Volatile
    var offset: Long = 0
        internal set

    /// Сессия, звук которой уже целиком на сервере. Экран после этого не заводит вторую.
    @Volatile
    var acceptedSession: String = ""
        private set

    fun rememberAccepted(session: String) { acceptedSession = session }

    /// Новая запись: прошлое «звук уже на сервере» к ней не относится.
    internal fun forgetAccepted() { acceptedSession = "" }

    /// Правда ли, что звук этой сессии уже целиком на сервере.
    fun accepted(session: String?): Boolean =
        !session.isNullOrEmpty() && acceptedSession == session
}

class RecordingService : Service() {

    private var recorder: AudioRecord? = null
    // Распознавание речи на самом телефоне: идёт рядом с записью и не мешает файлу.
    private var recognizer: android.speech.SpeechRecognizer? = null
    // Время старта записи: по нему считаются приблизительные таймкоды фраз с телефона.
    private var startedAtMs: Long = 0
    // Отказы распознавания подряд: три подряд — микрофон занят записью, дальше не пробуем.
    private var denied: Int = 0
    private var writer: FileOutputStream? = null
    /// Файл текущей записи: финализация и событие saved должны говорить об этом же файле.
    private var currentFile: File? = null
    // Догон звука на сервер. Живёт в службе, а не на экране: экран в фоне не получает событий,
    // и 30.11.2026 из 22 минут разговора на сервере оказалось 1:47.
    private var syncThread: Thread? = null
    private var syncWanted = false
    private var syncSession: String? = null
    private var syncOffset: Long = 0
    private var sentChunks = 0
    private var syncClosed = false
    /** Замок ожидания догона: по нему «Стоп» будит поток сразу, а не через 20 секунд. */
    private val syncLock = Object()
    private var syncWake = false
    /** Какая цифра уже стоит в уведомлении: лишние перерисовки — мигание в шторке. */
    private var shownOffset = 0L
    /// В шторке стоит предупреждение «микрофон занят»: цифра догона его не затирает.
    @Volatile
    private var noticeLocked = false
    /// Служба уже в foreground: до этого уведомление трогать нельзя (см. updateNotice).
    private var foreground = false
    /// Поколение «Стоп»: пока не сменилось, ждать догон и гасить службу нужно только одному.
    private var stopTicket = 0
    /// Последняя приёмная сессия этой записи: перезапуск догона начинается с «всё на сервере»,
    /// если именно она уже целиком принята. Чужая сессия (прошлая запись) сюда не подходит.
    private var lastAccepted = ""
    /// Номер последнего onStartCommand: stopSelf(startId) не гасит службу, которую уже перезапустили.
    private var lastStartId = 0
    // Старые записи обходим по одной за проход и не повторяем те же файлы.
    private var backlogDone = false
    private val backlogTried = HashSet<String>()
    private var focusRequest: Any? = null
    private var voiceLost = false
    private var worker: Thread? = null
    private var paused = false // пауза: микрофон читается, но ни файл, ни сервер не получают звук
    private var running = false
    /// Уже записали в журнал «первый звук прочитан»: одна строка на запись, а не на кусок.
    @Volatile
    private var soundProven = false

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        // Перезапуск системой после гибели процесса приходит с null intent. Писать в этом случае
        // нельзя: человек запись не возобновлял, согласия на новую запись нет, а старый файл уже
        // закрыт. Честный выход; сохранившийся звук восстановит разбор при следующем открытии.
        lastStartId = startId
        // Служба жива, даже если запись уже остановлена и догон ещё идёт: по этому признаку
        // «Стоп» знает, что будить нужно (см. RecordingChannel.sendAction).
        isAlive = true
        if (intent == null) {
            stopSelf()
            return START_NOT_STICKY
        }
        when (intent.action) {
            // FinishAndStop сам погасит службу, когда остаток уедет. Служба могла быть ещё не
            // в foreground (старт не успел) — «Стоп» без этого вылетел бы: старт из фона обязует
            // показать уведомление. Поток ожидания не держит главный поток.
            ACTION_STOP -> { startForegroundIfNeeded(); finishAndStop(); return START_NOT_STICKY }
            // Перевыпускаем уведомление: иначе кнопка в шторке навсегда осталась бы «Пауза»,
            // даже когда запись уже идёт.
            ACTION_PAUSE -> { paused = true; isPausedNow = true; stopPhoneRecognition(); RecordingChannel.emitState("paused"); startForegroundWithNotification(); return START_STICKY }
            ACTION_RESUME -> { paused = false; isPausedNow = false; denied = 0; startPhoneRecognition(); RecordingChannel.emitState("recording"); startForegroundWithNotification(); return START_STICKY }
            // Экран просит дослать звук: догон уже идёт вместе с записью, будить его незачем.
            ACTION_SYNC -> return START_STICKY
        }
        CrashLog.step(this, "служба: команда старта")
        // Уведомление показываем ДО открытия микрофона: у службы пять секунд на startForeground,
        // и чем раньше он сделан, тем меньше шансов, что система прибьёт службу на старте.
        startForegroundWithNotification()
        CrashLog.step(this, "служба: уведомление показано, открываю запись")
        startRecording()
        // Догон поднимаем вместе с записью: он идёт, пока служба жива, и не зависит от экрана.
        startSync()
        return START_STICKY
    }

    /** Постоянное уведомление с кнопкой «стоп» — обязательный индикатор записи. */
    // Частичный wake lock: не даёт системе усыпить сеть и диск, пока идёт запись.
    // Для этого нужен именно PARTIAL — экран при этом остаётся погашенным, как и должен.
    private var wakeLock: PowerManager.WakeLock? = null

    private fun acquireWakeLock() {
        if (wakeLock != null) return
        val power = getSystemService(Context.POWER_SERVICE) as PowerManager
        wakeLock = power.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "vvoice:recording").apply {
            setReferenceCounted(false)
            acquire(MAX_RECORDING_MS)
        }
    }

    private fun releaseWakeLock() {
        wakeLock?.let { if (it.isHeld) it.release() }
        wakeLock = null
    }

    private fun startForegroundWithNotification() {
        val nm = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        val channel = NotificationChannel(
            CHANNEL_ID,
            getString(R.string.recording_channel),
            // LOW ещё пропускает звук на части прошивок; MIN — без звука и вибрации совсем.
            NotificationManager.IMPORTANCE_MIN
        )
        // Звук выключен явно: цифра «принято» обновляется каждые несколько секунд,
        // и каждое обновление давало писк, хотя запись этого не требует.
        channel.setSound(null, null)
        channel.enableVibration(false)
        channel.setShowBadge(false)
        // Уже созданный канал сохраняет прежние настройки — перезаписываем их при старте.
        nm.createNotificationChannel(channel)

        // Кнопка «Стоп» обязательна: телефон в кармане, и остановить запись иначе нечем.
        // Пауза — по той же причине. Второй строкой — сколько звука уже на сервере: это
        // единственная честная цифра, когда телефон в кармане, а экран погашен.
        val accepted = serverText()
        val notification: Notification = Notification.Builder(this, CHANNEL_ID)
            .setContentTitle(getString(R.string.recording_title))
            .setContentText(if (accepted != RUNNING_TEXT) accepted else getString(R.string.recording_text))
            .setSmallIcon(R.drawable.ic_launcher)
            .setOngoing(true)
            .setContentIntent(openIntent())
            .addAction(Notification.Action.Builder(null, getString(if (paused) R.string.resume else R.string.pause_label), pauseIntent()).build())
            .addAction(Notification.Action.Builder(null, getString(R.string.stop), stopIntent()).build())
            .build()

        // Какой тип службы заявлять прямо сейчас. Правило платформы: тип должен быть
        // «честным» — микрофон, когда запись идёт, и только dataSync, когда идёт досылка
        // остатка. Иначе Android 14+ бросает SecurityException («несоответствующий тип»),
        // и служба падает ровно в тот момент, когда должна спасать запись.
        val type = if (running) {
            ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE or ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC
        } else {
            ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC
        }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            startForeground(NOTIF_ID, notification, type)
        } else {
            startForeground(NOTIF_ID, notification)
        }
        foreground = true
    }

    /** Загрузка звука ещё идёт: приём открыт, а закрыт ещё не он. */
    private fun stillSending(): Boolean = syncOffset > 0L && !syncClosed

    /// Обязательный startForeground, если служба его ещё не сделала.
    ///
    /// Зачем: каждое «Стоп» и «Пауза» из Dart идёт через startForegroundService. Пять секунд без
    /// startForeground — и система гасит службу с вылетом приложения (Android 12+ бросает
    /// ForegroundServiceDidNotStartInTimeException). А на Android 14 службу с типом microphone,
    /// запущенную из фона, система не даст поднять вовсе: тогда честно говорим экрану «нельзя»,
    /// но сначала сохраняем то, что уже записано, — звук терять нельзя даже при отказе платформы.
    private fun startForegroundIfNeeded() {
        if (foreground) return
        // Микрофон службе здесь уже не нужен: запись остановлена, досылается готовый звук.
        // Поэтому только dataSync — это единственный тип, который в фоне (Android 15+)
        // система ещё может разрешить, если приложению выдали исключение для догона.
        val blankNotice = !stillSending()
        val type = ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC
        try {
            val notice = Notification.Builder(this, CHANNEL_ID)
                .setContentTitle(getString(R.string.recording_title))
                .setContentText(serverText())
                .setSmallIcon(R.drawable.ic_launcher)
                .setOngoing(true)
                .build()
            startForeground(NOTIF_ID, notice, type)
            foreground = true
            if (blankNotice) {
                // Досылать нечего — и висящее уведомление о записи было бы ложью. Оно мешает
                // выходить из foreground: сначала выходим из службы, потом гасим уведомление.
                stopForeground(STOP_FOREGROUND_REMOVE)
                foreground = false
            }
        } catch (e: Exception) {
            // Система не пустила в foreground: у службы 5 секунд, и уведомление показать нечем.
            // Поэтому запись сразу закрываем и гасим службу — без исключения на главном потоке.
            Log.w(TAG, "stop из фона не разрешён системой: " + e.message)
            runCatching { stopRecording() }
            stopSelf(lastStartId)
        }
    }

    /// Открывает микрофон, перебирая источники звука от безопасного к специализированному.
    ///
    /// Зачем перебор: VOICE_RECOGNITION на части прошивок Samsung (S10/S20, Android 12)
    /// роняет процесс нативным исключением до возврата конструктора — Java его не ловит.
    /// MIC такого не требует и работает везде; остальные — запас.
    private fun openMicrophone(minBuf: Int): AudioRecord? {
        val sources = intArrayOf(
            MediaRecorder.AudioSource.MIC,
            MediaRecorder.AudioSource.DEFAULT,
            MediaRecorder.AudioSource.VOICE_RECOGNITION,
        )
        for (source in sources) {
            CrashLog.step(this, "запись: пробую источник звука " + source)
            try {
                val rec = AudioRecord(
                    source, SAMPLE_RATE, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT, minBuf * 4
                )
                if (rec.state == AudioRecord.STATE_INITIALIZED) return rec
                rec.release()
            } catch (e: Exception) {
                // Источник не подошёл — пробуем следующий. Здесь ловим IllegalArgumentException
                // и SecurityException; нативный краш перехватить нельзя, поэтому MIC идёт первым.
                Log.w(TAG, "источник звука " + source + " не подошёл: " + e.message)
                CrashLog.step(this, "запись: источник " + source + " не подошёл: " + e.message)
            }
        }
        return null
    }

    private fun startRecording() {
        // Выход из уже идущей записи ДО фокуса и блокировки: иначе повторный старт
        // забирал аудиофокус у работающего экземпляра, тот терял микрофон,
        // и следующий запуск получал «микрофон занят» от собственного же приложения.
        if (running) return
        // Метки перед каждым шагом: после «команда старта» журнал молчал 59 секунд, и было
        // не видно, на чём служба остановилась. Одна из этих строк назовёт точку точно.
        CrashLog.step(this, "запись: беру блокировку экрана")
        acquireWakeLock()
        // Аудиофокус просим только для распознавания на телефоне (startPhoneRecognition):
        // Android 10+ запрещает SpeechRecognizer слушать микрофон без него, и тогда
        // «живого текста» не будет никогда. Флаг — чтобы журнал говорил правду.
        voiceLost = false
        // Аудиофокус для записи файла НЕ запрашиваем. Журнал показал: AUDIOFOCUS_GAIN система
        // забирает и возвращает каждые 5 секунд, и каждый возврат — звуковой сигнал телефона.
        // Диктофону фокус не нужен: он ничего не воспроизводит, а микрофон ему не требуется
        // ни у кого отбирать. Признак «звонок занял микрофон» теперь определяем по самому
        // AudioRecord: если чтение возвращает нули или ошибку, звука нет — тогда и предупреждаем.
        CrashLog.step(this, "запись: аудиофокус не запрашиваю (диктофону он не нужен)")
        CrashLog.step(this, "запись: считаю буфер")
        val minBuf = AudioRecord.getMinBufferSize(SAMPLE_RATE, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT)
        CrashLog.step(this, "запись: открываю микрофон, буфер=" + minBuf)
        // Источник звука пробуем по очереди: VOICE_RECOGNITION на части прошивок Samsung
        // (S10/S20, Android 12) роняет процесс нативным исключением ещё до возврата
        // конструктора — из Java его не перехватить. MIC как первый выбор безопаснее:
        // это обычная запись с микрофона, без требований к голосовому триггеру.
        val record = openMicrophone(minBuf)
        CrashLog.step(this, "запись: микрофон " + (if (record == null) "не создан" else "состояние " + record.state))
        if (record == null || record.state != AudioRecord.STATE_INITIALIZED) {
            record?.release()
            // Микрофона нет — файла не будет: прошлая запись не должна подменить это имя.
            currentFile = null
            RecordingChannel.emitError("mic_unavailable")
            stopSelf()
            return
        }

        running = true
        isRunning = true
        soundProven = false
        // «Стоп» в прошлой сессии уже отработал: новый старт — новый счёт поколений.
        stopTicket += 1
        // Заводя НОВУЮ запись, сразу говорим догону «прошлой вести не отдавай»: флаг живёт
        // в object весь срок процесса, и после первого «Стоп» он остался бы true. Тогда догон
        // второй записи закрыл бы приём на первом куске — весь разговор на телефоне.
        RecordingLink.recordingClosed = false
        RecordingLink.forgetAccepted()
        RecordingLink.session = ""
        RecordingLink.offset = 0
        syncSession = null
        syncOffset = 0
        shownOffset = 0
        syncClosed = false
        RecordingLink.currentPath = ""

        // Имя по времени старта: вторая запись не должна затирать первую.
        val file = RecordingPaths.newRecordingFile(this)
        // Файл знает о себе сам: если writer не откроется, в stopRecording не подменится
        // чужое имя («rec-unknown.wav»).
        currentFile = file
        stopPhoneRecognition() // прошлый распознаватель держал бы микрофон
        writer = try { FileOutputStream(file) } catch (e: Exception) {
            // Место кончилось ещё до первого куска: говорим экрану прямо, а служба гаснет.
            Log.w(TAG, "файл записи не открылся: " + e.message)
            try { record.release() } catch (e2: Exception) { Log.w(TAG, "release: " + e2.message) }
            RecordingChannel.emitError("disk_full")
            stopRecording()
            stopSelf(lastStartId)
            return
        }
        CrashLog.step(this, "запись: файл открыт")
        writer?.write(WavHeader.empty(SAMPLE_RATE))
        // Место на телефоне — до начала записи и по ходу: час разговора это ~115 МБ,
        // и узнать о нехватке лучше заранее, чем на середине совещания.
        emitFreeSpace()

        startedAtMs = System.currentTimeMillis()
        CrashLog.step(this, "запись: стартую AudioRecord")
        record.startRecording()
        CrashLog.step(this, "запись: AudioRecord капает, состояние " + record.recordingState)
        recorder = record
        RecordingChannel.emitState("recording")
        if (denied < 3) startPhoneRecognition()

        // Буфер пишется на диск каждые ~200 мс: система может убить процесс, аудио должно остаться.
        worker = Thread {
            CrashLog.step(applicationContext, "поток чтения стартовал")
            val buf = ByteArray(minBuf)
            var sinceLevel = 0
            var headerTick = 0
            // Куски меньше 100 мс отправлять бессмысленно: событий будет больше, чем пользы,
            // а распознаватель всё равно ждёт окно. Копим и отдаём пачкой.
            val pendingAudio = java.io.ByteArrayOutputStream()
            var spins = 0
            var readTotal = 0L
            // Пиковый сигнал с текущего окна и сколько окон подряд микрофон отдал тишину.
            // Нули от AudioRecord — не «тишина в комнате», а «микрофон нам не отдали»:
            // так ведёт себя звонок и другое приложение с признаком тревоги (Android 11+),
            // и человек должен увидеть это словами, а не выключенным индикатором.
            var peak = 0
            var silentChunks = 0
            var silentWarned = false
            // Диагностика живой пробы (debug-сборка): «звук идёт» доказывается числами.
            var peakSinceReport = 0
            var reportAt = System.currentTimeMillis()
            while (running) {
                val read = record.read(buf, 0, buf.size)
                spins += 1
                // Раз в ~2.5 секунды (буфер 1280 байт ≈ 40 мс): показываем, идёт ли звук
                // и растёт ли файл. Без этого 58 секунд записи не отличить от 58 секунд тишины.
                if (spins % 64 == 0) {
                    CrashLog.step(applicationContext,
                        "поток чтения: витков " + spins + ", прочитано " + readTotal +
                            " байт, файл " + (currentFile?.length() ?: 0L) + " байт, last=" + read)
                }
                // Живая проба: строка «звук идёт, пик=N» — единственное доказательство, что
                // микрофон захвачен, без чтения буфера на телефоне. Отдельно от журнала:
                // она уходит в logcat, и её видно в отчёте о сбое.
                if (System.currentTimeMillis() - reportAt >= 2000L) {
                    val peakNow = peakSinceReport
                    Log.i(TAG, "звук идёт: прочитано " + readTotal + " байт, пик за 2 с " + peakNow +
                        (if (peakNow == 0) " — микрофон отдаёт тишину" else ""))
                    reportAt = System.currentTimeMillis()
                    peakSinceReport = 0
                }
                if (read <= 0) {
                    CrashLog.step(applicationContext, "поток чтения: read вернул " + read)
                }
                if (read > 0) {
                    readTotal += read
                    // Сбой записи на диск (кончилось место) не должен тихо убивать поток:
                    // иначе экран показывает «идёт запись», а файла больше нет.
                    // Пауза: звук не пишем и никуда не шлём. Микрофон продолжает читаться, поэтому
                    // возобновление мгновенное, но в файл и на сервер паузный звук не попадает —
                    // иначе «пауза» была бы надписью, а не действием.
                    if (paused) continue
                    try {
                        writer?.write(buf, 0, read)
                        writer?.flush()
                    } catch (e: java.io.IOException) {
                        // stopRecording из ЭТОГО потока пытался бы join самого себя — таймаут в секунду.
                        // Поэтому: снимаем флаг, просим службу гаситься, а полное закрытие
                        // записи делает главный поток в onDestroy (stopRecording идемпотентен).
                        RecordingChannel.emitError("disk_full")
                        running = false
                        stopSelf(lastStartId)
                        break
                    }
                    // Уровень считаем здесь, где данные уже в руках: отдельный опрос не нужен,
                    // а AudioRecord (в отличие от MediaRecorder) сам амплитуду не отдаёт.
                    // Заголовок WAV обновляем на лету (раз в ~2 с). Без этого убийство процесса
                    // системой (Xiaomi/Huawei и «экономия батареи») оставляло файл с длиной 0:
                    // звук на диске есть, а прочитать его нельзя. Терять 2 секунды лучше, чем всю встречу.
                    headerTick += read
                    if (headerTick >= HEADER_REFRESH_BYTES) {
                        headerTick = 0
                        currentFile?.let { RecordingPaths.finalizeWav(it, SAMPLE_RATE) }
                        // Раз в пару секунд — свежие цифры о месте. Никаких ограничений длины:
                        // совещание может идти два часа, и человек должен видеть приближение конца.
                        emitFreeSpace()
                    }
                    // Пик окна: по нему отличаем «микрофон молчит» от «в комнате тихо».
                    run {
                        var p = 0
                        var j = 0
                        while (j + 1 < read) {
                            val s = ((buf[j + 1].toInt() shl 8) or (buf[j].toInt() and 0xFF))
                            val abs = if (s < 0) -s else s
                            if (abs > p) p = abs
                            j += 2
                        }
                        if (p > peak) peak = p
                        if (p > peakSinceReport) peakSinceReport = p
                    }
                    sinceLevel += read
                    if (sinceLevel >= LEVEL_WINDOW_BYTES) {
                        sinceLevel = 0
                        // Окно уровня — 100 мс. Пик нужно обнулять КАЖДОЕ окно: раньше он жил
                        // до срабатывания проверки и расти больше не мог, так что индикатор
                        // уровня замирал, а «микрофон молчит» могло прийти на живом голосе.
                        val windowPeak = peak
                        peak = 0
                        // Окно уровня — ОДИН кусок (6400 байт = 200 мс на 16 кГц), и там же
                        // граница резки на куски для живого текста (3200 байт). Так индикатор
                        // «есть звук / нет звука» просыпается дважды за 200 мс, и появление
                        // голоса видно сразу — раньше это случалось раз в 400 мс.
                        if (windowPeak < SILENCE_PEAK) {
                            silentChunks += 1
                            if (silentChunks >= SILENT_WINDOWS_WARN && !silentWarned) {
                                silentWarned = true
                                CrashLog.step(applicationContext, "запись: микрофон отдаёт тишину (микрофон занят?)")
                                RecordingChannel.emitError("mic_silent")
                            }
                        } else {
                            silentChunks = 0
                            silentWarned = false
                        }
                        RecordingChannel.emitLevel(rmsOf(buf, read))
                    }
                    // Живой текст: отдаём звук наружу небольшими кусками. Файл при этом пишется
                    // как раньше — разбор после «стоп» не должен пострадать от онлайн-режима.
                    pendingAudio.write(buf, 0, read)
                    if (pendingAudio.size() >= AUDIO_CHUNK_BYTES) {
                        RecordingChannel.emitAudio(pendingAudio.toByteArray())
                        pendingAudio.reset()
                    }
                    // Первый кусок звука — доказательство, что микрофон отдаёт разговор.
                    // Пишется один раз за запись: без этого «0 с» на экране не отличить
                    // от «микрофон не захвачен», а это самые разные поломки.
                    if (!soundProven) {
                        soundProven = true
                        CrashLog.step(applicationContext, "запись: первый звук прочитан, передаю экрану")
                    }
                }
            }
        }.also { it.start() }
    }

    /// Сколько ещё можно записать: свободное место на диске данных приложения.
    ///
    /// Никаких потолков по длительности здесь нет — только честный ответ, когда место кончается.
    private fun emitFreeSpace() {
        try {
            val stat = android.os.StatFs(filesDir.absolutePath)
            RecordingChannel.emitStorage(stat.availableBytes)
        } catch (e: Exception) {
            Log.i(TAG, "свободное место не узнать: " + e.message)
        }
    }

    /// Распознавание речи на самом телефоне, параллельно записи.
    ///
    /// Зачем: встроенное распознавание Android бесплатно, работает без сети (на новых версиях)
    /// и слышит тихие минуты, которые облачный поток отбрасывает как шум. Его текст идёт в UI
    /// тем же событием, что и облачный: человеку всё равно, кто услышал.
    ///
    /// На один микрофон два слушателя не встанут: пока AudioRecord пишет файл, SpeechRecognizer
    /// может отказать («microphone busy»). Это не ошибка записи — тогда текст придёт из
    /// облачного потока, и человек всё равно увидит расшифровку.
    private fun startPhoneRecognition() {
        if (recognizer != null) return // уже слушает
        if (!SpeechRecognizer.isRecognitionAvailable(this)) return
        // Android 10+ без аудиофокуса SpeechRecognizer получает пустой звук: ERROR_NO_MATCH
        // на каждую попытку. Просим фокус здесь, а не в записи файла — файл его не требует.
        if (!voiceLost) requestAudioFocus()
        try {
            stopPhoneRecognition()
            recognizer = SpeechRecognizer.createSpeechRecognizer(this)
            recognizer?.setRecognitionListener(object : RecognitionListener {
                override fun onPartialResults(partialResults: Bundle?) {
                    emitRecognized(partialResults, final = false)
                }

                override fun onResults(results: Bundle?) {
                    // Удачное распознавание — счётчик отказов по нулям: редкие сбои за час
                    // (сеть, шум) не должны выключать распознавание до конца встречи.
                    denied = 0
                    emitRecognized(results, final = true)
                    // Слушаем дальше: разговор не заканчивается вместе с фразой.
                    if (running && !paused) restartPhoneRecognition()
                }

                override fun onError(error: Int) {
                    // NETWORK_TIMEOUT, NO_MATCH, BUSY и прочие — не повод останавливать запись.
                    Log.i(TAG, "распознавание на телефоне: ошибка " + error)
                    // Если распознавателю не дают микрофон, он будет отказывать бесконечно, и каждый
                    // отказ — это захват аудио в борьбе с нашей записью. Три отказа подряд — значит
                    // на этом телефоне рядом с записью он не работает; текст придёт из облака.
                    denied += 1
                    if (denied >= 3) {
                        Log.i(TAG, "распознавание на телефоне выключаю: микрофон занят записью")
                        stopPhoneRecognition()
                        return
                    }
                    if (running && !paused) restartPhoneRecognition()
                }

                override fun onReadyForSpeech(params: Bundle?) { denied = 0 }
                override fun onBeginningOfSpeech() {}
                override fun onRmsChanged(rmsdB: Float) {}
                override fun onBufferReceived(buffer: ByteArray?) {}
                override fun onEndOfSpeech() {}
                override fun onEvent(eventType: Int, params: Bundle?) {}
            })
            restartPhoneRecognition()
        } catch (e: Exception) {
            // Распознавания нет — не беда: запись и облачный текст работают без него.
            Log.i(TAG, "распознавание на телефоне недоступно: " + e.message)
            recognizer = null
        }
    }

    private fun restartPhoneRecognition() {
        // Пока идёт пауза, микрофон не слушаем: фразы с паузы не должны попадать в разговор.
        if (!running || paused) return
        try {
            recognizer?.cancel()
            val intent = Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH).apply {
                putExtra(RecognizerIntent.EXTRA_LANGUAGE_MODEL, RecognizerIntent.LANGUAGE_MODEL_FREE_FORM)
                putExtra(RecognizerIntent.EXTRA_LANGUAGE, "ru-RU")
                putExtra(RecognizerIntent.EXTRA_PARTIAL_RESULTS, true)
                putExtra(RecognizerIntent.EXTRA_MAX_RESULTS, 1)
            }
            recognizer?.startListening(intent)
        } catch (e: Exception) {
            Log.i(TAG, "распознавание на телефоне не запустилось: " + e.message)
        }
    }

    /// Отдаёт распознанную на телефоне фразу в UI.
    ///
    /// Таймкоды: телефон их не знает. Ставим приблизительные — по времени от старта записи,
    /// чтобы фраза не выглядела вырванной из середины разговора.
    private fun emitRecognized(bundle: Bundle?, final: Boolean) {
        val list = bundle?.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION) ?: return
        val text = list.firstOrNull()?.trim().orEmpty()
        if (text.isEmpty()) return
        val now = System.currentTimeMillis()
        val start = (now - startedAtMs - text.length * 60L) / 1000.0
        val end = (now - startedAtMs) / 1000.0
        RecordingChannel.emitPhoneText(text, maxOf(0.0, start), maxOf(0.0, end), final)
    }

    private fun stopPhoneRecognition() {
        try {
            // Останавливаем и уничтожаем: иначе распознаватель держит микрофон и «ест» звук
            // из-под нашей записи.
            recognizer?.cancel()
            recognizer?.destroy()
        } catch (e: Exception) {
            Log.i(TAG, "распознавание на телефоне не остановилось: " + e.message)
        }
        recognizer = null
    }

    /// Останавливает запись и отчитывается экрану одним «saved».
    ///
    /// Повторный вызов безопасен и НИЧЕГО не повторяет: второго «saved» экран не увидит
    /// (иначе файл разбора подменился бы на «rec-unknown.wav»), а запись без записи не заводится.
    private fun stopRecording() {
        // Флаг записи снимаем первым делом: по нему «Стоп» знает, что останавливать уже нечего,
        // а поток чтения выходит из своего цикла, не трогая закрытый writer.
        // Службу гасим только тогда, когда это ТОТ ЖЕ вызов, а не «Стоп» из прошлой сессии:
        // страховка от «startForegroundService без startForeground в 5 секунд».
        val stopId = if (stopTicket == 0) lastStartId else null
        CrashLog.step(this, "служба: остановка, микрофон отпускаем")
        val wasRunning = running
        running = false
        isRunning = false
        isPausedNow = false
        synchronized(syncLock) { syncWake = true; (syncLock as Object).notifyAll() }
        if (!wasRunning && currentFile == null) return
        stopPhoneRecognition()
        releaseWakeLock()
        worker?.join(1_000)
        worker = null
        recorder?.let {
            try { it.stop() } catch (e: IllegalStateException) { Log.w(TAG, "stop: " + e.message) }
            it.release()
        }
        recorder = null
        writer?.close()
        writer = null
        // Файл дописан — значит догону больше нечего ждать «а вдруг вырастет»: он закроет приём.
        // Флаг ставим ДО сообщения экрану. Экран на «stopped» сразу опрашивает acceptedSession(),
        // и при обратном порядке (сначала событие, потом флаг) застал бы запись ещё открытой.
        // Ждать здесь сам догон нельзя: stopRecording идёт на главном потоке службы, и ожидание
        // заблокировало бы «Стоп» в уведомлении до таймаута сети — система убила бы службу.
        // Ожидание живёт в finishAndStop (отдельный поток) и в onDestroy.
        RecordingLink.recordingClosed = true
        synchronized(syncLock) { syncWake = true; (syncLock as Object).notifyAll() }
        // Без файла записи отчитываться не о чем: службу погасили, не начав запись.
        val done = currentFile ?: return
        // Повторный вызов при закрытой службе сюда не доходит — второго «saved» не будет.
        currentFile = null
        // Финализируем WAV-заголовок, чтобы файл читался любым плеером/фоновым процессором.
        RecordingPaths.finalizeWav(done, SAMPLE_RATE)
        RecordingChannel.emitState("stopped")
        // Путь нужен наверху: без него экран разбора не знает, какую запись отправлять на сервер.
        val durationMs = if (done.exists()) (done.length() / 32L) else 0L
        RecordingChannel.emitSaved(done.absolutePath, durationMs)
        // startForegroundService без startForeground в 5 секунд — вылет: гасимся явно,
        // если к этому времени служба в foreground ещё не встала (догон идёт — не мешаем).
        val settling = syncOffset > 0L && !syncClosed && syncThread?.isAlive == true
        if (stopId != null && !foreground && !settling) stopSelf(stopId)
    }

    /// Ждёт, пока догон закроет приём, но не дольше `limitMs`. true — приём закрыт.
    ///
    /// Вызывать только из отдельного потока: у главного есть дела поважнее, чем ждать сеть.
    private fun awaitSyncClosed(limitMs: Long): Boolean {
        val deadline = System.currentTimeMillis() + limitMs
        while (System.currentTimeMillis() < deadline) {
            if (syncClosed) return true
            // Поток догона уже ушёл, а приём не закрыт — ждать некого.
            if (syncThread?.isAlive != true) return syncClosed
            try { Thread.sleep(200) } catch (e: InterruptedException) { return syncClosed }
        }
        return syncClosed
    }

    /**
     * Аудио-фокус: звонок или другой диктофон могут забрать микрофон, и запись превращается в тишину.
     * Молчать об этом нельзя — человек уверен, что собеседник записан, а в файле ничего нет.
     */
    /** Отпускаем фокус при остановке: иначе телефон считает микрофон занятым и после записи. */
    private fun abandonFocus() {
        try {
          val am = getSystemService(Context.AUDIO_SERVICE) as AudioManager
          val req = focusRequest as? AudioFocusRequest
          if (req != null) am.abandonAudioFocusRequest(req)
        } catch (e: Exception) {
          Log.w(TAG, "focus release failed: " + e.message)
        }
    }

    /** Выдан ли нам фокус хоть раз: начальное LOSS_TRANSIENT потерей не считается. */
    private var focusGranted = false

    private fun requestAudioFocus() {
        try {
            val am = getSystemService(Context.AUDIO_SERVICE) as AudioManager
            val request = AudioFocusRequest.Builder(AudioManager.AUDIOFOCUS_GAIN)
                .setAudioAttributes(
                    AudioAttributes.Builder()
                        .setUsage(AudioAttributes.USAGE_MEDIA)
                        .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                        .build()
                )
                .setOnAudioFocusChangeListener { change ->
                    // Сразу после requestAudioFocus система присылает начальное состояние
                    // LOSS_TRANSIENT — это НЕ потеря фокуса, а «ещё не выдан». Если принять его
                    // за потерю, экран пишет «Микрофон занят», хотя запись идёт нормально.
                    // Поэтому потеря считается только после того, как фокус был получен.
                    CrashLog.step(this, "фокус: событие " + change + ", фокус получен: " + focusGranted)
                    if (change == AudioManager.AUDIOFOCUS_GAIN) {
                        focusGranted = true
                    }
                    if (!focusGranted) return@setOnAudioFocusChangeListener
                    // Потеря надолго — это звонок или чужой диктофон: предупреждаем сразу.
                    if (change == AudioManager.AUDIOFOCUS_LOSS || change == AudioManager.AUDIOFOCUS_LOSS_TRANSIENT) {
                        // Третья проверка: если AudioRecord реально пишет, фокус нам не критичен —
                        // пугать человека «микрофон занят» при живом микрофоне нельзя.
                        if (recorder?.recordingState == AudioRecord.RECORDSTATE_RECORDING) {
                            CrashLog.step(this, "фокус: потеря, но запись идёт — предупреждение не показываем")
                            return@setOnAudioFocusChangeListener
                        }
                        voiceLost = true
                        RecordingChannel.emitError("audio_focus_lost")
                        noticeLocked = true
                        updateNotice(LOST_TEXT)
                    } else if (change == AudioManager.AUDIOFOCUS_GAIN && voiceLost) {
                        voiceLost = false
                        noticeLocked = false
                        updateNotice(RUNNING_TEXT)
                    }
                }
                .build()
            am.requestAudioFocus(request)
            focusRequest = request
        } catch (e: Exception) {
            // Нет фокуса — ещё не значит, что записи нет: микрофон может работать и так.
            Log.w(TAG, "audio focus unavailable: " + e.message)
        }
    }

    /// «на сервере 12:34» — та же цифра, что показывает экран (main.dart, _mmss без ведущего нуля).
    ///
    /// Формат собираем руками, а не String.format: формат зависит от локали телефона, и в русской
    /// «12:34» пришлось бы защищать от других цифр ради двух чисел из двух байтов.
    private fun onServerText(bytes: Long): String {
        val seconds = (bytes / 32000L).coerceAtLeast(0L)
        val min = seconds / 60
        val sec = seconds % 60
        return "на сервере " + min + ":" + (if (sec < 10) "0" else "") + sec
    }

    /// Цифра для уведомления: сколько звука сервер УЖЕ принял по этой записи.
    ///
    /// Считаем от настоящего принятого объёма, а не по «последнему проходу»: у прошлой записи
    /// он другой, и цифра с чужого разговора в шторке хуже, чем никакой.
    private fun serverText(): String {
        val now = RecordingLink.offset
        // Файл записи с WAV-заголовком, а объём сервера считает по звуку: 44 байта заголовка
        // не должны выглядеть первой секундой речи.
        val accepted = (now - WAV_HEADER_BYTES).coerceAtLeast(0L)
        if (accepted <= 0L) return RUNNING_TEXT
        // «Уже» — только пока запись идёт и приём открыт: после «Стоп» в шторке просто цифра.
        val prefix = if (!RecordingLink.recordingClosed) "на сервере уже" else "на сервере"
        return prefix + onServerText(accepted).removePrefix("на сервере")
    }

    /** Меняет текст постоянного уведомления, не трогая состояние записи. */
    private fun updateNotice(text: String) {
        // До startForeground служебное уведомление не наше: NotificationManager.show() на Android 13+
        // отказывает (ForegroundServiceDidNotStartInTimeException убивает службу), а на старых —
        // просто молчит. Поэтому только после старта в foreground.
        if (!foreground) return
        // «Микрофон занят звонком» важнее цифры: пока запись не вернула фокус, цифру не ставим.
        if (noticeLocked && text != LOST_TEXT) return
        try {
            val nm = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
            val notification = Notification.Builder(this, CHANNEL_ID)
                .setContentTitle(getString(R.string.recording_title))
                .setContentText(text)
                .setSmallIcon(R.drawable.ic_launcher)
                .setOngoing(true)
                // Кнопки те же, что в постоянной шторке: иначе очередное обновление молча стёрло бы
                // «Стоп» и «Паузу», а телефона в кармане не достать, чтобы остановить запись.
                .setContentIntent(openIntent())
                .addAction(Notification.Action.Builder(null, getString(if (paused) R.string.resume else R.string.pause_label), pauseIntent()).build())
                .addAction(Notification.Action.Builder(null, getString(R.string.stop), stopIntent()).build())
                .build()
            nm.notify(NOTIF_ID, notification)
        } catch (e: Exception) {
            Log.w(TAG, "notice update failed: " + e.message)
        }
    }

    private fun openIntent(): PendingIntent = PendingIntent.getActivity(
        this, 0, Intent(this, MainActivity::class.java),
        PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT
    )

    private fun stopIntent(): PendingIntent = PendingIntent.getService(
        this, 1, Intent(this, RecordingService::class.java).setAction(ACTION_STOP),
        PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT
    )

    private fun pauseIntent(): PendingIntent = PendingIntent.getService(
        this, 2, Intent(this, RecordingService::class.java).setAction(
            if (paused) ACTION_RESUME else ACTION_PAUSE
        ),
        PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT
    )

    override fun onDestroy() {
        isAlive = false
        // Службу могли погасить и мимо «Стоп» (койка/система/откат): остаток звука получает
        // те же две минуты, что и при «Стоп», иначе последний разговор терялся молча.
        // Ждём в отдельном потоке, чтобы не держать главный поток дольше таймаута сервиса.
        // Ссылку берём до stopRecording: поток догона к концу цикла пишет в поле null.
        val drain = syncThread
        // Повторный stopRecording ничего не повторяет: второго «saved» экран не получит,
        // а разговор, уже уехавший на сервер, не закрывается вторым «finish».
        val already = syncClosed
        runCatching { stopRecording() }
        // Ждём и правда досылаем: без этого потока догон оставался единственным, и когда
        // тот получал InterruptedException/выходил, хвост в 120 с никто не забирал.
        // Приём уже закрыт (syncClosed) — второй finish не нужен, ждать нечего.
        if (drain != null && !already) {
            val path = RecordingLink.currentPath
            val api = apiBase()
            Thread {
                // Последний шанс: проход по уже закрытому файлу — до самого конца.
                if (api != null && path.isNotEmpty() && !syncClosed) {
                    runCatching { syncPass(path) }
                }
                val closed = awaitSyncClosed(STOP_GRACE_MS)
                Log.i(TAG, if (closed) "перед гибелью службы остаток дослан" else "остаток не дослан — файл на телефоне")
            }.start()
        }
        abandonFocus()
        super.onDestroy()
    }

    /// Досылает ЗАПИСИ, ОСТАВШИЕСЯ С ПРОШЛЫХ ЗАПУСКОВ: прежний экран умел догонять только
    /// последнюю, и ранние разговоры лежали на телефоне вечно. Свежие сначала — их реже
    /// успевают повторить, а старые никуда не денутся.
    private fun syncBacklog() {
        // Недосланных больше нет — обход закончен и второй раз по каталогу не ходим.
        if (backlogFiles().all { backlogTried.contains(it.absolutePath) }) { backlogDone = true; return }
        for (file in backlogFiles()) {
            val path = file.absolutePath
            if (backlogTried.contains(path)) continue
            try {
                if (syncBacklogFile(path)) {
                    backlogTried.add(path)
                    markBacklogDone(path)
                }
            } catch (e: Exception) {
                // Сеть пропала — файл останется на телефоне и поедет в следующий раз.
                Log.i(TAG, "догон старой записи: " + e.message)
            }
            // Один файл за проход: при недоступной сети обход не должен занимать всё время,
            // которое нужно текущей записи. Остальное уедет в следующих проходах.
            return
        }
    }

    /// Отметка рядом с файлом: эта запись уже целиком на сервере.
    ///
    /// Зачем на диске, а не в памяти: службу пересоздают на каждый «Слушаю/Стоп», и без метки
    /// уже доставленный разговор уезжал бы заново при каждом следующем запуске.
    private fun markBacklogDone(path: String) {
        try {
            File(path + BACKLOG_MARK).createNewFile()
        } catch (e: Exception) {
            Log.i(TAG, "отметка о досылке не легла: " + e.message)
        }
    }

    /// Досылалась ли эта запись раньше (отметка лежит рядом с файлом).
    private fun backlogDelivered(path: String): Boolean = File(path + BACKLOG_MARK).exists()

    /// Файлы прошлых записей: свежие сверху, текущая запись исключена.
    private fun backlogFiles(): List<File> {
        val dir = RecordingPaths.sessionDir(this)
        val files = dir.listFiles() ?: return emptyList()
        val current = currentFile?.absolutePath
        return files.filter {
            it.isFile && it.name.endsWith(".wav") && it.length() > 44 &&
                it.absolutePath != current && !backlogDelivered(it.absolutePath)
        }
            .sortedByDescending { it.lastModified() }
    }

    /// Досылает один старый файл целиком и закрывает приём: это законченная запись.
    private fun syncBacklogFile(path: String): Boolean {
        val api = apiBase() ?: return false
        val source = File(path)
        var size = source.length()
        if (size <= 0L) return true
        val session = openSession(api) ?: run {
            val probe = postJson(api + "/api/v1/sessions/open", "{}")
            CrashLog.step(applicationContext,
                "догон архива: сессия не открылась, ответ " + probe.code +
                    (if (probe.code == 401) " (нет ключа устройства)" else ""))
            return false
        }
        val started = postJson(api + "/api/v1/sessions/" + session + "/audio/start", "{}")
        // 409 — сессию уже закрыли: в неё не дописать, но звук этого файла не доставлен.
        // Повторять его каждый проход незачем, а «досланным» он не считается.
        if (started.code != 200) {
            // Архивная запись: без кода «не отправилось» неотличимо от «сервер не принимает».
            CrashLog.step(applicationContext,
                "догон архива: приём не открылся, ответ " + started.code + " — " + started.body.take(120))
        }
        if (started.code == 409) return false
        if (started.code in 400..499) return true
        if (started.code != 200) return false
        var offset = JSONObject(started.body).optLong("offset", 0L)
        val header = if (size >= WAV_HEADER_BYTES) WAV_HEADER_BYTES else 0L
        while (offset + header < size) {
            val chunk = readRange(source, header + offset, SYNC_CHUNK_BYTES)
            if (chunk.isEmpty()) break
            val body = JSONObject()
                .put("pcm_base64", android.util.Base64.encodeToString(chunk, android.util.Base64.NO_WRAP))
                .put("offset", offset)
                .toString()
            var sent = postJson(api + "/api/v1/sessions/" + session + "/audio/append", body)
            // Сбой связи или сервера — один повтор того же куска: без него мигание сети
            // оставляло дыру в архивной записи, а повтор с тем же смещением серверу безопасен.
            if (sent.code <= 0 || sent.code >= 500) {
                sent = postJson(api + "/api/v1/sessions/" + session + "/audio/append", body)
            }
            // Отказ сервера виден в журнале: без кода «не приняли» не отличить от «не отправили».
            if (sent.code != 200) {
                CrashLog.step(applicationContext,
                    "догон: кусок отклонён, ответ " + sent.code +
                        ", отправлено " + offset + " из " + (size - header) + " байт")
            }
            if (sent.code == 409) return false
            if (sent.code in 400..499) return true
            if (sent.code != 200) return false
            offset = JSONObject(sent.body).optLong("received", offset + chunk.size)
            size = source.length()
        }
        if (offset + header < size) return false
        // Архив дошёл целиком — это и есть ответ на «звук ушёл или нет».
        CrashLog.step(applicationContext,
            "отправка архива: всё отправлено, " + (size - header) + " байт")
        val finished = postJson(api + "/api/v1/sessions/" + session + "/audio/finish", "{}")
        if (finished.code != 200 && finished.code != 409) {
            // Сервер не подтвердил закрытие — считаем, что звук не доставлен, и повторим позже.
            Log.i(TAG, "старая запись: приём не закрыт, код " + finished.code)
            return false
        }
        RecordingChannel.emitServerAccepted(session)
        Log.i(TAG, "старая запись дослана: " + path)
        return true
    }

    /// Поднимает догон звука, если он уже не идёт.
    ///
    /// Почему в службе, а не на экране: события экрану в фоне не доставляются, а служба
    /// с записью живёт и в кармане. Пока экран горел, догон шёл по его тику; стоило погасить
    /// — и 22-минутный разговор уехал на сервер только в первых 1:47.
    private fun startSync() {
        syncWanted = true
        RecordingLink.currentPath = currentFile?.absolutePath ?: ""
        val previous = syncThread
        // Прежний поток мог уже пройти цикл и как раз выходит: не дожидаясь, мы завели бы
        // второй догон, и оба писали бы в syncOffset. Ждём его выхода, не дольше секунды.
        if (previous != null && previous.isAlive) {
            if (previous !== Thread.currentThread()) runCatching { previous.join(1_000) }
        }
        if (syncThread?.isAlive == true) return
        syncThread = Thread { syncLoop() }.also { it.start() }
    }

    /// Крутится, пока идёт запись: досылает всё, чего на сервере ещё нет.
    ///
    /// Пауза — не «спать», а «ждать»: «Стоп» будит поток сразу, и последний проход успевает
    /// закрыть приём до того, как служба уйдёт. Двадцать секунд ожидания здесь были бы
    /// двадцатью секундами, в которые звук последней минуты никого не ждёт.
    private fun syncLoop() {
        while (syncWanted) {
            // «Всё на сервере» — только про сессию ЭТОЙ записи: id в RecordingLink переживает
            // падение процесса, и чужая принятая сессия закрыла бы догон новой записи сразу.
            val current = syncSession
            if (current != null && current.isNotEmpty() && (current == lastAccepted || RecordingLink.accepted(current))) {
                syncClosed = true
                break
            }
            val file = currentFile
            val path = file?.absolutePath ?: ""
            if (path.isNotEmpty() && !syncClosed) {
                try {
                    syncPass(path)
                } catch (e: Exception) {
                    // Сеть пропала или сервер не ответил — не беда: сохранили offset, повторим.
                    Log.i(TAG, "догон звука: " + e.message)
                }
            }
            // Старые записи — только когда текущая дослана до конца: пока идёт разговор,
            // слот догона принадлежит ему, а не архиву. И только когда приём УЖЕ открыт:
            // иначе архив занимал бы слот первого прохода, и текущий разговор каждые 20 секунд
            // начинал бы догон заново — по старой записи на проход.
            if (!backlogDone && !RecordingLink.recordingClosed && syncClosed && syncOffset > 0L) {
                RecordingLink.currentPath = currentFile?.absolutePath ?: ""
                try { syncBacklog() } catch (e: Exception) { Log.i(TAG, "догон старых записей: " + e.message) }
            }
            // Свежая цифра в шторке — до проверки «Стоп»: после последнего прохода она тоже важна.
            if (RecordingLink.offset != shownOffset) {
                shownOffset = RecordingLink.offset
                noticeLocked = voiceLost
                runCatching { updateNotice(serverText()) }
            }
            // «Стоп» нажат и файл дописан: последний проход обязан унести остаток и закрыть приём.
            if (RecordingLink.recordingClosed) {
                if (!syncClosed && path.isNotEmpty()) {
                    try {
                        syncPass(path)
                    } catch (e: Exception) {
                        Log.i(TAG, "последний догон после «Стоп»: " + e.message)
                    }
                }
                // Проход мог не дойти (сеть, 5xx): раз приём не закрыт, не выходим — иначе хвост
                // разговора остался бы на телефоне. Крутимся, пока finishAndStop (до двух минут)
                // не погасит службу; паузы те же 20 с, что и при записи.
                if (!syncClosed) {
                    synchronized(syncLock) {
                        if (syncWake) { syncWake = false } else {
                            try { (syncLock as Object).wait(SYNC_EVERY_MS) } catch (e: InterruptedException) { }
                        }
                    }
                    continue
                }
                break
            }
            synchronized(syncLock) {
                // Пока шёл проход, «Стоп» мог уже разбудить поток — лишней паузы не будет.
                if (syncWake) { syncWake = false } else {
                    try { (syncLock as Object).wait(SYNC_EVERY_MS) } catch (e: InterruptedException) { }
                }
            }
        }
        syncThread = null
    }

    /// Замок одного прохода: цикл догона и «последний шанс» перед гибелью службы могут
    /// совпасть по времени, а два прохода делят syncOffset и перепутали бы куски.
    private val passLock = Object()

    /// Один проход: открыть приём и выслать всё, чего сервер ещё не имеет.
    private fun syncPass(path: String) {
        synchronized(passLock) { passOnce(path) }
    }

    /// Сам проход без замка: он и так вызывается только из syncPass.
    private fun passOnce(path: String) {
        RecordingLink.currentPath = path
        RecordingLink.session = syncSession ?: ""
        RecordingLink.offset = syncOffset
        val api = apiBase() ?: run {
            CrashLog.step(applicationContext, "догон: адрес сервера не задан — отправлять некуда")
            return
        }
        CrashLog.step(applicationContext, "догон: адрес сервера " + api)
        val session = syncSession ?: openSession(api)?.also {
            syncSession = it
            CrashLog.step(applicationContext, "догон: сессия открыта " + it)
        } ?: run {
            // Код ответа здесь важнее слова: 401 — нет ключа, 404 — не тот путь,
            // 0 — сети нет. Без него все три случая выглядели одинаково.
            val probe = postJson(api + "/api/v1/sessions/open", "{}")
            CrashLog.step(applicationContext,
                "догон: сессия не открылась, ответ " + probe.code +
                    (if (probe.code == 401) " (нет ключа устройства)" else "") +
                    (if (probe.code == 404) " (не тот адрес сервера)" else "") +
                    (if (probe.code == 0) " (сеть не отвечает)" else ""))
            return
        }
        // Только про ЭТУ сессию: принятая в прошлом сессия — не повод бросить догон новой записи.
        if (session == lastAccepted || RecordingLink.accepted(session)) { syncClosed = true; return }
        if (syncOffset <= 0L) {
            val started = postJson(api + "/api/v1/sessions/" + session + "/audio/start", "{}")
            if (started.code == 409) {
                // Сессию уже закрыли разбором: тот же файл второй раз не возим.
                syncClosed = true
                notifyAccepted(session)
                return
            }
            if (started.code != 200) {
                // Приём не открылся: сессия есть, а звук слать некуда. Без кода это молчание.
                CrashLog.step(applicationContext,
                    "догон: приём не открылся, ответ " + started.code + " — " + started.body.take(120))
                return
            }
            syncOffset = JSONObject(started.body).optLong("offset", 0L)
        }
        val source = File(path)
        if (!source.exists()) return
        // Длина файла снимается ДО цикла и обновляется после каждого куска. На сервере хранится
        // звук, а в файле ещё 44 байта WAV-заголовка: источник — только данные после него.
        var size = source.length()
        val header = if (size >= WAV_HEADER_BYTES) WAV_HEADER_BYTES else 0L
        var done = header + syncOffset
        // Пока идёт запись, догоняем до текущего конца файла; после «Стоп» — до самого конца,
        // иначе последние куски остались бы на телефоне (тем самым «1:47»).
        while (done < size && !syncClosed) {
            val start = syncOffset
            // Смещение на сервере — без заголовка; в файле тот же звук сдвинут на его длину.
            val chunk = readRange(source, header + start, SYNC_CHUNK_BYTES)
            if (chunk.isEmpty()) break
            val body = JSONObject()
                .put("pcm_base64", android.util.Base64.encodeToString(chunk, android.util.Base64.NO_WRAP))
                .put("offset", start)
                .toString()
            var sent = postJson(api + "/api/v1/sessions/" + session + "/audio/append", body)
            if (sent.code <= 0 || sent.code >= 500) {
                // Связь моргнула или сервер ответил сбоем: один повтор ТОГО ЖЕ куска. Раньше
                // здесь был молчаливый выход из прохода, и при мигающей сети кусок пропускался
                // вовсе — указатель уходил вперёд, а на сервере оставалась дыра.
                sent = postJson(api + "/api/v1/sessions/" + session + "/audio/append", body)
            }
            if (sent.code == 409 && JSONObject(sent.body).optString("error") == "already_finished") {
                syncClosed = true
                notifyAccepted(session)
                return
            }
            if (sent.code <= 0 || sent.code >= 500) {
                // Связи нет совсем: указатель оставляем на месте, следующий проход повторит
                // ровно этот кусок. Продолжать проход вхолостую нечего.
                return
            }
            if (sent.code != 200) {
                // Отказ сервера с причиной (413 неверной длины, 400 негодный кусок, 507 место).
                // Повторять тот же кусок бессмысленно, но и молчать нельзя: причина видна в шторке.
                Log.w(TAG, "кусок не принят, код " + sent.code + " — " + sent.body.take(200))
                CrashLog.step(applicationContext,
                    "догон: кусок не принят, ответ " + sent.code + " — " + sent.body.take(120))
                return
            }
            // received — это объём звука на сервере; для (теле)видимой цифры и для экрана
            // к нему нужен 44-байтный WAV-заголовок, который лежит в нашем файле. Иначе
            // «received» отставал бы от файла ровно на заголовок, и приём закрылся бы неполным.
            val received = if (sent.body.contains(RECEIVED_JSON)) {
                JSONObject(sent.body).optLong("received", start) + WAV_HEADER_BYTES
            } else {
                // Старая форма ответа без received: смещение = сколько отправлено, плюс заголовок.
                start + chunk.size
            }
            syncOffset = received
            RecordingLink.offset = received
            // Успех раньше не оставлял следа: отказ писался в журнал, а приём — нет. Из-за
            // этого «догон: сессия открыта» была последней строкой, и казалось, что звук
            // никуда не едет. Пишем редко: раз в десять кусков хватает, чтобы видеть поток.
            sentChunks++
            if (sentChunks % 10 == 1) {
                CrashLog.step(applicationContext,
                    "отправка: принято " + chunk.size + " байт, на сервере " + received)
            }
            done = received
            size = source.length()
        }
        // Закрываем приём только по «Стоп»: до этого файл ещё растёт, и закрытая сессия
        // потеряла бы весь звук после первого же прохода догона.
        // size — это длина файла, снятая ПОСЛЕ последнего успешного append (и перечитанная в цикле),
        // а source.length() — перепроверка прямо сейчас: файл уже закрыт, между этими двумя
        // замерами он не вырастает, а пока растёт (запись идёт) — флаг ещё false.
        if (RecordingLink.recordingClosed && done >= size && size > header && source.length() == size) {
            val finished = postJson(api + "/api/v1/sessions/" + session + "/audio/finish", "{}")
            // Только 200 — или 409, когда сервер уже сам закрыл этот приём (разбор его закрыл):
            // в обоих случаях звук на месте. 5xx — проход повторится, а не «всё готово».
            if (finished.code == 200 || finished.code == 409) {
                syncClosed = true
                notifyAccepted(session)
            } else {
                Log.i(TAG, "приём не закрыт, код " + finished.code + " — повторим")
            }
        }
    }

    private fun readRange(source: File, start: Long, limit: Int): ByteArray {
        java.io.RandomAccessFile(source, "r").use { handle ->
            handle.seek(start)
            val length = minOf(limit.toLong(), handle.length() - start).toInt()
            if (length <= 0) return ByteArray(0)
            val out = ByteArray(length)
            handle.readFully(out)
            return out
        }
    }

    /// Открывает сессию разговора (или берёт уже открытую экраном).
    private fun openSession(api: String): String? {
        val reply = postJson(api + "/api/v1/sessions/open", "{}")
        return if (reply.code == 200) JSONObject(reply.body).optString("session_id").ifEmpty { null } else null
    }

    /// Ответ сервера. code = 0 — ответа не было вовсе (нет сети, таймаут): это не отказ сервера,
    /// и повторять такой кусок безопасно и нужно.
    private data class Reply(val code: Int, val body: String)

    /// Мелкий POST формы JSON: тянуть сюда HTTP-клиент ради двух вызовов незачем.
    ///
    /// Исключение сети наружу не выходит: code = 0. Раньше обрыв связи вылетал исключением
    /// сквозь проход догона, и вызывающий не мог отличить «сервер отказал» от «ответа не было».
    /**
     * Хосты с самоподписанным сертификатом.
     *
     * Внешний сервер стенда отдаёт самоподписанный сертификат: обычный клиент обрывает
     * соединение ещё на рукопожатии (verify=18). Браузер спрашивает «всё равно перейти»,
     * а приложение так не умеет и молча получало «ответ 0, сети нет».
     * Доверяем ТОЛЬКО этим хостам; о любом другом сертификате — обычный отказ.
     */
    private val selfSignedHosts = setOf("188.226.71.169")

    private fun trustSelfSigned(connection: HttpURLConnection) {
        val host = connection.url?.host ?: return
        if (host !in selfSignedHosts) return
        val certs = arrayOfNulls<java.security.cert.X509Certificate>(1)
        val trustAll = object : javax.net.ssl.X509TrustManager {
            override fun checkClientTrusted(chain: Array<java.security.cert.X509Certificate>?, authType: String?) = Unit
            override fun checkServerTrusted(chain: Array<java.security.cert.X509Certificate>?, authType: String?) {
                if (chain != null && chain.isNotEmpty()) certs[0] = chain[0]
            }
            override fun getAcceptedIssuers() = emptyArray<java.security.cert.X509Certificate>()
        }
        val context = javax.net.ssl.SSLContext.getInstance("TLS")
        context.init(null, arrayOf<javax.net.ssl.TrustManager>(trustAll), null)
        val https = connection as? javax.net.ssl.HttpsURLConnection ?: return
        https.sslSocketFactory = context.socketFactory
        https.setHostnameVerifier { _, _ -> true }
    }

    private fun postJson(url: String, body: String): Reply {
        return try {
            val connection = URL(url).openConnection() as HttpURLConnection
            trustSelfSigned(connection)
            try {
                connection.requestMethod = "POST"
                connection.connectTimeout = 15_000
                connection.readTimeout = 60_000
                val key = deviceKey()
                if (key.isNotEmpty()) connection.setRequestProperty("Authorization", "Bearer " + key)
                connection.setRequestProperty("Content-Type", "application/json")
                connection.doOutput = true
                connection.outputStream.use { it.write(body.toByteArray(Charsets.UTF_8)) }
                val code = connection.responseCode
                val stream = if (code in 200..299) connection.inputStream else connection.errorStream
                Reply(code, stream?.bufferedReader()?.use { it.readText() } ?: "")
            } finally {
                connection.disconnect()
            }
        } catch (e: Exception) {
            // Сеть недоступна или сервер молчит. Это не отказ сервера: кусок не принят и повторится.
            Log.i(TAG, "сервер не ответил: " + e.message)
            Reply(0, "")
        }
    }

    private fun apiBase(): String? = RecordingChannel.apiBase(this)

    private fun deviceKey(): String = RecordingChannel.deviceKey(this)

    private fun notifyAccepted(session: String) {
        lastAccepted = session
        RecordingLink.rememberAccepted(session)
        RecordingChannel.emitServerAccepted(session)
    }

    /// Останавливает службу так, что остаток звука успевает уехать.
    ///
    /// Просто stopService убивал поток догона в середине: последние минуты разговора оставались
    /// на телефоне, а сервер показывал запись, оборванную на первом же обрыве. Поэтому порядок
    /// такой: отметить «запись окончена», разбудить догон и дать ему до двух минут на остаток.
    ///
    /// Безопасен на любой вход: служба уже мертва или не писала — ничего; «Стоп» дважды (из Dart
    /// и из шторки) — один ждущий поток на поколение (stopTicket); новую запись за время ожидания
    /// не гасим — stopSelf(startId) не трогает службу, которую уже перезапустили.
    private fun finishAndStop() {
        val ticket = ++stopTicket
        // Ссылку на поток берём ДО ожидания: syncLoop в конце пишет syncThread = null,
        // и по полю экземпляра «он уже завершился?» всегда было бы правдой — уведомление
        // висело бы до таймаута, а поток догона мог не досказать последние куски.
        val drain = syncThread
        runCatching { stopRecording() }
        // Ждём отдельным потоком, чтобы не держать главный: служба завершится сама, когда время выйдет.
        Thread {
            // Догон мог ещё не родиться (мало времени с «Слушаю»): заводим его — он сам увидит
            // записьClosed, сделает последний проход и выйдет; потоков не множит (startSync).
            if (drain == null) startSync()
            val closed = awaitSyncClosed(STOP_GRACE_MS)
            Log.i(TAG, if (closed) "перед остановкой остаток дослан" else "остаток не дослан — файл на телефоне")
            // Пока шло ожидание, человек мог начать новую запись: её не гасим.
            if (ticket == stopTicket) stopSelf(lastStartId)
        }.start()
    }

    companion object {
        /** Идёт ли запись прямо сейчас. Догон нужен только вместе с ней. */
        @Volatile
        var isRunning: Boolean = false
    /** Правда о паузе для экрана: после перезапуска объекта канала поле "state" врёт. */
    var isPausedNow: Boolean = false
            private set
        /** Служба создана и ещё не разрушена (даже если запись уже остановлена). */
        @Volatile
        var isAlive: Boolean = false
            internal set

        private const val TAG = "RecordingService"
        private const val CHANNEL_ID = "voice_record"
        private const val NOTIF_ID = 42
        private const val SAMPLE_RATE = 16_000
        /** ~200 мс при 16 кГц моно 16 бит: частота индикатора, а не запись. */
        // 100 мс при 16 кГц, 16 бит, моно.
        private const val AUDIO_CHUNK_BYTES = 3200
        private const val LEVEL_WINDOW_BYTES = 6400
        /** Пик ниже этого — не шум комнаты, а нули: микрофон не отдаёт звук вовсе. */
        private const val SILENCE_PEAK = 16
        /** Сколько окон (по 200 мс) цифровой тишины подряд — повод сказать человеку. */
        private const val SILENT_WINDOWS_WARN = 10
        /** ~2 с при 16 кГц моно 16 бит: как часто переписываем длину в заголовке WAV. */
        private const val HEADER_REFRESH_BYTES = 64000
        // Человеку важно знать, что микрофон отобрали: иначе он уверен, что собеседник записан.
        const val LOST_TEXT = "Микрофон занят звонком или другим приложением — звук может не записываться."
        const val RUNNING_TEXT = "Идёт запись"
        const val ACTION_STOP = "ru.vernadsky.vvoice.STOP"
        const val ACTION_PAUSE = "ru.vernadsky.vvoice.PAUSE"
        const val ACTION_RESUME = "ru.vernadsky.vvoice.RESUME"
        const val ACTION_SYNC = "ru.vernadsky.vvoice.SYNC"
        /** Как часто догоняем по ходу записи. Раз в 20 с звук копится максимум ~640 КБ. */
        private const val SYNC_EVERY_MS = 20_000L
        /** Сколько ждём догон после «Стоп», прежде чем погасить службу. */
        private const val STOP_GRACE_MS = 120_000L
        /** Размер куска для отправки: 4 секунды звука. При обрыве теряется не больше. */
        private const val SYNC_CHUNK_BYTES = 128 * 1024
        /** Расширение отметки «эта запись уже на сервере» рядом с файлом записи. */
        private const val BACKLOG_MARK = ".sent"
        /** Заголовок WAV: 44 байта, которые есть в нашем файле, но не считаются звуком на сервере. */
        private const val WAV_HEADER_BYTES = 44L
        /** Ключ ответа сервера «сколько звука принято»: без него используем «сколько отправлено». */
        private const val RECEIVED_JSON = "\"received\""
    }

    /**
     * RMS куска PCM16 в диапазоне 0..1 — «сколько звука», без зависимости от модели телефона.
     *
     * Считаем по байтам: 16-битные сэмплы, младший байт первым (AudioRecord по умолчанию little-endian).
     */
    private fun rmsOf(buf: ByteArray, length: Int): Float {
        if (length < 2) return 0f
        var sum = 0.0
        var i = 0
        while (i + 1 < length) {
            // Знаковое 16-битное значение собирается из двух байт через Short, а не Int:
            // младший байт больше 0x7F давал положительное число вместо отрицательного,
            // и уровень звука врал на громких сэмплах.
            val sample = ((buf[i + 1].toInt() shl 8) or (buf[i].toInt() and 0xFF)).toShort().toInt()
            sum += sample.toDouble() * sample
            i += 2
        }
        val rms = kotlin.math.sqrt(sum / (length / 2))
        return (rms / 32768.0).toFloat().coerceIn(0f, 1f)
    }

}
