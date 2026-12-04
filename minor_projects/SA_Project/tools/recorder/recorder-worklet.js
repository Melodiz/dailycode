// Mono input is mixed by the node. Its output stays silent to avoid feedback.
class SessionRecorder extends AudioWorkletProcessor {
  constructor() {
    super();
    this.active = false;
    this.buffer = new Float32Array(4096);
    this.used = 0;
    this.totalSamples = 0;
    this.port.onmessage = ({ data }) => {
      if (data === 'start') {
        this.used = 0;
        this.totalSamples = 0;
        this.active = true;
        this.port.postMessage({ type: 'started', sample_index: 0 });
      } else if (data === 'stop') {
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
    this.buffer = new Float32Array(4096);
    this.used = 0;
  }

  process(inputs) {
    const channel = inputs[0]?.[0];
    if (this.active && channel) {
      let offset = 0;
      while (offset < channel.length) {
        const length = Math.min(channel.length - offset, this.buffer.length - this.used);
        this.buffer.set(channel.subarray(offset, offset + length), this.used);
        offset += length;
        this.used += length;
        this.totalSamples += length;
        if (this.used === this.buffer.length) this.flush();
      }
    }
    return true;
  }
}

registerProcessor('session-recorder', SessionRecorder);
