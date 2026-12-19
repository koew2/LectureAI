// The device's native rate can vary between devices and between two visits.
// Integrate each mono input sample over its share of a 16 kHz output frame.
class LectureMic extends AudioWorkletProcessor {
  constructor({ processorOptions: { rate } }) {
    super();
    this.rate = rate;
    this.block = new Int16Array(rate / 25);
    this.next = this.used = this.sum = 0;
  }

  process(inputs) {
    const data = inputs[0][0];
    if (!data) return true;
    for (let i = 0; i < data.length; i++) {
      let left = this.rate;
      while (left) {
        const weight = Math.min(left, sampleRate - this.used);
        this.used += weight;
        this.sum += data[i] * weight;
        left -= weight;
        if (this.used === sampleRate) {
          const value = Math.round(this.sum / sampleRate * 32768);
          this.block[this.next++] = Math.max(-32768, Math.min(32767, value));
          this.used = this.sum = 0;
          if (this.next === this.block.length) {
            this.port.postMessage(this.block, [this.block.buffer]);
            this.block = new Int16Array(this.rate / 25);
            this.next = 0;
          }
        }
      }
    }
    return true;
  }
}

registerProcessor("lecture-mic", LectureMic);
