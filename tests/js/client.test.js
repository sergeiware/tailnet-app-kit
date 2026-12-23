import { createServer } from "node:http";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import contract from "../../js/contract.json" with { type: "json" };
import { createLiveClient, formatAge } from "../../js/client.js";

const BASE = "http://app.invalid/fleet-ops/";

function harness({ streamUp = true, upstreamUp = true } = {}) {
  const world = { streamUp, upstreamUp, sources: [], fetches: [], reads: 0 };

  class FakeSource {
    constructor(url) {
      this.url = url;
      this.listeners = {};
      this.closed = false;
      world.sources.push(this);
      setTimeout(() => this.emit(world.streamUp ? "open" : "error"), 0);
    }

    addEventListener(name, listener) {
      (this.listeners[name] ??= []).push(listener);
    }

    emit(name, payload) {
      if (this.closed) return;
      for (const listener of this.listeners[name] ?? []) {
        listener(payload === undefined ? {} : { data: JSON.stringify(payload) });
      }
    }

    close() {
      this.closed = true;
    }
  }

  async function fakeFetch(url) {
    world.fetches.push({ url, at: Date.now() });
    if (!world.upstreamUp) {
      return new Response(JSON.stringify({ error: "upstream is down", stale: true }), { status: 503 });
    }
    world.reads += 1;
    return new Response(JSON.stringify({ data: { n: world.reads }, version: world.reads, age_seconds: 0 }));
  }

  world.open = () => world.sources.filter((source) => !source.closed).at(-1);
  world.polls = () => world.fetches.filter(({ url }) => url === `${BASE}api/state`);
  world.client = (options = {}) =>
    createLiveClient({
      base: BASE,
      pollIntervalSeconds: 30,
      maxBackoffSeconds: 20,
      EventSource: FakeSource,
      fetch: fakeFetch,
      ...options,
    });
  return world;
}

const gaps = (times) => times.slice(1).map((time, index) => (time - times[index]) / 1000);

beforeEach(() => {
  vi.useFakeTimers({ now: new Date("2026-01-01T00:00:00Z") });
});

afterEach(() => {
  vi.useRealTimers();
});

