// Controls the microphone. Reports chunks of audio through onChunk and changes
// of state through onState: idle, starting, recording, paused or interrupted.

// iPhones stop the microphone for calls, Siri, the lock screen and other apps,
// and do not always say so. No audio for this long means that it has stopped.
const SILENT_MS = 3000;
// A browser fault can drop samples without stopping. Compare with the clock.
const LOSS_WINDOW_MS = 15000;
const LOSS_LIMIT = 0.04;

export class Recorder {
  state = "idle";
  sampleRate = 0;

  constructor({ onChunk, onState, onLevel, onLoss }) {
    Object.assign(this, { onChunk, onState, onLevel, onLoss });
    this.requests = new Map();
    this.nextRequest = 0;
    document.addEventListener("visibilitychange", () => {
      if (this.state !== "recording" && this.state !== "interrupted") return;
      // The page may be frozen at any moment once hidden, so save what there is.
      if (document.hidden) this.#ask(true, true);
      else this.#check();
    });
  }

  async start() {
    this.#set("starting");
    try {
      await this.#openMicrophone();
      // The context comes after the microphone, so that it takes the phone's real rate.
      this.context = new AudioContext();
      this.sampleRate = this.context.sampleRate;
      await this.context.audioWorklet.addModule("worklet.js");
      this.node = new AudioWorkletNode(this.context, "capture", {
        channelCount: 1, channelCountMode: "explicit",
      });
      this.node.port.onmessage = ({ data }) => this.#receive(data);
      this.node.connect(this.context.destination); // It outputs silence, but must be connected.
      await this.#connect();
    } catch (error) {
      await this.#close();
      this.#set("idle");
      throw error;
    }
    this.timer = setInterval(() => this.#check(), 1000);
    this.#set("recording");
  }

  async pause() {
    this.#set("paused");
    await this.#ask(false);
    // Turning the microphone off, not just ignoring it, clears the phone's own indicator.
    this.#closeMicrophone();
  }

  async resume() {
    await this.#recover();
  }

  async stop() {
    clearInterval(this.timer);
    await this.#ask(false);
    await this.#close();
    this.#set("idle");
  }

  #set(state) {
    this.state = state;
    this.onState(state);
  }

  async #openMicrophone() {
    this.#closeMicrophone();
    this.stream = await navigator.mediaDevices.getUserMedia({
      // Call processing is tuned for one nearby voice and removes the others.
      audio: {
        channelCount: 1, echoCancellation: false, noiseSuppression: false, autoGainControl: true,
      },
    });
  }

  #closeMicrophone() {
    this.source?.disconnect();
    this.stream?.getTracks().forEach((track) => track.stop());
    this.source = this.stream = null;
  }

  async #connect() {
    this.source = this.context.createMediaStreamSource(this.stream);
    this.source.connect(this.node);
    if (this.context.state !== "running") await withTimeout(this.context.resume(), 2000);
    this.#restartClock();
    if (!(await this.#ask(true))) throw new Error("The microphone did not start.");
  }

  async #close() {
    this.#closeMicrophone();
    await this.context?.close().catch(() => {});
    this.context = this.node = null;
  }

  #restartClock() {
    this.lastAudio = this.windowStart = Date.now();
    this.windowSamples = 0;
  }

  #check() {
    const track = this.stream?.getAudioTracks()[0];
    if (this.state === "recording") {
      const working = track?.readyState === "live" && !track.muted
        && Date.now() - this.lastAudio < SILENT_MS;
      if (working) return;
      this.#ask(false);
      this.onLevel(0);
      this.#set("interrupted");
    }
    if (this.state === "interrupted" && !document.hidden) this.#recover().catch(() => {});
  }

  async #recover() {
    if (this.recovering) return;
    this.recovering = true;
    try {
      await this.#openMicrophone();
      await this.#connect();
      if (this.state === "paused" || this.state === "interrupted") this.#set("recording");
    } finally {
      // It may have been stopped while the microphone was opening.
      if (this.state === "idle") this.#closeMicrophone();
      this.recovering = false;
    }
  }

  // Tells the audio thread whether to capture. Resolves once every sample up to
  // now has been handed over, or to false if the audio thread is not running.
  #ask(capturing, flush = false) {
    if (!this.node) return Promise.resolve(false);
    if (flush) this.node.port.postMessage({ capturing: false });
    const request = this.nextRequest++;
    this.node.port.postMessage({ capturing, request });
    return withTimeout(new Promise((resolve) => {
      this.requests.set(request, () => resolve(true));
    }), 1000);
  }

  #receive(message) {
    if (message.chunk) {
      const seconds = message.chunk.byteLength / 2 / this.sampleRate;
      this.onChunk(message.chunk, Math.round(Date.now() - seconds * 1000));
    } else if (message.level !== undefined) {
      this.lastAudio = Date.now();
      this.windowSamples += message.samples;
      if (this.state === "recording") this.onLevel(message.level);
      this.#checkLoss();
    } else {
      this.requests.get(message.answered)?.();
      this.requests.delete(message.answered);
    }
  }

  #checkLoss() {
    const elapsed = Date.now() - this.windowStart;
    if (elapsed < LOSS_WINDOW_MS) return;
    const missing = 1 - this.windowSamples / this.sampleRate / (elapsed / 1000);
    this.onLoss(missing > LOSS_LIMIT);
    this.windowStart = Date.now();
    this.windowSamples = 0;
  }
}

function withTimeout(promise, ms) {
  return Promise.race([promise, new Promise((resolve) => setTimeout(resolve, ms, false))]);
}
