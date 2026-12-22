import { getKey, request, setKey } from "./api.js";
import { Recorder } from "./recorder.js";
import * as store from "./store.js";
import { length, TranscriptView } from "./transcript.js";
import { Uploader } from "./uploader.js";

const $ = (id) => document.getElementById(id);

const STATES = {
  idle: "Not recording", starting: "Starting…", recording: "Recording",
  paused: "Paused", interrupted: "Interrupted",
};
const STAGES = {
  pending: "Waiting for its final transcript", running: "Making its final transcript",
  done: "Transcript ready", failed: "The transcript couldn’t be made",
};
const WORKSPACES = { unclassified: "Not sorted yet", work: "Work", personal: "Personal" };

let current = null; // The recording in progress.
let alerts = {};
let screenLock = null;

// --- Pairing: the code opens this page with the key after the #.

const givenKey = new URLSearchParams(location.hash.slice(1)).get("key");
if (givenKey) {
  setKey(givenKey);
  history.replaceState(null, "", location.pathname);
}
const uploader = new Uploader(() => refresh());

// --- Recording

// Chunks are written one at a time. One that cannot be stored stays in this
// queue, and is tried again when the next arrives.
const queue = [];
let writing = Promise.resolve();

const recorder = new Recorder({
  onChunk(data, capturedAt) {
    queue.push({ clientId: current.clientId, data, capturedAt });
    writing = writing.then(writeQueue).catch(() => {});
  },
  onState(state) {
    document.body.dataset.state = state;
    $("state").textContent = STATES[state];
    document.title = state === "idle" ? "Echo" : `${STATES[state]} – Echo`;
    const active = state !== "idle" && state !== "starting";
    $("start").hidden = active;
    $("start").disabled = state === "starting";
    $("workspaces").hidden = active;
    $("pause").hidden = state !== "recording";
    $("resume").hidden = state !== "paused" && state !== "interrupted";
    $("stop").hidden = !active;
    $("hint").textContent = active
      ? "Keep Echo open and the phone unlocked. Recording stops if you lock it or switch apps."
      : "Make sure that everyone has agreed to be recorded.";
    if (state !== "recording") $("level").style.transform = "";
    alert("interrupted", state === "interrupted"
      && "The phone stopped the microphone. Echo is trying to start it again. If it doesn’t, tap Resume.");
    keepScreenOn(state === "recording");
  },
  onLevel(level) {
    // Decibels from -60 to 0, because that is closer to how loud it sounds.
    const height = level > 0 ? Math.max(0, 1 + Math.log10(level) / 3) : 0;
    $("level").style.transform = `scaleX(${height})`;
  },
  onLoss(losing) {
    alert("loss", losing && "The phone is dropping some audio. Close other apps that use sound, then stop and start again.");
  },
});

async function writeQueue() {
  while (queue.length) {
    const { clientId, data, capturedAt } = queue[0];
    try {
      await store.addChunk(clientId, data, capturedAt);
    } catch (error) {
      // Make room with recordings that the laptop has already confirmed.
      const full = error?.name === "QuotaExceededError";
      const saved = full && (await store.list()).find((r) => r.saved);
      if (!saved) {
        alert("storage", "New audio can’t be stored on this phone, which may be full. Stop recording and free some space.");
        return;
      }
      await store.remove(saved.clientId);
      continue;
    }
    queue.shift();
    alert("storage", false);
    if (current?.clientId === clientId) current.samples += data.byteLength / 2;
    uploader.wake();
    refresh();
  }
}

async function start() {
  alert("start", false);
  alert("loss", false);
  current = {
    clientId: crypto.randomUUID(),
    startedAt: new Date().toISOString(),
    workspace: document.querySelector("[name=workspace]:checked").value,
    device: /iPhone|iPad/.exec(navigator.userAgent)?.[0] ?? "browser",
    samples: 0,
  };
  try {
    await recorder.start();
    const { samples, ...recording } = current;
    // Chunks wait for this, because they are added to the record it creates.
    const created = store.create({ ...recording, sampleRate: recorder.sampleRate });
    writing = created.catch(() => {});
    await created;
  } catch (error) {
    if (recorder.state !== "idle") await recorder.stop();
    current = null;
    alert("start", error.name === "NotAllowedError"
      ? "Echo isn’t allowed to use the microphone. In Safari, open the page menu in the address bar, then Website Settings, and allow the microphone."
      : `Recording couldn’t start: ${error.message}`);
    return;
  }
  navigator.storage?.persist?.();
  refresh();
}

async function stop() {
  $("stop").disabled = true;
  try {
    await recorder.stop();
    await writing;
    if (queue.length) await writeQueue();
    await closeRecording(current.clientId);
    current = null;
    $("timer").textContent = "0:00";
  } finally {
    $("stop").disabled = false;
  }
  uploader.wake();
  refresh();
}

