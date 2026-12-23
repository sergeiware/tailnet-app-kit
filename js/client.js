import contract from "./contract.json" with { type: "json" };

export const REFRESH_EVENT = "tailnet:refresh";

function positive(name, value) {
  if (typeof value !== "number" || !Number.isFinite(value) || value <= 0) {
    throw new Error(`${name} must be a positive number of seconds, got ${JSON.stringify(value)}`);
  }
  return value;
}

export function createLiveClient({
  pollIntervalSeconds,
  maxBackoffSeconds,
  base = globalThis.document?.baseURI,
  onChange = () => {},
  EventSource = globalThis.EventSource,
  fetch = (...args) => globalThis.fetch(...args),
  now = () => Date.now(),
  doc = globalThis.document,
  win = globalThis.window,
  returnWindowMs = 1500,
} = {}) {
  const interval = positive("pollIntervalSeconds", pollIntervalSeconds) * 1000;
  const cap = positive("maxBackoffSeconds", maxBackoffSeconds) * 1000;
  if (!base) throw new Error("base must name the app's URL, such as /<id>/");
  const eventsUrl = new URL(contract.EVENTS_PATH.slice(1), base).href;
  const stateUrl = new URL(contract.STATE_PATH.slice(1), base).href;

  const view = { data: undefined, stale: false, error: null, mode: "idle" };
  let ageBase = 0;
  let receivedAt = 0;
  let failures = 0;
  let stream = null;
  let timer = null;
  let stopped = true;

  const snapshot = () => ({ ...view, ageSeconds: ageSeconds() });
  const notify = () => onChange(snapshot());

  function ageSeconds() {
    if (view.data === undefined) return null;
    return ageBase + (now() - receivedAt) / 1000;
  }

  function apply(payload) {
    view.data = payload.data;
    ageBase = typeof payload.age_seconds === "number" ? payload.age_seconds : 0;
    receivedAt = now();
    view.stale = false;
    view.error = null;
    notify();
  }

  function markStale(error) {
    view.stale = true;
    view.error = error;
    notify();
  }

  function schedule(delay) {
    clearTimeout(timer);
    timer = setTimeout(tick, delay);
  }

  function closeStream() {
    if (stream) stream.close();
    stream = null;
  }

  function openStream() {
    if (stopped || stream || typeof EventSource !== "function") return;
    const source = new EventSource(eventsUrl);
    stream = source;
    source.addEventListener("open", () => {
      if (stream !== source) return;
      clearTimeout(timer);
      timer = null;
      failures = 0;
      view.mode = "sse";
      notify();
    });
    source.addEventListener(contract.SSE_STATE_EVENT, (event) => apply(JSON.parse(event.data)));
    source.addEventListener(contract.SSE_ERROR_EVENT, (event) => markStale(JSON.parse(event.data).error));
    source.addEventListener("error", () => {
      if (stream !== source) return;
      closeStream();
      enterPoll();
    });
  }

  function enterPoll() {
    if (stopped || view.mode === "poll") return;
    view.mode = "poll";
    notify();
    schedule(interval);
  }

  async function read(url) {
    try {
      const response = await fetch(url, { headers: { accept: "application/json" }, cache: "no-store" });
      const body = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(body.error ?? `${url} answered ${response.status}`);
      apply(body);
      return true;
    } catch (error) {
      markStale(error.message);
      return false;
    }
  }

  async function tick() {
    timer = null;
    openStream();
    const ok = await read(stateUrl);
    if (stopped || view.mode !== "poll") return;
    if (ok) {
      failures = 0;
      schedule(interval);
    } else {
      failures += 1;
      schedule(Math.min(1000 * 2 ** (failures - 1), cap));
    }
  }

  let lastReturn = -Infinity;
  let returning = false;

  function announce() {
    const Event = win?.CustomEvent ?? globalThis.CustomEvent;
    if (win?.dispatchEvent && Event) win.dispatchEvent(new Event(REFRESH_EVENT));
  }

  async function returned() {
    if (stopped || returning || now() - lastReturn < returnWindowMs) return;
    lastReturn = now();
    returning = true;
    try {
      closeStream();
      openStream();
      await read(stateUrl);
      announce();
    } finally {
      returning = false;
    }
  }

  const onVisible = () => {
    if (doc?.visibilityState === "visible") returned();
  };
  const onShow = (event) => {
    if (event?.persisted) returned();
  };
  const onOnline = () => returned();

  return {
    start() {
      if (!stopped) return;
      stopped = false;
      doc?.addEventListener?.("visibilitychange", onVisible);
      win?.addEventListener?.("pageshow", onShow);
      win?.addEventListener?.("online", onOnline);
      if (typeof EventSource === "function") openStream();
      else enterPoll();
    },
    stop() {
      stopped = true;
      doc?.removeEventListener?.("visibilitychange", onVisible);
      win?.removeEventListener?.("pageshow", onShow);
      win?.removeEventListener?.("online", onOnline);
      clearTimeout(timer);
      timer = null;
      closeStream();
      view.mode = "idle";
    },
    async refresh() {
      const ok = await read(`${stateUrl}?refresh=1`);
      announce();
      return ok;
    },
    returned,
    ageSeconds,
    state: snapshot,
  };
}

export function formatAge(seconds) {
  if (seconds === null || seconds === undefined) return "no data yet";
  if (seconds < 60) return `${Math.floor(seconds)} s ago`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)} min ago`;
  return `${Math.floor(seconds / 3600)} h ago`;
}
