// Runs on the browser's audio thread. Turns microphone input into chunks of
// 16-bit samples, so that a busy page cannot cause samples to be missed.

const CHUNK_SECONDS = 1; // Live words cannot appear sooner than this.
const LEVELS_PER_SECOND = 10;

class Capture extends AudioWorkletProcessor {
  constructor() {
    super();
    this.capturing = false;
    this.chunk = new Int16Array(CHUNK_SECONDS * sampleRate);
    this.filled = 0;
    this.peak = 0;
    this.sinceLevel = 0;
    this.port.onmessage = ({ data }) => {
      this.capturing = data.capturing;
      if (!data.capturing) this.send();
      this.port.postMessage({ answered: data.request });
    };
  }

  process([input]) {
    const samples = input[0];
    if (!this.capturing || !samples) return true;
    for (const sample of samples) {
      const limited = Math.max(-1, Math.min(1, sample));
      this.chunk[this.filled++] = Math.round(limited * 32767);
      this.peak = Math.max(this.peak, Math.abs(limited));
      if (this.filled === this.chunk.length) this.send();
    }
    this.sinceLevel += samples.length;
    if (this.sinceLevel >= sampleRate / LEVELS_PER_SECOND) {
      this.port.postMessage({ level: this.peak, samples: this.sinceLevel });
      this.peak = 0;
      this.sinceLevel = 0;
    }
    return true;
  }

  send() {
    if (this.filled === 0) return;
    const data = this.chunk.slice(0, this.filled).buffer;
    this.port.postMessage({ chunk: data }, [data]);
    this.filled = 0;
  }
}

registerProcessor("capture", Capture);
