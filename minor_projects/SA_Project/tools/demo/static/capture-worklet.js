// Low-latency raw PCM AudioWorkletProcessor (reuses tools/recorder/recorder-worklet.js pattern).
// Streams 1024-sample (~21.3 ms @ 48 kHz) mono Float32 frames with exact sample counters.
class CockpitCaptureProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this.active = false;
    this.chunkSize = 1024;
    this.buffer = new Float32Array(this.chunkSize);
    this.used = 0;
    this.totalSamples = 0;

    this.port.onmessage = ({ data }) => {
      if (data === 'start' || data?.type === 'start') {
        this.used = 0;
        this.totalSamples = 0;
        this.active = true;
        this.port.postMessage({ type: 'started', sample_index: 0 });
      } else if (data === 'stop' || data?.type === 'stop') {
        this.active = false;
        this.flush();
        this.port.postMessage({ type: 'stopped', total_samples: this.totalSamples });
      }
    };
  }

  flush() {
    if (!this.used) return;
    const block = this.buffer.subarray(0, this.used);
    this.port.postMessage(
      { type: 'block', samples: block, end_sample: this.totalSamples },
      [block.buffer],
    );
    this.buffer = new Float32Array(this.chunkSize);
    this.used = 0;
  }

  process(inputs) {
    const channel = inputs[0]?.[0];
    if (this.active && channel) {
      let offset = 0;
      while (offset < channel.length) {
        const len = Math.min(channel.length - offset, this.buffer.length - this.used);
        this.buffer.set(channel.subarray(offset, offset + len), this.used);
        offset += len;
        this.used += len;
        this.totalSamples += len;
        if (this.used === this.buffer.length) this.flush();
      }
    }
    return true;
  }
}

registerProcessor('cockpit-capture', CockpitCaptureProcessor);
