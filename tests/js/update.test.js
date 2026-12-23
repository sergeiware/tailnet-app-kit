import { describe, expect, it, vi } from "vitest";
import { createUpdateGate, restorePlace } from "../../js/update.js";
import { attachPullToRefresh } from "../../js/pull.js";

function page({ visibility = "visible", focused = false, unsaved = false, dialog = false } = {}) {
  const listeners = {};
  const doc = {
    visibilityState: visibility,
    activeElement: focused ? { tagName: "INPUT" } : { tagName: "BODY" },
    querySelector: (selector) => {
      if (selector.includes("data-unsaved")) return unsaved ? {} : null;
      if (selector.includes("dialog")) return dialog ? {} : null;
      return null;
    },
    addEventListener: (name, fn) => (listeners[name] ??= []).push(fn),
    removeEventListener: () => {},
    fire: (name) => (listeners[name] ?? []).forEach((fn) => fn()),
  };
  const data = {};
  const store = { getItem: (k) => data[k] ?? null, setItem: (k, v) => (data[k] = v), removeItem: (k) => delete data[k] };
  const win = { location: { pathname: "/tasks/", search: "?bead=7", hash: "" }, scrollY: 420, scrollTo: vi.fn() };
  return { doc, store, win };
}

const options = (p, extra = {}) => ({ doc: p.doc, win: p.win, store: p.store, now: () => 100000, ...extra });

describe("update gate", () => {
  it("applies on a hidden page and saves the place first", () => {
    const p = page({ visibility: "hidden" });
    const apply = vi.fn();
    createUpdateGate({ apply, ...options(p) }).ready();
    expect(apply).toHaveBeenCalledTimes(1);
    expect(restorePlace({ win: p.win, store: p.store })).toBe(true);
    expect(p.win.scrollTo).toHaveBeenCalledWith(0, 420);
  });

  it.each([
    ["a field is focused", { focused: true }],
    ["a form is unsaved", { unsaved: true }],
    ["a dialog is open", { dialog: true }],
  ])("waits when %s, even on a hidden page", (_, state) => {
    const p = page({ visibility: "hidden", ...state });
    const apply = vi.fn();
    createUpdateGate({ apply, ...options(p) }).ready();
    expect(apply).not.toHaveBeenCalled();
  });

  it("does not apply to a visible page that was opened a while ago", () => {
    const p = page();
    const apply = vi.fn();
    let t = 0;
    const gate = createUpdateGate({ apply, ...options(p, { now: () => t }) });
    t = 60000;
    gate.ready();
    expect(apply).not.toHaveBeenCalled();
    p.doc.visibilityState = "hidden";
    gate.consider();
    expect(apply).toHaveBeenCalledTimes(1);
  });

  it("shows the notice after ten minutes of waiting", () => {
    const p = page();
    const onNotice = vi.fn();
    let fire;
    let t = 0;
    const gate = createUpdateGate({
      apply: vi.fn(),
      onNotice,
      ...options(p, { now: () => t }),
      setTimer: (fn, ms) => ((fire = fn), expect(ms).toBe(600000)),
      clearTimer: () => {},
    });
    t = 60000;
    gate.ready();
    fire();
    expect(onNotice).toHaveBeenCalledTimes(1);
  });
});

describe("pull to refresh", () => {
  function touchPage(standalone) {
    const p = page();
    p.win.matchMedia = () => ({ matches: standalone });
    const handlers = {};
    p.doc.addEventListener = (name, fn) => (handlers[name] = fn);
    p.doc.removeEventListener = () => {};
    return { p, handlers };
  }
  const touch = (y) => ({ touches: [{ clientY: y }], changedTouches: [{ clientY: y }] });

  it("refetches after a long pull from the top, in the installed app only", async () => {
    const { p, handlers } = touchPage(true);
    p.win.scrollY = 0;
    const refresh = vi.fn().mockResolvedValue(true);
    attachPullToRefresh({ refresh, doc: p.doc, win: p.win, nav: {} });
    handlers.touchstart(touch(10));
    handlers.touchend(touch(120));
    await Promise.resolve();
    expect(refresh).toHaveBeenCalledTimes(1);
  });

  it("does nothing in a normal browser tab", () => {
    const { p, handlers } = touchPage(false);
    attachPullToRefresh({ refresh: vi.fn(), doc: p.doc, win: p.win, nav: {} });
    expect(handlers.touchstart).toBeUndefined();
  });

  it("ignores a short pull and a pull that starts below the top", async () => {
    const { p, handlers } = touchPage(true);
    const refresh = vi.fn();
    attachPullToRefresh({ refresh, doc: p.doc, win: p.win, nav: {} });
    p.win.scrollY = 0;
    handlers.touchstart(touch(10));
    handlers.touchend(touch(40));
    p.win.scrollY = 300;
    handlers.touchstart(touch(10));
    handlers.touchend(touch(200));
    expect(refresh).not.toHaveBeenCalled();
  });
});
