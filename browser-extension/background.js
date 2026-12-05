// via54dl 浏览器接管 —— MV3 service worker
// 监听浏览器的下载事件，把「真实请求上下文」转交本地 via54dl 引擎。

const DEFAULTS = {
  apiBase: "http://127.0.0.1:8770",
  token: "",
  enabled: true,
  minSizeMB: 1,          // 小于该体积的下载不接管，交给浏览器自己下
  skipExtensions: ["torrent"],
  autoErase: true,       // 接管后删除浏览器里的原下载记录
  notify: true,
};

async function getCfg() {
  const cfg = await chrome.storage.sync.get(DEFAULTS);
  return { ...DEFAULTS, ...cfg };
}

function apiHeaders(cfg) {
  const h = { "Content-Type": "application/json" };
  if (cfg.token) h["X-API-Token"] = cfg.token;
  return h;
}

function sizeFromItem(item) {
  // fileSize 在下载开始时常常是 -1，未知时不拦截
  return typeof item.fileSize === "number" && item.fileSize > 0 ? item.fileSize : null;
}

function extOf(name) {
  const m = /\.([a-z0-9]{1,8})(?:$|\?)/i.exec(name || "");
  return m ? m[1].toLowerCase() : "";
}

async function cookiesFor(url) {
  try {
    const list = await chrome.cookies.getAll({ url });
    if (!list || !list.length) return "";
    return list.map((c) => `${c.name}=${c.value}`).join("; ");
  } catch (e) {
    console.warn("[via54dl] 读取 Cookie 失败", e);
    return "";
  }
}

async function handoff(payload) {
  const cfg = await getCfg();
  const resp = await fetch(`${cfg.apiBase}/v1/handoff`, {
    method: "POST",
    headers: apiHeaders(cfg),
    body: JSON.stringify(payload),
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok || data.ok === false) {
    throw new Error(data.error || `HTTP ${resp.status}`);
  }
  return data.data;
}

async function badge(text, color) {
  try {
    await chrome.action.setBadgeText({ text: text || "" });
    if (color) await chrome.action.setBadgeBackgroundColor({ color });
  } catch (e) {
    /* 忽略 */
  }
}

async function refreshBadge() {
  const cfg = await getCfg();
  if (!cfg.enabled) return badge("");
  try {
    const resp = await fetch(`${cfg.apiBase}/v1/stats`, { headers: apiHeaders(cfg) });
    const data = await resp.json();
    const active = data?.data?.active_tasks ?? data?.data?.active ?? 0;
    const speed = data?.data?.speed_human || "";
    await badge(active > 0 ? String(active) : "", active > 0 ? "#2d7ff9" : undefined);
    if (active > 0) {
      await chrome.action.setTitle({ title: `via54dl 正在下载 ${active} 个任务 ${speed}` });
    } else {
      await chrome.action.setTitle({ title: "via54dl 待命" });
    }
  } catch (e) {
    await badge("!");
    await chrome.action.setBadgeBackgroundColor({ color: "#c0392b" });
    await chrome.action.setTitle({ title: "via54dl 未连接，检查控制面是否启动" });
  }
}

chrome.downloads.onCreated.addListener(async (item) => {
  const cfg = await getCfg();
  if (!cfg.enabled) return;
  if (!/^https?:/i.test(item.url || "")) return;

  const size = sizeFromItem(item);
  const minBytes = Math.max(0, cfg.minSizeMB) * 1024 * 1024;
  if (size !== null && size < minBytes) return;

  const name = item.filename || item.url.split("/").pop() || "";
  const ext = extOf(name);
  if (ext && cfg.skipExtensions.map((x) => x.trim().toLowerCase()).includes(ext)) return;

  const [cookie, tab] = await Promise.all([
    cookiesFor(item.url),
    item.tabId >= 0 ? chrome.tabs.get(item.tabId).catch(() => null) : Promise.resolve(null),
  ]);

  const payload = {
    url: item.finalUrl || item.url,
    filename: name,
    referer: item.referrer || tab?.url || "",
    cookie,
    userAgent: navigator.userAgent,
    mime: item.mime || "",
    size: size || undefined,
    source: "chrome-extension",
    headers: {},
  };

  try {
    const task = await handoff(payload);
    if (cfg.autoErase) {
      await chrome.downloads.cancel(item.id).catch(() => {});
      await chrome.downloads.erase({ id: item.id }).catch(() => {});
    }
    if (cfg.notify) {
      chrome.notifications.create({
        type: "basic",
        iconUrl: "icon128.png",
        title: "已交给 via54dl",
        message: `${payload.filename || payload.url}\n任务 ${task.id}`,
      });
    }
    refreshBadge();
  } catch (e) {
    // 接管失败时不要 cancel，浏览器会自己继续下载，用户不会丢文件
    console.warn("[via54dl] 接管失败，交由浏览器继续", e);
    await badge("!");
  }
});

chrome.runtime.onInstalled.addListener(() => {
  chrome.alarms?.create?.("via54dl-badge", { periodInMinutes: 0.5 });
  refreshBadge();
});

chrome.runtime.onStartup?.addListener(refreshBadge);

chrome.alarms?.onAlarm.addListener((a) => {
  if (a.name === "via54dl-badge") refreshBadge();
});

chrome.storage.onChanged.addListener((changes) => {
  if (Object.keys(changes).length) refreshBadge();
});
