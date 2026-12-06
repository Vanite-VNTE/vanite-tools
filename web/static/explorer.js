// Refresh live views while preserving the selected window and access to chart data.
const live = document.querySelector("[data-live]");
if (live) {
  let busy = false;
  async function refresh() {
    if (busy || document.hidden || live.contains(document.activeElement) || live.querySelector("details[open]") || window.getSelection()?.toString()) return;
    busy = true;
    try {
      const response = await fetch(location.pathname + location.search, {cache: "no-store", signal: AbortSignal.timeout(8000)});
      if (!response.ok) throw new Error();
      const page = new DOMParser().parseFromString(await response.text(), "text/html");
      const latest = page.querySelector("[data-live]");
      if (!latest || live.contains(document.activeElement) || live.querySelector("details[open]") || window.getSelection()?.toString()) return;
      live.replaceChildren(...latest.childNodes);
      const state = page.querySelector("#network-state");
      if (state) document.querySelector("#network-state").replaceWith(state);
    } catch {
      const message = live.querySelector(".chain-status");
      if (message) message.textContent = "Update paused. Showing the last received chain data.";
    } finally {
      busy = false;
    }
  }
  setInterval(refresh, 20000);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
}
