// Keeps recordings in the phone's own storage (IndexedDB) until they are removed.
//
// A recording's record and its newest chunk are written in one transaction, so
// after a crash the record always matches the chunks that are really there.

const open = new Promise((resolve, reject) => {
  const request = indexedDB.open("echo", 1);
  request.onupgradeneeded = () => {
    request.result.createObjectStore("recordings", { keyPath: "clientId" });
    request.result.createObjectStore("chunks");
  };
  request.onsuccess = () => resolve(request.result);
  request.onerror = () => reject(request.error);
});

async function transaction(mode, work) {
  const database = await open;
  return new Promise((resolve, reject) => {
    const t = database.transaction(["recordings", "chunks"], mode, { durability: "strict" });
    let result;
    t.oncomplete = () => resolve(result);
    t.onabort = () => reject(t.error);
    work(t.objectStore("recordings"), t.objectStore("chunks"), (value) => { result = value; });
  });
}

const allChunks = (clientId) => IDBKeyRange.bound([clientId, 0], [clientId, Infinity]);

export const list = () => transaction("readonly", (recordings, _, give) => {
  recordings.getAll().onsuccess = ({ target }) =>
    give(target.result.sort((a, b) => a.startedAt.localeCompare(b.startedAt)));
});

export const create = (recording) => transaction("readwrite", (recordings) => {
  recordings.add({
    recordingId: null, chunks: 0, samples: 0, sent: 0, stopped: false, saved: false,
    problem: null, ...recording,
  });
});

// Changes some fields and leaves the rest, because recording and uploading
// update the same record at the same time.
export const update = (clientId, changes) => transaction("readwrite", (recordings) => {
  recordings.get(clientId).onsuccess = ({ target }) => {
    if (target.result) recordings.put({ ...target.result, ...changes });
  };
});

export const addChunk = (clientId, data, capturedAt) =>
  transaction("readwrite", (recordings, chunks) => {
    recordings.get(clientId).onsuccess = ({ target }) => {
      const recording = target.result;
      chunks.add({ data, capturedAt, startSample: recording.samples }, [clientId, recording.chunks]);
      recording.chunks += 1;
      recording.samples += data.byteLength / 2;
      recordings.put(recording);
    };
  });

export const getChunk = (clientId, sequence) => transaction("readonly", (_, chunks, give) => {
  chunks.get([clientId, sequence]).onsuccess = ({ target }) => give(target.result);
});

export const remove = (clientId) => transaction("readwrite", (recordings, chunks) => {
  recordings.delete(clientId);
  chunks.delete(allChunks(clientId));
});

// A WAV file made from the phone's copy.
export async function exportFile(recording) {
  const parts = [];
  for (let i = 0; i < recording.chunks; i++) {
    // A Blob per chunk lets the browser keep a long recording out of memory.
    parts.push(new Blob([(await getChunk(recording.clientId, i)).data]));
  }
  return new Blob([wavHeader(recording.samples * 2, recording.sampleRate), ...parts], {
    type: "audio/wav",
  });
}

function wavHeader(bytes, rate) {
  const view = new DataView(new ArrayBuffer(44));
  const text = (at, value) => [...value].forEach((c, i) => view.setUint8(at + i, c.charCodeAt(0)));
  text(0, "RIFF"); view.setUint32(4, bytes + 36, true); text(8, "WAVEfmt ");
  view.setUint32(16, 16, true); view.setUint16(20, 1, true); view.setUint16(22, 1, true);
  view.setUint32(24, rate, true); view.setUint32(28, rate * 2, true);
  view.setUint16(32, 2, true); view.setUint16(34, 16, true);
  text(36, "data"); view.setUint32(40, bytes, true);
  return view.buffer;
}
