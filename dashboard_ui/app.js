"use strict";

const workspaceViews = [...document.querySelectorAll("[data-view]")];
const workspaceLinks = [...document.querySelectorAll("[data-view-link]")];
const workspaceTitle = document.getElementById("workspace-title");
const workspaceSubtitle = document.getElementById("workspace-subtitle");
const DEFAULT_VIEW = "signals";
const workspaceSubtitles = {
  signals: "币安 BTCUSDT 10 分钟 · Gate BTC 5 分钟 TWAP · 只做事件合约",
  gate: "Gate 事件合约逐样本命中率 · 影子前瞻进度 · 宏观事件对照",
  review: "币安事件合约 BTCUSDT 10 分钟逐轮复盘 · 方向与波浪锁定核对",
};

function showWorkspace() {
  const anchor = document.getElementById(location.hash.slice(1));
  const requested = anchor?.closest("[data-view]")?.dataset.view;
  const active = workspaceViews.some(view => view.dataset.view === requested) ? requested : DEFAULT_VIEW;
  workspaceViews.forEach(view => { view.hidden = view.dataset.view !== active; });
  workspaceLinks.forEach(link => {
    if (link.dataset.viewLink === active) {
      link.setAttribute("aria-current", "page");
      workspaceTitle.textContent = link.dataset.title || link.textContent;
    } else {
      link.removeAttribute("aria-current");
    }
  });
  document.body.dataset.page = active;
  workspaceSubtitle.textContent = workspaceSubtitles[active];
  if (anchor && !anchor.matches("[data-view]")) {
    anchor.scrollIntoView({block: "start"});
    requestAnimationFrame(() => anchor.scrollIntoView({block: "start"}));
  } else {
    requestAnimationFrame(() => requestAnimationFrame(() => window.scrollTo(0, 0)));
  }
}

// Use history.pushState for the three workspace tabs so the hashchange and
// native fragment scroll cannot race the explicit scroll-to-top below.
workspaceLinks.forEach(link => link.addEventListener("click", event => {
  event.preventDefault();
  const target = link.getAttribute("href");
  if (target && location.hash !== target) history.pushState(null, "", target);
  showWorkspace();
}));
window.addEventListener("hashchange", showWorkspace);
window.addEventListener("popstate", showWorkspace);
window.addEventListener("load", () => { if (location.hash) showWorkspace(); });
showWorkspace();

const clock = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai", hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
});
const clockDisplay = document.getElementById("clock");

function updateClock() {
  clockDisplay.textContent = clock.format(Date.now());
}
updateClock();
setInterval(updateClock, 1000);
