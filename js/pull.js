export function isInstalled({ win = globalThis.window, nav = globalThis.navigator } = {}) {
  return Boolean(win?.matchMedia?.("(display-mode: standalone)")?.matches || nav?.standalone === true);
}

export function attachPullToRefresh({
  refresh,
  doc = globalThis.document,
  win = globalThis.window,
  nav = globalThis.navigator,
  thresholdPx = 70,
  onProgress = () => {},
} = {}) {
  if (typeof refresh !== "function") throw new Error("refresh must be a function");
  if (!doc || !isInstalled({ win, nav })) return () => {};

  let startY = null;
  let busy = false;

  const top = () => (win.scrollY ?? doc.scrollingElement?.scrollTop ?? 0) <= 0;
  const start = (event) => {
    startY = top() && !busy ? event.touches[0].clientY : null;
  };
  const move = (event) => {
    if (startY === null) return;
    const pulled = Math.max(0, event.touches[0].clientY - startY);
    onProgress(Math.min(1, pulled / thresholdPx));
  };
  const end = async (event) => {
    if (startY === null) return;
    const pulled = (event.changedTouches?.[0]?.clientY ?? startY) - startY;
    startY = null;
    onProgress(0);
    if (pulled < thresholdPx || busy) return;
    busy = true;
    try {
      await refresh();
    } finally {
      busy = false;
    }
  };

  doc.addEventListener("touchstart", start, { passive: true });
  doc.addEventListener("touchmove", move, { passive: true });
  doc.addEventListener("touchend", end);
  return () => {
    doc.removeEventListener("touchstart", start);
    doc.removeEventListener("touchmove", move);
    doc.removeEventListener("touchend", end);
  };
}
