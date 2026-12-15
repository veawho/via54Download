const DEFAULTS = {
  apiBase: "http://127.0.0.1:8770",
  token: "",
  enabled: true,
  autoErase: true,
  sniffMedia: true,
  floatingButton: true,
  sniffImages: true,
};

const THEME_KEY = "via54_theme";
const PANE_KEY = "via54_popup_pane";

function resolveTheme() {
  try {
    const saved = localStorage.getItem(THEME_KEY);
    if (saved === "light" || saved === "dark") return saved;
  } catch (e) {
    /* 忽略 */
  }
  return window.matchMedia?.("(prefers-color-scheme: dark)")?.matches ? "dark" : "light";
}

function applyTheme(theme) {
  const next = theme === "dark" ? "dark" : "light";
  document.documentElement.setAttribute("data-theme", next);
}

function initTheme() {
  applyTheme(resolveTheme());
  const btn = document.getElementById("theme-toggle");
  if (!btn) return;
  btn.addEventListener("click", () => {
    const cur = document.documentElement.getAttribute("data-theme") === "dark" ? "dark" : "light";
    const next = cur === "dark" ? "light" : "dark";
    applyTheme(next);
    try {
      localStorage.setItem(THEME_KEY, next);
    } catch (e) {
      /* 忽略 */
    }
  });
}

function setActivePane(pane) {
  const valid = ["tasks", "sniffer", "settings"];
  const target = valid.includes(pane) ? pane : "tasks";
  document.querySelectorAll(".popover-tabs button[data-pane]").forEach((btn) => {
    const on = btn.getAttribute("data-pane") === target;
    btn.classList.toggle("is-active", on);
    btn.setAttribute("aria-selected", on ? "true" : "false");
  });
  valid.forEach((name) => {
    const panel = document.getElementById(`pane-${name}`);
    if (panel) panel.hidden = name !== target;
  });
  try {
    localStorage.setItem(PANE_KEY, target);
  } catch (e) {
    /* 忽略 */
  }
}

function initPaneTabs() {
  let saved = "tasks";
  try {
    saved = localStorage.getItem(PANE_KEY) || "tasks";
  } catch (e) {
    /* 忽略 */
  }
  setActivePane(saved);
  document.querySelector(".popover-tabs")?.addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-pane]");
    if (!btn) return;
    setActivePane(btn.getAttribute("data-pane"));
  });
}

function syncQuickSettings(cfg) {
  const baseEl = document.getElementById("quick-api-base");
  if (baseEl) baseEl.textContent = cfg.apiBase || DEFAULTS.apiBase;
  document.querySelectorAll("input[data-quick-opt]").forEach((el) => {
    const key = el.getAttribute("data-quick-opt");
    if (key) el.checked = cfg[key] !== false;
  });
}

function esc(s) {
  return String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
}

async function getCfg() {
  return { ...DEFAULTS, ...(await chrome.storage.sync.get(DEFAULTS)) };
}

function makeHeaders(cfg, jsonBody = false) {
  const h = {};
  if (jsonBody) h["Content-Type"] = "application/json";
  if (cfg.token) h["X-API-Token"] = cfg.token;
  return h;
}

let activeTab = null;
let allMediaItems = [];
let visibleMediaItems = [];
let activeCategory = "all";
let sortMode = "default";

function itemSizeScore(item) {
  if (item?.size && item.size > 0) return Number(item.size);
  if (item?.width > 0 && item?.height > 0) return Math.round(item.width * item.height * 0.35);
  return 0;
}

const CATEGORIES = [
  ["all", "全部"],
  ["video", "视频"],
  ["audio", "音乐"],
  ["image", "图片"],
  ["other", "其他"],
];

function renderMediaTabs() {
  const tabsEl = document.getElementById("media-tabs");
  tabsEl.innerHTML = CATEGORIES.map(([key, label]) => {
    const cnt = key === "all"
      ? allMediaItems.length
      : allMediaItems.filter((x) => (x.category || "video") === key).length;
    if (key !== "all" && cnt === 0) return "";
    return `<button type="button" class="tab ${activeCategory === key ? "on" : ""}" data-cat="${key}">${label} ${cnt}</button>`;
  }).join("");
}

