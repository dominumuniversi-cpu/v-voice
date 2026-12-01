package ru.vernadsky.vvoice

import android.content.Context

/// Версия установленного пакета — одна на всех.
///
/// Нужна, чтобы человек видел, какая сборка у него стоит: по дате скачивания
/// это неотличимо, а по номеру — видно сразу.
object AppInfo {

    /// "0.2.0 (2) от 2026-12-01 18:52" — номер, код и время установки файла.
    fun version(context: Context): String {
        val pm = context.packageManager
        val info = pm.getPackageInfo(context.packageName, 0)
        val code = if (android.os.Build.VERSION.SDK_INT >= 28) {
            info.longVersionCode.toInt()
        } else {
            @Suppress("DEPRECATION") info.versionCode
        }
        val built = java.text.SimpleDateFormat("yyyy-MM-dd HH:mm", java.util.Locale.US)
            .format(java.util.Date(info.lastUpdateTime))
        return info.versionName + " (" + code + ") от " + built
    }
}
