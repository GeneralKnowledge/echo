// Sends stored chunks to the laptop, following docs/upload-interface.md. It
// reads only from storage, so it does not matter whether a chunk was recorded
// just now, before the Wi-Fi dropped, or before the page was reloaded.

import * as store from "./store.js";

const CHUNK_TIMEOUT_MS = 20_000;
const FINISH_TIMEOUT_MS = 180_000; // The laptop joins the whole recording first.
const CHECK_MS = 15_000;
const LONGEST_WAIT_MS = 15_000;

class Refused extends Error {
  constructor(status, code, message) {
    super(message);
    Object.assign(this, { status, code });
  }
}

export class Uploader {
  // connecting, connected, unreachable, unpaired or full
  connection = "connecting";

  constructor(getKey, onChange) {
    Object.assign(this, { getKey, onChange });
  }

  // Call when there may be something new to send.
  wake() {
    this.woken = true;
    this.wakeUp?.();
  }

  async run() {
    let wait = 1000;
    for (;;) {
      this.woken = false;
      try {
        const worked = this.getKey() ? await this.#step() : this.#set("unpaired");
        wait = 1000;
        if (!worked) await this.#sleep(CHECK_MS);
      } catch (error) {
        if (error.status === 401) this.#set("unpaired");
        else if (error.status === 507) this.#set("full");
        else this.#set("unreachable");
        // A new chunk every 2 seconds must not cut the wait short, so this ignores wake().
        await new Promise((resolve) => setTimeout(resolve, wait));
        wait = Math.min(wait * 2, LONGEST_WAIT_MS);
      }
    }
  }

  #set(connection) {
    if (this.connection !== connection) {
      this.connection = connection;
      this.onChange();
    }
  }

  #sleep(ms) {
    if (this.woken) return;
    return new Promise((resolve) => {
      this.wakeUp = resolve;
      setTimeout(resolve, ms);
    });
  }

  // Does one piece of work. Returns false when there is nothing left to do.
  async #step() {
    const waiting = (await store.list()).filter((r) => !r.saved && !r.problem);
    // The conversation happening now goes first, for the live transcript.
    const next = waiting.find((r) => !r.stopped && r.sent < r.chunks)
      ?? waiting.find((r) => r.stopped && r.chunks > 0);
    if (!next) {
      await this.#request("GET", "status");
      this.#set("connected");
      return false;
    }
    try {
      if (!next.recordingId) await this.#start(next);
      else if (next.sent < next.chunks) await this.#send(next);
      else await this.#finish(next);
    } catch (error) {
      if (!(await this.#handle(next, error))) throw error;
    }
    this.#set("connected");
    this.onChange();
    return true;
  }

  async #start(recording) {
    const { recording_id } = await this.#request("POST", "recordings", {
      json: {
        client_id: recording.clientId,
        started_at: recording.startedAt,
        sample_rate: recording.sampleRate,
        device: recording.device,
        workspace: recording.workspace,
      },
    });
    await store.update(recording.clientId, { recordingId: recording_id });
  }

  async #send(recording) {
    const chunk = await store.getChunk(recording.clientId, recording.sent);
    if (!chunk) {
      await store.update(recording.clientId, { problem: "Part of this recording is missing." });
      return;
    }
    const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", chunk.data));
    await this.#request("PUT", `recordings/${recording.recordingId}/chunks/${recording.sent}`, {
      body: chunk.data,
      headers: {
        "Echo-Start-Sample": chunk.startSample,
        "Echo-Captured-At": chunk.capturedAt,
        "Echo-SHA256": [...digest].map((b) => b.toString(16).padStart(2, "0")).join(""),
      },
    });
    await store.update(recording.clientId, { sent: recording.sent + 1 });
  }

  async #finish(recording) {
    const result = await this.#request("POST", `recordings/${recording.recordingId}/finish`, {
      json: { chunks: recording.chunks, samples: recording.samples },
      timeout: FINISH_TIMEOUT_MS,
    });
    if (result.state !== "saved") {
      await store.update(recording.clientId, { sent: result.missing[0][0] });
    } else if (result.samples === recording.samples) {
      await store.update(recording.clientId, { saved: true });
    } else {
      await store.update(recording.clientId, {
        problem: "The laptop saved this recording without all of its audio.",
      });
    }
  }

  // Returns true if the error was dealt with, or false to try again later.
  async #handle(recording, error) {
    if (error.code === "not_found") {
      await store.update(recording.clientId, { recordingId: null, sent: 0 });
    } else if (error.code === "already_saved") {
      // Someone ran "finish" on the laptop. Finishing here compares the lengths.
      await store.update(recording.clientId, { stopped: true, sent: recording.chunks });
      if (!recording.stopped) {
        await store.update(recording.clientId, {
          problem: "This recording was finished on the laptop while it was still going.",
        });
      }
    } else if (error.code && error.code !== "checksum_mismatch" && error.status < 500
        && error.status !== 401) {
      await store.update(recording.clientId, { problem: `The laptop refused it: ${error.message}` });
    } else {
      return false;
    }
    return true;
  }

  async #request(method, path, { json, body, headers = {}, timeout = CHUNK_TIMEOUT_MS } = {}) {
    if (json) {
      body = JSON.stringify(json);
      headers = { "Content-Type": "application/json" };
    }
    const response = await fetch(`v1/${path}`, {
      method, body,
      headers: { ...headers, Authorization: `Bearer ${this.getKey()}` },
      signal: AbortSignal.timeout(timeout),
    });
    const answer = await response.json();
    if (!response.ok) throw new Refused(response.status, answer.error, answer.message);
    return answer;
  }
}
