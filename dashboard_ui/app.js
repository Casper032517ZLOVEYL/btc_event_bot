"use strict";

const workspaceViews = [...document.querySelectorAll("[data-view]")];
const workspaceLinks = [...document.querySelectorAll("[data-view-link]")];
const workspaceTitle = document.getElementById("workspace-title");
const workspaceSubtitle = document.getElementById("workspace-subtitle");
const workspaceSubtitles = {
  simulation: "Gate 盘中模拟 · 双钱包",
  research: "Gate 官方结算、走步收益和逐轮预测",
};

function showWorkspace() {
  const anchor = document.getElementById(location.hash.slice(1));
  const active = anchor?.closest("[data-view]")?.dataset.view ?? "simulation";
  workspaceViews.forEach(view => { view.hidden = view.dataset.view !== active; });
  workspaceLinks.forEach(link => {
    if (link.dataset.viewLink === active) {
      link.setAttribute("aria-current", "page");
      workspaceTitle.textContent = link.textContent;
    } else {
      link.removeAttribute("aria-current");
    }
  });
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