describe("createLiveClient", () => {
  it("should open the stream at the app's events route and apply state events", async () => {
    const world = harness();
    const client = world.client();
    client.start();
    await vi.advanceTimersByTimeAsync(1);
    expect(world.open().url).toBe(`${BASE}api/events`);
    world.open().emit(contract.SSE_STATE_EVENT, { data: { n: 7 }, version: 1, age_seconds: 3 });
    expect(client.state()).toMatchObject({ data: { n: 7 }, stale: false, mode: "sse", ageSeconds: 3 });
    await vi.advanceTimersByTimeAsync(10000);
    expect(client.ageSeconds()).toBeCloseTo(13, 5);
    expect(world.fetches).toEqual([]);
  });

  it("should poll at the interval within 10% while the stream is down and resume SSE when it returns", async () => {
    const world = harness();
    const client = world.client();
    client.start();
    await vi.advanceTimersByTimeAsync(1);
    world.streamUp = false;
    world.open().emit("error");
    await vi.advanceTimersByTimeAsync(125000);
    const times = world.polls().map(({ at }) => at);
    expect(times.length).toBe(4);
    for (const gap of gaps(times)) expect(Math.abs(gap - 30)).toBeLessThanOrEqual(3);
    expect(client.state()).toMatchObject({ mode: "poll", data: { n: 4 }, stale: false });

    world.streamUp = true;
    await vi.advanceTimersByTimeAsync(30000);
    expect(client.state().mode).toBe("sse");
    const resumedAt = world.polls().length;
    await vi.advanceTimersByTimeAsync(120000);
    expect(world.polls().length).toBe(resumedAt);
    expect(world.sources.filter((source) => !source.closed).length).toBe(1);
  });

  it("should fetch within 100 ms of refresh and reset the age", async () => {
    const world = harness();
    const client = world.client();
    client.start();
    await vi.advanceTimersByTimeAsync(1);
    world.open().emit(contract.SSE_STATE_EVENT, { data: { n: 0 }, version: 1, age_seconds: 25 });
    await vi.advanceTimersByTimeAsync(20000);
    expect(client.ageSeconds()).toBeCloseTo(45, 5);
    const pressed = Date.now();
    const done = client.refresh();
    expect(world.fetches).toEqual([{ url: `${BASE}api/state?refresh=1`, at: pressed }]);
    expect(world.fetches[0].at - pressed).toBeLessThan(100);
    await done;
    expect(client.ageSeconds()).toBe(0);
    expect(client.state().data).toEqual({ n: 1 });
  });

  it("should keep the last data, mark it stale and back off 1, 2, 4 seconds up to the cap when reads fail", async () => {
    const world = harness({ streamUp: false });
    const changes = [];
    const client = world.client({ onChange: (state) => changes.push(state) });
    client.start();
    await vi.advanceTimersByTimeAsync(30001);
    expect(client.state().data).toEqual({ n: 1 });
    world.upstreamUp = false;
    await vi.advanceTimersByTimeAsync(101000);
    const failed = world.polls().slice(1).map(({ at }) => at);
    expect(gaps(failed)).toEqual([1, 2, 4, 8, 16, 20, 20]);
    expect(client.state()).toMatchObject({ data: { n: 1 }, stale: true, error: "upstream is down" });
    expect(changes.some((state) => state.stale && state.data?.n === 1)).toBe(true);

    world.upstreamUp = true;
    await vi.advanceTimersByTimeAsync(20000);
    expect(client.state()).toMatchObject({ data: { n: 2 }, stale: false, error: null });
    const recoveredAt = world.polls().at(-1).at;
    await vi.advanceTimersByTimeAsync(30000);
    expect((world.polls().at(-1).at - recoveredAt) / 1000).toBe(30);
  });

  it("should mark the data stale on an upstream-error event and clear it on the next state", async () => {
    const world = harness();
    const client = world.client();
    client.start();
    await vi.advanceTimersByTimeAsync(1);
    world.open().emit(contract.SSE_STATE_EVENT, { data: { n: 1 }, version: 1, age_seconds: 0 });
    world.open().emit(contract.SSE_ERROR_EVENT, { error: "ConnectionError: upstream is down", stale: true });
    expect(client.state()).toMatchObject({ data: { n: 1 }, stale: true, error: "ConnectionError: upstream is down", mode: "sse" });
    world.open().emit(contract.SSE_STATE_EVENT, { data: { n: 2 }, version: 2, age_seconds: 0 });
    expect(client.state()).toMatchObject({ data: { n: 2 }, stale: false, error: null });
  });

  it("should poll when the browser has no EventSource", async () => {
    const world = harness();
    const client = world.client({ EventSource: null });
    client.start();
    expect(client.state().mode).toBe("poll");
    await vi.advanceTimersByTimeAsync(60001);
    expect(world.polls().length).toBe(2);
  });

  it("should stop polling and close the stream on stop", async () => {
    const world = harness({ streamUp: false });
    const client = world.client();
    client.start();
    await vi.advanceTimersByTimeAsync(30001);
    client.stop();
    const count = world.fetches.length;
    await vi.advanceTimersByTimeAsync(300000);
    expect(world.fetches.length).toBe(count);
    expect(world.sources.every((source) => source.closed)).toBe(true);
  });

  it.each([
    ["pollIntervalSeconds", { pollIntervalSeconds: 0 }],
    ["maxBackoffSeconds", { maxBackoffSeconds: "300" }],
  ])("should throw naming %s when it is not a positive number", (name, options) => {
    expect(() => harness().client(options)).toThrow(new RegExp(`^${name} must be a positive number`));
  });

  it("should throw naming base when no page URL is known", () => {
    expect(() => harness().client({ base: undefined })).toThrow(/^base must name/);
  });

  it("should format the data age for display", () => {
    expect([null, 4.9, 61, 7300].map(formatAge)).toEqual(["no data yet", "4 s ago", "1 min ago", "2 h ago"]);
  });
});