async function closeRecording(clientId) {
  const recording = (await store.list()).find((r) => r.clientId === clientId);
  if (recording?.chunks) await store.update(clientId, { stopped: true });
  else await store.remove(clientId);
}

async function resume() {
  $("resume").disabled = true;
  try {
    await recorder.resume();
  } catch (error) {
    alert("start", `The microphone couldn’t start: ${error.message}`);
    return;
  } finally {
    $("resume").disabled = false;
  }
  alert("start", false);
}

async function keepScreenOn(on) {
  if (!on) {
    screenLock?.release();
    screenLock = null;
  } else if (!screenLock || screenLock.released) {
    try {
      screenLock = await navigator.wakeLock.request("screen");
      if (recorder.state !== "recording") keepScreenOn(false);
      alert("screen", false);
    } catch {
      if (!document.hidden) {
        alert("screen", "Echo can’t keep the screen on. Turn off Low Power Mode, or set Auto-Lock to Never while you record.");
      }
    }
  }
}

document.addEventListener("visibilitychange", () => {
  if (document.hidden) return;
  if (recorder.state === "recording") keepScreenOn(true);
  uploader.wake();
});

// --- What the page shows

function alert(name, text) {
  alerts = { ...alerts, [name]: text || undefined };
  const shown = Object.values(alerts).filter(Boolean).join(" ");
  if ($("alert").textContent !== shown) $("alert").textContent = shown;
  $("alert").hidden = !shown;
}

function describeConnection(recordings) {
  const waiting = recordings.some((r) => !r.saved && !r.problem && (r.stopped || r.sent < r.chunks));
  switch (uploader.connection) {
    case "connecting": return "Connecting…";
    case "connected": return waiting ? "Connected. Sending audio." : "Connected. The laptop has everything so far.";
    case "unpaired": return "Not connected. On the laptop, run the pair command and scan the second code. You can still record, and Echo will send it later.";
    case "full": return "The laptop’s disk is full. Audio is staying on this phone until there is space.";
    default: return waiting
      ? "Can’t reach the laptop. Audio is staying on this phone and will be sent when it’s back."
      : "Can’t reach the laptop. You can still record, and Echo will send it later.";
  }
}

function describe(recording) {
  if (recording.problem) return `${recording.problem} It’s still on this phone.`;
  if (recording.saved) return `Saved on the laptop as ${recording.recordingId}. You can remove this copy.`;
  const sent = Math.floor((100 * recording.sent) / Math.max(1, recording.chunks));
  if (recording.clientId === current?.clientId) return `In progress, ${sent}% on the laptop`;
  return sent < 100 ? `${sent}% on the laptop` : "Saving on the laptop…";
}

let liveId = null; // The laptop's ID for the recording in progress on this phone.
const items = new Map();

let refreshing = false;
let refreshAgain = false;

// Calls that arrive during a refresh are combined into one more.
async function refresh() {
  if (refreshing) {
    refreshAgain = true;
    return;
  }
  refreshing = true;
  try {
    do {
      refreshAgain = false;
      show(await store.list());
    } while (refreshAgain);
  } finally {
    refreshing = false;
  }
}

function show(recordings) {
  liveId = recordings.find((r) => r.clientId === current?.clientId)?.recordingId ?? null;
  if (current) $("timer").textContent = length(current.samples / recorder.sampleRate);
  setText($("connection"), describeConnection(recordings));
  $("empty").hidden = recordings.length > 0;

  for (const [clientId, item] of items) {
    if (!recordings.some((r) => r.clientId === clientId)) {
      item.remove();
      items.delete(clientId);
    }
  }
  for (const recording of recordings) {
    let item = items.get(recording.clientId);
    if (!item) {
      item = newItem(recording.clientId);
      items.set(recording.clientId, item);
      $("recordings").prepend(item);
    }
    setText(item.querySelector(".title"),
      `${when(recording.startedAt)}, ${length(recording.samples / recording.sampleRate)}, ${WORKSPACES[recording.workspace]}`);
    setText(item.querySelector(".detail"), describe(recording));
    item.querySelector(".actions").hidden = recording.clientId === current?.clientId;
  }
}

// --- Transcripts and recordings on the laptop

const liveView = new TranscriptView($("transcript"));
const savedItems = new Map();

