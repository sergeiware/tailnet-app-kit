const PLACE_SLOT = "tailnet:resume-place";

export function canApplyNow({ doc = globalThis.document } = {}) {
  if (!doc) return false;
  const active = doc.activeElement;
  const editing =
    active &&
    (active.isContentEditable ||
      ["INPUT", "TEXTAREA", "SELECT"].includes(active.tagName));
  if (editing) return false;
  if (doc.querySelector("[data-unsaved]")) return false;
  if (doc.querySelector("dialog[open], [role=dialog]")) return false;
  return true;
}

export function savePlace({ win = globalThis.window, store = globalThis.sessionStorage } = {}) {
  if (!win || !store) return false;
  const { pathname, search, hash } = win.location;
  store.setItem(PLACE_SLOT, JSON.stringify({ url: `${pathname}${search}${hash}`, scrollY: win.scrollY ?? 0 }));
  return true;
}

export function restorePlace({ win = globalThis.window, store = globalThis.sessionStorage } = {}) {
  if (!win || !store) return false;
  const raw = store.getItem(PLACE_SLOT);
  if (!raw) return false;
  store.removeItem(PLACE_SLOT);
  try {
    const { url, scrollY } = JSON.parse(raw);
    const { pathname, search, hash } = win.location;
    if (url !== `${pathname}${search}${hash}`) return false;
    win.scrollTo?.(0, scrollY);
    return true;
  } catch {
    return false;
  }
}

export function createUpdateGate({
  apply,
  onNotice = () => {},
  noticeAfterSeconds = 600,
  doc = globalThis.document,
  win = globalThis.window,
  store = globalThis.sessionStorage,
  setTimer = (fn, ms) => setTimeout(fn, ms),
  clearTimer = (id) => clearTimeout(id),
  now = () => Date.now(),
  justOpenedSeconds = 5,
} = {}) {
  const openedAt = now();
  let waiting = false;
  let noticeTimer = null;

  function applyNow() {
    clearTimer(noticeTimer);
    noticeTimer = null;
    waiting = false;
    savePlace({ win, store });
    return apply();
  }

  function consider() {
    if (!waiting) return false;
    if (!canApplyNow({ doc })) return false;
    const justOpened = now() - openedAt < justOpenedSeconds * 1000;
    if (doc?.visibilityState !== "hidden" && !justOpened) return false;
    applyNow();
    return true;
  }

  return {
    ready() {
      if (waiting) return;
      waiting = true;
      noticeTimer = setTimer(() => {
        if (waiting) onNotice({ apply: applyNow });
      }, noticeAfterSeconds * 1000);
      consider();
    },
    consider,
    applyNow,
    isWaiting: () => waiting,
    attach() {
      doc?.addEventListener?.("visibilitychange", consider);
    },
    detach() {
      doc?.removeEventListener?.("visibilitychange", consider);
      clearTimer(noticeTimer);
    },
  };
}
