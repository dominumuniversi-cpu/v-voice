package ru.vernadsky.vvoice

import android.Manifest
import android.content.Context
import android.content.pm.PackageManager
import androidx.core.content.ContextCompat

/** Проверка runtime-разрешений до старта сервиса: без микрофона запись бессмысленна. */
object RecordingPermissions {
    fun hasMicrophone(context: Context): Boolean =
        ContextCompat.checkSelfPermission(context, Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED

    /// Есть ли на устройстве вход для записи звука.
    ///
    /// Зачем до старта службы: на устройстве без микрофона (часть планшетов, эмулятор без
    /// входа) AudioRecord не создаётся вовсе, и человек видел «Готовлю…» вместо объяснения.
    /// Разрешение выдано — ещё не значит, что микрофон есть.
    fun microphoneAvailable(context: Context): Boolean {
        val manager = context.getSystemService(Context.AUDIO_SERVICE) as? android.media.AudioManager ?: return true
        return try {
            manager.getDevices(android.media.AudioManager.GET_DEVICES_INPUTS).any {
                it.type == android.media.AudioDeviceInfo.TYPE_BUILTIN_MIC ||
                    it.type == android.media.AudioDeviceInfo.TYPE_WIRED_HEADSET ||
                    it.type == android.media.AudioDeviceInfo.TYPE_BLUETOOTH_SCO ||
                    it.type == android.media.AudioDeviceInfo.TYPE_USB_DEVICE ||
                    it.type == android.media.AudioDeviceInfo.TYPE_USB_HEADSET
            }
        } catch (e: Exception) {
            // Не смогли узнать — не мешаем записи: пусть решает сам AudioRecord.
            true
        }
    }
}
