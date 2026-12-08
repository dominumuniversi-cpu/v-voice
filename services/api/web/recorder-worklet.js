// Звук с микрофона ровными блоками — через AudioWorklet, а не ScriptProcessor.
//
// Почему ушли со ScriptProcessorNode: он собран на главном потоке, и когда вкладка уходит в
// фон или телефон экономит питание, браузер молча перестаёт его вызывать. Так и появилось
// «Звук не идёт: браузер перестал отдавать микрофон (06:23 из 06:26)» — звук пропадал, а часы
// на экране шли. MDN помечает ScriptProcessorNode как устаревший именно из-за этого.
// Здесь обработчик живёт в аудиопотоке: он не ждёт главного потока, а его паузы заметны.
class RecorderProcessor extends AudioWorkletProcessor {
  constructor(options) {
    super();
    const opts = (options && options.processorOptions) || {};
    // Сколько отсчётов складывать перед отправкой (по умолчанию 4096 — как было у ScriptProcessor).
    this.size = Math.max(128, opts.frameSize || 4096);
    this.buf = new Float32Array(this.size);
    this.at = 0;
  }
  process(inputs, outputs) {
    const input = inputs[0];
    const ch = input && input[0];
    // Аудио-время процессора (секунды от старта графа). Едет ТОЛЬКО когда граф реально
    // считает звук: оно и есть линейка «граф жив». Настенное время на главном потоке —
    // линейка «должно быть». Расхождение между ними — признак «звук не идёт».
    const t = currentFrame / sampleRate;
    // Тишина без входа: микрофон молчит, но аудиопоток жив. Отдаём «нет звука» — страница
    // по нему считает простой и не ждёт молча.
    if (!ch || !ch.length) {
      this.port.postMessage({ empty: blockSize || 128, t });
      return true;
    }
    let i = 0;
    while (i < ch.length) {
      const take = Math.min(this.size - this.at, ch.length - i);
      this.buf.set(ch.subarray(i, i + take), this.at);
      this.at += take;
      i += take;
      if (this.at >= this.size) {
        // Копия буфера: следующий блок запишет поверх, а сообщение — асинхронное.
        this.port.postMessage({ pcm: this.buf.slice(0), t });
        this.at = 0;
      }
    }
    return true;
  }
}
registerProcessor('vv-recorder', RecorderProcessor);
