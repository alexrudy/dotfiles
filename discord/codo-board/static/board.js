// Keeps a board page current without reloading it.
//
// While the page is visible, this asks /api/status every few seconds whether
// a refresh is running (nudging one to start once the data is stale, as a
// page view would). When a newer refresh has finished, it fetches this page
// again and swaps in the new <main> and header status, keeping the scroll
// position and which <details> are open. The Refresh button starts one
// without leaving the page.

const POLL_MS = 5000;

let refreshedAt = Number(document.body.dataset.refreshedAt || 0);
let refreshing = document.body.dataset.refreshing === "true";
let timer = null;

function ago(seconds) {
  const minutes = Math.floor(Math.max(0, Date.now() / 1000 - seconds) / 60);
  if (minutes < 1) return "just now";
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.floor(minutes / 60);
  return hours < 48 ? `${hours}h ago` : `${Math.floor(hours / 24)}d ago`;
}

// Show refreshing (or not) in the header, before the new page arrives.
function showRefreshing(on) {
  const button = document.querySelector(".refresh button");
  if (button) button.disabled = on;
  const status = document.querySelector(".refresh-status");
  if (on && status) {
    status.innerHTML = '<span class="muted"><span class="spinner"></span>refreshing…</span>';
  }
}

// Which <details> are open, by their summary text, to reopen after a swap.
function openDetails(root) {
  return new Set(
    [...root.querySelectorAll("details[open] > summary")].map((s) => s.textContent.trim()),
  );
}

async function swapPage() {
  const response = await fetch(location.href, { headers: { Accept: "text/html" } });
  if (!response.ok) return;
  const next = new DOMParser().parseFromString(await response.text(), "text/html");
  const main = document.querySelector("main");
  const open = openDetails(main);
  const scroll = window.scrollY;
  main.replaceWith(next.querySelector("main"));
  for (const summary of document.querySelectorAll("main details > summary")) {
    if (open.has(summary.textContent.trim())) summary.parentElement.open = true;
  }
  document.querySelector(".refresh-status").replaceWith(next.querySelector(".refresh-status"));
  document.querySelector(".refresh button").disabled = false;
  document.title = next.title;
  window.scrollTo(0, scroll);
}

async function poll() {
  clearTimeout(timer);
  if (document.visibilityState !== "visible") return; // Resumes on visibilitychange.
  try {
    const response = await fetch("/api/status?kick=1");
    const status = await response.json();
    const finished = refreshing && !status.refreshing;
    const newer = Number(status.refreshed_at || 0) !== refreshedAt;
    refreshing = status.refreshing;
    showRefreshing(refreshing);
    if (!refreshing && (finished || newer)) {
      refreshedAt = Number(status.refreshed_at || 0);
      await swapPage();
    }
  } catch (error) {
    // The server's restarting (dev mode) or gone; try again next time.
  }
  timer = setTimeout(poll, POLL_MS);
}

// Keep "updated 3m ago" current between refreshes.
setInterval(() => {
  const label = document.querySelector(".refresh-status .ago");
  if (label && refreshedAt) label.textContent = ago(refreshedAt);
}, 30000);

document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible") poll();
});

document.addEventListener("submit", async (event) => {
  if (!event.target.matches("form.refresh")) return;
  event.preventDefault();
  refreshing = true;
  showRefreshing(true);
  await fetch(event.target.action, {
    method: "POST",
    headers: { "X-Requested-With": "board.js" },
  });
  poll();
});

timer = setTimeout(poll, refreshing ? 1000 : POLL_MS);
