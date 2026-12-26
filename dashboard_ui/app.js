"use strict";

const workspaceViews = [...document.querySelectorAll("[data-view]")];
const workspaceLinks = [...document.querySelectorAll("[data-view-link]")];
const workspaceTitle = document.getElementById("workspace-title");
const workspaceSubtitle = document.getElementById("workspace-subtitle");
const workspaceSubtitles = {
  trial: "OKX 实时行情 · 逐笔盈亏与风险 · 北京时间",
  board: "OKX 永续行情 · 永续模拟钱包",
  swaps: "OKX · USDT 本位永续合约",
  signals: "币安 BTCUSDT 10 分钟 · Gate BTC 5 分钟",
  research: "币安与 Gate 逐轮预测 · 宏观事件对照",
};

function showWorkspace() {
  const anchor = document.getElementById(location.hash.slice(1));
  const active = anchor?.closest("[data-view]")?.dataset.view ?? "board";
  workspaceViews.forEach(view => { view.hidden = view.dataset.view !== active; });
  workspaceLinks.forEach(link => {
    if (link.dataset.viewLink === active) {
      link.setAttribute("aria-current", "page");
      workspaceTitle.textContent = link.textContent;
    } else {
      link.removeAttribute("aria-current");
    }
  });
  document.body.dataset.page = active;
  workspaceSubtitle.textContent = workspaceSubtitles[active];
  if (anchor && !anchor.matches("[data-view]")) {
    requestAnimationFrame(() => anchor.scrollIntoView({block: "start"}));
  } else if (anchor) {
    requestAnimationFrame(() => window.scrollTo(0, 0));
  }
}

window.addEventListener("hashchange", showWorkspace);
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