function renderMediaRows() {
  const listEl = document.getElementById("media-list");
  const batchBtn = document.getElementById("batch-media");
  const baseList = activeCategory === "all"
    ? [...allMediaItems]
    : allMediaItems.filter((x) => (x.category || "video") === activeCategory);

  if (sortMode === "size_desc") {
    baseList.sort((a, b) => itemSizeScore(b) - itemSizeScore(a) || (b.ts || 0) - (a.ts || 0));
  } else if (sortMode === "size_asc") {
    baseList.sort((a, b) => itemSizeScore(a) - itemSizeScore(b) || (b.ts || 0) - (a.ts || 0));
  } else if (sortMode === "time_desc") {
    baseList.sort((a, b) => (b.ts || 0) - (a.ts || 0));
  }
  visibleMediaItems = baseList;

  batchBtn.disabled = visibleMediaItems.length === 0;
  batchBtn.textContent = visibleMediaItems.length > 1
    ? `批量下载 (${Math.min(20, visibleMediaItems.length)})`
    : "批量下载";

  if (!visibleMediaItems.length) {
    listEl.className = "media-list empty";
    listEl.textContent = allMediaItems.length
      ? "当前分类暂无资源"
      : "播放视频、音乐或浏览高清图后将自动探测";
    return;
  }

  listEl.className = "media-list";
  listEl.innerHTML = visibleMediaItems.slice(0, 20).map((item, idx) => {
    const isImg = item.category === "image";
    const badgeCls = item.kind === "hls" ? "hls" : (item.category || "");
    const thumb = isImg
      ? `<img class="thumb" src="${esc(item.url)}" referrerpolicy="no-referrer" alt="" />`
      : "";
    const dim = item.width && item.height ? `${item.width}×${item.height}` : "";
    const metaText = [dim, item.sizeHuman || (item.kind === "hls" ? "流媒体清单" : "")]
      .filter(Boolean)
      .join(" · ");

    return `
      <div class="media-row">
        ${thumb}
        <span class="badge ${esc(badgeCls)}">${esc(item.label || "MEDIA")}</span>
        <div class="media-info">
          <div class="name" title="${esc(item.url)}">${esc(item.displayName || item.filename || item.url)}</div>
          <div class="meta">${esc(metaText || item.url)}</div>
        </div>
        <button type="button" class="btn mini primary" data-dl-idx="${idx}">下载</button>
        <button type="button" class="btn mini" data-cp-idx="${idx}">复制</button>
      </div>
    `;
  }).join("");
}

async function renderMedia() {
  const titleEl = document.getElementById("media-title");
  try {
    const tabs = await chrome.tabs.query({ active: true, currentWindow: true });
    activeTab = tabs?.[0] || null;
    if (!activeTab || activeTab.id < 0) return;

    const res = await chrome.runtime.sendMessage({
      type: "via54dl-get-media",
      tabId: activeTab.id,
    });
    allMediaItems = res?.ok && Array.isArray(res.items) ? res.items : [];
    titleEl.textContent = `本页探测到的资源 (${allMediaItems.length})`;
    const mediaBadge = document.getElementById("media-count");
    if (mediaBadge) mediaBadge.textContent = allMediaItems.length > 0 ? String(allMediaItems.length) : "";
    if (activeCategory !== "all" && !allMediaItems.some((x) => x.category === activeCategory)) {
      activeCategory = "all";
    }
    renderMediaTabs();
    renderMediaRows();
  } catch (e) {
    /* 忽略 */
  }
}

async function renderTasks() {
  const cfg = await getCfg();
  document.getElementById("enabled-toggle").checked = Boolean(cfg.enabled);
  syncQuickSettings(cfg);
  const headers = makeHeaders(cfg);
  const list = document.getElementById("list");
  const pill = document.getElementById("conn-pill");
  const speedEl = document.getElementById("speed-summary");
  const tasksBadge = document.getElementById("tasks-count");

  try {
    const [dlResp, stResp] = await Promise.all([
      fetch(`${cfg.apiBase}/v1/downloads`, { headers }),
      fetch(`${cfg.apiBase}/v1/stats`, { headers }),
    ]);
    const data = await dlResp.json();
    const stData = await stResp.json().catch(() => ({}));
    pill.className = "pill ok";
    pill.textContent = "已连接";
    speedEl.textContent = stData?.data?.total_speed_human || "";

    const allTasks = data?.data?.tasks || data?.data || [];
    if (tasksBadge) tasksBadge.textContent = allTasks.length > 0 ? String(allTasks.length) : "";
    const tasks = allTasks.slice(0, 6);
    if (!tasks.length) {
      list.className = "empty";
      list.textContent = "暂无任务";
      return;
    }
    list.className = "";
    list.innerHTML = tasks
      .map((t) => {
        const pct = Math.max(0, Math.min(100, Number(t.progress || 0) * 100));
        const st = String(t.status || "");
        let actionBtn = "";
        if (st === "downloading" || st === "pending") {
          actionBtn = `<button type="button" class="btn mini" data-act="pause" data-id="${esc(t.id)}">暂停</button>`;
        } else if (st === "paused" || st === "error" || st === "canceled") {
          actionBtn = `<button type="button" class="btn mini" data-act="resume" data-id="${esc(t.id)}">继续</button>`;
        }
        return `<div class="task">
          <div class="task-top">
            <div class="name">${esc((t.out_path || t.url || "").split(/[\\/]/).pop())}</div>
            ${actionBtn}
          </div>
          <div class="meta">${esc(st)} · ${esc(t.speed_human || "")} · ${pct.toFixed(0)}%</div>
          <div class="bar"><i style="width:${pct}%"></i></div>
        </div>`;
      })
      .join("");
  } catch (e) {
    pill.className = "pill err";
    pill.textContent = "未连接";
    speedEl.textContent = "";
    if (tasksBadge) tasksBadge.textContent = "";
    list.className = "empty";
    list.textContent = `未连接主程序控制面（${e.message}）`;
  }
}