// Words come from the laptop, so another phone or computer can follow along too.
async function follow() {
  for (;;) {
    let wait = 3000;
    try {
      if (!getKey()) {
        liveView.say("Connect to the laptop to see words here.");
      } else if (current && !liveId) {
        liveView.say("Words will appear when the laptop is connected.");
      } else {
        const { recordings } = await request("GET", "recordings");
        showSaved(recordings);
        const live = liveId ?? recordings.find((r) => r.state === "receiving")?.recording_id;
        if (live) {
          await liveView.update(live);
          wait = 700;
        } else if (liveView.recordingId) {
          // Keep the last conversation on screen, and let the final version replace it.
          await liveView.update(liveView.recordingId);
        } else {
          liveView.say("Words will appear here while you record.");
        }
        for (const { view, box, id } of savedItems.values()) {
          if (!box.hidden && !view.settled) view.settled = !(await view.update(id));
        }
      }
    } catch {
      // The Laptop section says when it cannot be reached. Leave the words as they are.
      if (!liveView.recordingId) liveView.say("Words will appear when the laptop is connected.");
    }
    await new Promise((resolve) => setTimeout(resolve, document.hidden ? 5000 : wait));
  }
}

function showSaved(recordings) {
  const saved = recordings.filter((r) => r.state === "saved");
  $("none-saved").hidden = saved.length > 0;
  for (const [id, { item }] of savedItems) {
    if (!saved.some((r) => r.recording_id === id)) {
      item.remove();
      savedItems.delete(id);
    }
  }
  saved.forEach((recording, i) => {
    const id = recording.recording_id;
    if (!savedItems.has(id)) savedItems.set(id, newSavedItem(id));
    const { item, view } = savedItems.get(id);
    if ($("saved").children[i] !== item) $("saved").insertBefore(item, $("saved").children[i]);
    const duration = recording.duration_seconds === null
      ? "Unknown length" : length(recording.duration_seconds);
    setText(item.querySelector(".title"),
      `${when(recording.recorded_at)}, ${duration}, ${WORKSPACES[recording.workspace]}`);
    setText(item.querySelector(".detail"), STAGES[recording.transcription]);
    if (recording.transcription !== "done" && recording.transcription !== "failed") {
      view.settled = false; // It is being transcribed, perhaps again.
    }
  });
}

function newSavedItem(id) {
  const item = $("saved-recording").content.firstElementChild.cloneNode(true);
  const box = item.querySelector(".transcript");
  const view = new TranscriptView(box);
  const button = item.querySelector(".open");
  button.onclick = async () => {
    box.hidden = !box.hidden;
    button.setAttribute("aria-expanded", String(!box.hidden));
    if (box.hidden) return;
    try {
      view.settled = !(await view.update(id));
    } catch {
      view.say("Can’t reach the laptop.");
    }
  };
  return { item, box, view, id };
}

function when(time) {
  return new Date(time).toLocaleString([], {
    weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit",
  });
}

function setText(element, text) {
  if (element.textContent !== text) element.textContent = text;
}

function newItem(clientId) {
  const item = $("recording").content.firstElementChild.cloneNode(true);
  const find = async () => (await store.list()).find((r) => r.clientId === clientId);

  item.querySelector(".export").onclick = async ({ target }) => {
    target.disabled = true;
    try {
      const recording = await find();
      const link = document.createElement("a");
      link.href = URL.createObjectURL(await store.exportFile(recording));
      link.download = `${recording.startedAt.slice(0, 19).replace(/[T:]/g, "-")}.wav`;
      link.click();
      setTimeout(() => URL.revokeObjectURL(link.href), 60_000);
    } finally {
      target.disabled = false;
    }
  };

  const remove = item.querySelector(".remove");
  remove.onclick = async () => {
    if (!remove.dataset.sure) {
      const { saved } = await find();
      remove.dataset.sure = "yes";
      remove.textContent = saved ? "Tap again to remove" : "Not on the laptop. Tap again to delete";
      setTimeout(() => {
        delete remove.dataset.sure;
        remove.textContent = "Remove";
      }, 4000);
      return;
    }
    await store.remove(clientId);
    refresh();
  };
  return item;
}

// --- Start

async function main() {
  // Recordings that were cut off by a reload or a crash end where they stopped.
  for (const recording of await store.list()) {
    if (!recording.stopped) await closeRecording(recording.clientId);
  }
  $("start").onclick = start;
  $("pause").onclick = () => recorder.pause();
  $("resume").onclick = resume;
  $("stop").onclick = stop;
  setInterval(() => { if (queue.length) writing = writing.then(writeQueue).catch(() => {}); }, 5000);
  refresh();
  uploader.run();
  follow();
}

$("start").disabled = true;
// Lets the page open when the laptop is out of reach.
navigator.serviceWorker?.register("sw.js").catch(() => {});
// Only one tab may record and upload. The lock lasts until the tab closes.
navigator.locks.request("echo", { ifAvailable: true }, async (lock) => {
  if (!lock) {
    alert("tab", "Echo is already open in another tab. Use that one, or close it and reload this page.");
    $("connection").textContent = "See the other tab.";
    return;
  }
  $("start").disabled = false;
  await main();
  await new Promise(() => {});
});
