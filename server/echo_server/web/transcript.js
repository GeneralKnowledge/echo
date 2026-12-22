// Shows one transcript and keeps it up to date.

import { request } from "./api.js";

export function length(seconds) {
  const s = Math.floor(seconds);
  const two = (n) => String(n).padStart(2, "0");
  const hours = Math.floor(s / 3600);
  const minutes = Math.floor(s / 60) % 60;
  return hours ? `${hours}:${two(minutes)}:${two(s % 60)}` : `${minutes}:${two(s % 60)}`;
}

export class TranscriptView {
  recordingId = null;

  constructor(element) {
    this.note = document.createElement("p");
    this.note.className = "quiet";
    this.words = document.createElement("div");
    this.words.className = "words";
    this.unsettled = document.createElement("p");
    this.unsettled.className = "unsettled";
    element.replaceChildren(this.note, this.words);
    this.#clear();
  }

  // Shows a message in place of a transcript.
  say(text) {
    this.recordingId = null;
    this.#clear();
    this.#setNote(text);
  }

  // Fetches what is new. Returns true if there may be more later.
  async update(recordingId) {
    if (recordingId !== this.recordingId) {
      this.#clear();
      this.recordingId = recordingId;
    }
    // The last segment can still grow, so it is fetched again.
    const after = Math.max(0, this.lines.length - 1);
    const answer = await request("GET", `recordings/${recordingId}/transcript?after=${after}`);
    if (recordingId !== this.recordingId) return true; // Another was chosen meanwhile.
    const version = `${answer.kind} ${answer.model}`;
    if (this.lines.length && (version !== this.version || answer.count < this.lines.length)) {
      // The final transcript has replaced the live one.
      this.#clear();
      return this.update(recordingId);
    }
    this.version = version;
    this.#show(answer, after);
    return !(answer.kind === "final" && answer.complete) && answer.stage !== "failed";
  }

  #clear() {
    this.lines = [];
    this.version = null;
    this.words.replaceChildren(this.unsettled);
    this.unsettled.textContent = "";
    this.words.hidden = true;
    this.#setNote("");
  }

  #setNote(text) {
    if (this.note.textContent !== text) this.note.textContent = text;
    this.note.hidden = !text;
  }

  #show(answer, after) {
    const { scrollTop, scrollHeight, clientHeight } = this.words;
    const following = scrollHeight - scrollTop - clientHeight < 40;
    answer.segments.forEach((segment, i) => {
      let line = this.lines[after + i];
      if (!line) {
        line = document.createElement("p");
        const time = document.createElement("time");
        time.textContent = length(segment.start);
        line.append(time, document.createElement("span"));
        this.unsettled.before(line);
        this.lines[after + i] = line;
      }
      const text = line.lastChild;
      if (text.textContent !== segment.text) text.textContent = segment.text;
    });
    this.unsettled.textContent = answer.unsettled;
    this.words.hidden = !this.lines.length && !answer.unsettled;
    if (following) this.words.scrollTop = this.words.scrollHeight;
    this.#setNote(describe(answer));
  }
}

function describe({ recording, stage, kind, count, unsettled, transcription }) {
  if (stage === "failed") return "The final transcript couldn’t be made. The audio is safe on the laptop.";
  const problem = ["unavailable", "off", "loading"].includes(transcription.state)
    ? transcription.message : "";
  if (stage === "done") return count ? "" : "No speech was found.";
  if (recording === "receiving") return problem || (count || unsettled ? "" : "Listening…");
  if (problem) return problem;
  return kind === "live"
    ? "This is the live version. A more accurate one is being made."
    : "The transcript is being made.";
}