describe("createLiveClient over a real server", () => {
  it("should fall back to polling when the stream route fails and return to SSE when it answers", async () => {
    vi.useRealTimers();
    const world = { streamUp: true, polls: 0, streams: new Set() };
    const server = createServer((request, response) => {
      if (request.url === "/fleet-ops/api/events") {
        if (!world.streamUp) {
          response.writeHead(503).end();
          return;
        }
        response.writeHead(200, { "content-type": "text/event-stream", "cache-control": "no-store" });
        response.write(`event: state\ndata: ${JSON.stringify({ data: { from: "sse" }, version: 1, age_seconds: 0 })}\n\n`);
        world.streams.add(response);
        request.on("close", () => world.streams.delete(response));
        return;
      }
      if (request.url.startsWith("/fleet-ops/api/state")) {
        world.polls += 1;
        response.writeHead(200, { "content-type": "application/json" });
        response.end(JSON.stringify({ data: { from: "poll", n: world.polls }, version: world.polls, age_seconds: 0 }));
        return;
      }
      response.writeHead(404).end();
    });
    await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
    const states = [];
    const client = createLiveClient({
      base: `http://127.0.0.1:${server.address().port}/fleet-ops/`,
      pollIntervalSeconds: 0.2,
      maxBackoffSeconds: 1,
      onChange: (state) => states.push(state),
    });
    const until = async (predicate) => {
      const deadline = Date.now() + 20000;
      while (!predicate()) {
        if (Date.now() > deadline) throw new Error(`timed out; last state ${JSON.stringify(client.state())}`);
        await new Promise((resolve) => setTimeout(resolve, 20));
      }
    };
    try {
      client.start();
      await until(() => client.state().mode === "sse" && client.state().data?.from === "sse");
      world.streamUp = false;
      for (const stream of world.streams) stream.destroy();
      await until(() => client.state().mode === "poll" && world.polls >= 2);
      expect(client.state().data.from).toBe("poll");
      world.streamUp = true;
      await until(() => client.state().mode === "sse");
      const settled = world.polls;
      await new Promise((resolve) => setTimeout(resolve, 600));
      expect(world.polls).toBe(settled);
    } finally {
      client.stop();
      for (const stream of world.streams) stream.destroy();
      await new Promise((resolve) => server.close(resolve));
    }
  });
});

describe("return from the background", () => {
  function targets() {
    const make = () => {
      const listeners = {};
      return {
        listeners,
        addEventListener: (name, fn) => (listeners[name] ??= new Set()).add(fn),
        removeEventListener: (name, fn) => listeners[name]?.delete(fn),
        dispatchEvent: vi.fn(),
        fire: (name, event = {}) => [...(listeners[name] ?? [])].forEach((fn) => fn(event)),
      };
    };
    const doc = make();
    doc.visibilityState = "visible";
    return { doc, win: make() };
  }

  it("fetches once when visibilitychange, pageshow and online fire together", async () => {
    const world = harness();
    const { doc, win } = targets();
    const client = world.client({ doc, win, returnWindowMs: 5000 });
    client.start();
    await vi.advanceTimersByTimeAsync(5);
    const before = world.polls().length;
    doc.fire("visibilitychange");
    win.fire("pageshow", { persisted: true });
    win.fire("online");
    await vi.advanceTimersByTimeAsync(10);
    expect(world.polls().length - before).toBe(1);
    client.stop();
  });

  it("ignores a hidden page and a fresh (non-restored) pageshow", async () => {
    const world = harness();
    const { doc, win } = targets();
    const client = world.client({ doc, win });
    client.start();
    await vi.advanceTimersByTimeAsync(5);
    const before = world.polls().length;
    doc.visibilityState = "hidden";
    doc.fire("visibilitychange");
    win.fire("pageshow", { persisted: false });
    await vi.advanceTimersByTimeAsync(10);
    expect(world.polls().length).toBe(before);
    client.stop();
  });

  it("removes its listeners on stop and announces a refresh", async () => {
    const world = harness();
    const { doc, win } = targets();
    const client = world.client({ doc, win });
    client.start();
    await client.returned();
    expect(win.dispatchEvent).toHaveBeenCalledTimes(1);
    client.stop();
    expect(doc.listeners.visibilitychange.size).toBe(0);
    expect(win.listeners.online.size).toBe(0);
  });
});
