// Requests to Echo Server, described in docs/upload-interface.md.

const TIMEOUT_MS = 20_000;

export class Refused extends Error {
  constructor(status, code, message) {
    super(message);
    Object.assign(this, { status, code });
  }
}

export const getKey = () => localStorage.getItem("key");
export const setKey = (key) => localStorage.setItem("key", key);

export async function request(method, path, { json, body, headers = {}, timeout = TIMEOUT_MS } = {}) {
  if (json) {
    body = JSON.stringify(json);
    headers = { "Content-Type": "application/json" };
  }
  const response = await fetch(`v1/${path}`, {
    method, body,
    headers: { ...headers, Authorization: `Bearer ${getKey()}` },
    signal: AbortSignal.timeout(timeout),
  });
  const answer = await response.json();
  if (!response.ok) throw new Refused(response.status, answer.error, answer.message);
  return answer;
}