document.getElementById("enabled-toggle").addEventListener("change", async (e) => {
  await chrome.storage.sync.set({ enabled: Boolean(e.target.checked) });
  chrome.runtime.sendMessage?.({ type: "via54dl-refresh" });
  renderTasks();
});

document.getElementById("show-ui").addEventListener("click", async () => {
  const cfg = await getCfg();
  const hint = document.getElementById("hint");
  try {
    const resp = await fetch(`${cfg.apiBase}/v1/ui/show`, {
      method: "POST",
      headers: makeHeaders(cfg, true),
      body: JSON.stringify({ action: "show" }),
    });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    hint.textContent = "已唤起桌面主窗口";
  } catch (e) {
    hint.textContent = "未检测到主程序运行";
  }
});

document.getElementById("media-tabs").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-cat]");
  if (!btn) return;
  activeCategory = btn.getAttribute("data-cat") || "all";
  renderMediaTabs();
  renderMediaRows();
});

document.getElementById("media-sort").addEventListener("change", (e) => {
  sortMode = e.target.value || "default";
  renderMediaRows();
});

document.getElementById("batch-media").addEventListener("click", async () => {
  if (!visibleMediaItems.length) return;
  const batchBtn = document.getElementById("batch-media");
  const hint = document.getElementById("hint");
  batchBtn.disabled = true;
  const res = await chrome.runtime.sendMessage({
    type: "via54dl-download-batch",
    tabId: activeTab?.id,
    items: visibleMediaItems.slice(0, 20),
  });
  hint.textContent = res?.ok ? `已批量投递 ${res.submitted} 个任务` : `批量投递失败`;
  renderTasks();
});

document.getElementById("clear-media").addEventListener("click", async () => {
  if (!activeTab || activeTab.id < 0) return;
  await chrome.runtime.sendMessage({ type: "via54dl-clear-media", tabId: activeTab.id });
  renderMedia();
});

document.getElementById("media-list").addEventListener("click", async (e) => {
  const dlBtn = e.target.closest("button[data-dl-idx]");
  const hint = document.getElementById("hint");
  if (dlBtn) {
    const item = visibleMediaItems[Number(dlBtn.getAttribute("data-dl-idx"))];
    if (!item) return;
    dlBtn.disabled = true;
    dlBtn.textContent = "投递中";
    const res = await chrome.runtime.sendMessage({
      type: "via54dl-download-media",
      tabId: activeTab?.id,
      media: { ...item, title: item.title || activeTab?.title || "" },
    });
    if (res?.ok) {
      dlBtn.textContent = "已加入";
      hint.textContent = `已加入：${item.displayName || item.filename || "资源"}`;
      renderTasks();
    } else {
      dlBtn.disabled = false;
      dlBtn.textContent = "下载";
      hint.textContent = `投递失败：${res?.error || "请检查主程序"}`;
    }
    return;
  }
  const cpBtn = e.target.closest("button[data-cp-idx]");
  if (cpBtn) {
    const item = visibleMediaItems[Number(cpBtn.getAttribute("data-cp-idx"))];
    if (!item) return;
    try {
      await navigator.clipboard.writeText(item.url);
      hint.textContent = "已复制资源链接";
    } catch (err) {
      hint.textContent = "复制失败";
    }
  }
});

document.getElementById("list").addEventListener("click", async (e) => {
  const btn = e.target.closest("button[data-act]");
  if (!btn) return;
  const id = btn.getAttribute("data-id");
  const act = btn.getAttribute("data-act");
  if (!id || !act) return;
  btn.disabled = true;
  const cfg = await getCfg();
  try {
    await fetch(`${cfg.apiBase}/v1/downloads/${encodeURIComponent(id)}/${act}`, {
      method: "POST",
      headers: makeHeaders(cfg, true),
      body: "{}",
    });
  } catch (err) {
    /* 忽略 */
  }
  renderTasks();
});

document.getElementById("open-options").addEventListener("click", (e) => {
  e.preventDefault();
  chrome.runtime.openOptionsPage();
});

const openOptionsRow = document.getElementById("open-options-row");
if (openOptionsRow) {
  openOptionsRow.addEventListener("click", () => chrome.runtime.openOptionsPage());
  openOptionsRow.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      chrome.runtime.openOptionsPage();
    }
  });
}

document.querySelectorAll("input[data-quick-opt]").forEach((el) => {
  el.addEventListener("change", async (e) => {
    const key = e.target.getAttribute("data-quick-opt");
    if (!key) return;
    await chrome.storage.sync.set({ [key]: Boolean(e.target.checked) });
    chrome.runtime.sendMessage?.({ type: "via54dl-refresh" });
    const hint = document.getElementById("hint");
    if (hint) hint.textContent = "已更新扩展偏好";
  });
});

initTheme();
initPaneTabs();
renderMedia();
renderTasks();
setInterval(() => {
  renderMedia();
  renderTasks();
}, 2000);
