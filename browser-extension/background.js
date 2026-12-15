// via54dl 浏览器接管 + 网页视频/音乐/图片/附件嗅探 —— MV3 service worker

const DEFAULTS = {
  apiBase: "http://127.0.0.1:8770",
  token: "",
  enabled: true,
  minSizeMB: 1,          // 小于该体积的常规下载不自动拦截
  skipExtensions: ["torrent"],
  autoErase: true,       // 接管后删除浏览器里的原下载记录
  notify: true,
  sniffMedia: true,      // 启用网页视频/音频流嗅探
  floatingButton: true,  // 在视频页展示类 IDM 悬浮下载按钮
  sniffImages: true,     // 同时探测高清图片与附件
  minImageKB: 25,        // 图片最小探测体积（KB）
};

const MIME_EXT_MAP = {
  "video/mp4": "mp4",
  "video/webm": "webm",
  "video/x-matroska": "mkv",
  "video/quicktime": "mov",
  "video/x-flv": "flv",
  "video/x-msvideo": "avi",
  "audio/mpeg": "mp3",
  "audio/mp3": "mp3",
  "audio/mp4": "m4a",
  "audio/x-m4a": "m4a",
  "audio/flac": "flac",
  "audio/ogg": "ogg",
  "audio/wav": "wav",
  "audio/x-wav": "wav",
  "audio/aac": "aac",
  "image/jpeg": "jpg",
  "image/jpg": "jpg",
  "image/png": "png",
  "image/webp": "webp",
  "image/gif": "gif",
  "image/avif": "avif",
  "image/bmp": "bmp",
  "image/svg+xml": "svg",
  "application/pdf": "pdf",
};

const SITE_SUFFIX_RE = /(?:_哔哩哔哩_bilibili|\s*[-_—|]\s*(?:哔哩哔哩|bilibili|YouTube|网易云音乐|QQ音乐|酷狗音乐|酷我音乐|爱奇艺|腾讯视频|优酷|芒果TV|知乎|抖音|小红书|AcFun|西瓜视频|微博视频))\s*$/i;
const GENERIC_STEMS = new Set([
  "master", "index", "playlist", "chunklist", "manifest", "play", "stream",
  "video", "audio", "media", "playback", "getfile", "download", "file", "blob",
  "v", "a", "hls", "dash", "default", "unnamed",
]);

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
  return typeof item.fileSize === "number" && item.fileSize > 0 ? item.fileSize : null;
}

function extOf(name) {
  const clean = String(name || "").split(/[?#]/)[0];
  const m = /\.([a-z0-9]{1,8})$/i.exec(clean);
  return m ? m[1].toLowerCase() : "";
}

function baseFilename(raw) {
  if (!raw) return "";
  try {
    raw = decodeURIComponent(String(raw));
  } catch (e) {
    raw = String(raw);
  }
  return raw.split(/[\\/]/).pop().split("?")[0].split("#")[0] || "";
}

function sanitizeFilePart(raw) {
  return String(raw || "")
    .replace(/[\\/:*?"<>|\x00-\x1f]+/g, "_")
    .replace(/\s+/g, " ")
    .replace(SITE_SUFFIX_RE, "")
    .trim()
    .slice(0, 96);
}

function isGenericFilename(filename) {
  const clean = baseFilename(filename);
  if (!clean) return true;
  const stem = clean.replace(/\.[a-z0-9]{1,8}$/i, "").toLowerCase();
  if (!stem || GENERIC_STEMS.has(stem)) return true;
  if (/^[0-9a-f_-]{12,}$/i.test(stem) || /^\d+$/.test(stem)) return true;
  return false;
}

function humanSize(bytes) {
  if (!bytes || bytes <= 0) return "";
  const units = ["B", "KB", "MB", "GB"];
  let v = Number(bytes);
  let i = 0;
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024;
    i += 1;
  }
  return `${v.toFixed(i >= 2 ? 1 : 0)} ${units[i]}`;
}

async function cookiesFor(url, extraUrl = "") {
  const pairs = new Map();
  for (const target of [url, extraUrl].filter(Boolean)) {
    try {
      const list = await chrome.cookies.getAll({ url: target });
      for (const c of list || []) {
        if (!pairs.has(c.name)) pairs.set(c.name, c.value);
      }
    } catch (e) {
      /* 忽略 */
    }
  }
  if (!pairs.size) return "";
  return Array.from(pairs.entries())
    .map(([k, v]) => `${k}=${v}`)
    .join("; ");
}

async function handoff(payload, timeoutMs = 4000) {
  const cfg = await getCfg();
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const resp = await fetch(`${cfg.apiBase}/v1/handoff`, {
      method: "POST",
      headers: apiHeaders(cfg),
      body: JSON.stringify(payload),
      signal: controller.signal,
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || data.ok === false) {
      throw new Error(data.error || `HTTP ${resp.status}`);
    }
    return data.data;
  } finally {
    clearTimeout(timer);
  }
}

async function badge(text, color) {
  try {
    await chrome.action.setBadgeText({ text: text || "" });
    if (color) await chrome.action.setBadgeBackgroundColor({ color });
  } catch (e) {
    /* 忽略 */
  }
}

function notifyUser(title, message) {
  try {
    chrome.notifications.create({
      type: "basic",
      iconUrl: "icon128.png",
      title,
      message,
    }, () => {
      void chrome.runtime.lastError;
    });
  } catch (e) {
    /* 忽略 */
  }
}

// ---------------- 多元素嗅探与标题映射 ----------------
const _tabMedia = new Map();      // tabId -> Map<dedupeKey, item>
const _tabUrl = new Map();        // tabId -> basePageUrl (without #hash)
const _tabMeta = new Map();       // tabId -> { title, videoTitle, audioTitle, pageTitle, artist, url }
const _reqHeaders = new Map();    // requestId -> { headers, ts, initiator }

const VIDEO_EXTS = new Set(["mp4", "m4v", "webm", "mkv", "mov", "flv", "avi"]);
const AUDIO_EXTS = new Set(["mp3", "m4a", "aac", "flac", "wav", "ogg", "opus"]);
const IMAGE_EXTS = new Set(["jpg", "jpeg", "png", "webp", "gif", "avif", "bmp", "svg"]);
const OTHER_EXTS = new Set(["pdf", "epub", "zip", "rar", "7z", "tar", "gz", "docx", "xlsx", "pptx", "srt", "vtt", "ass", "lrc"]);
const SEGMENT_EXTS = new Set(["ts", "m4s", "m4f", "cmfv", "cmfa"]);

function stripHash(url) {
  return String(url || "").split("#")[0];
}

function normalizeMediaKey(url) {
  try {
    const u = new URL(url);
    for (const p of ["range", "bytestart", "byteend", "rn", "rbuf"]) {
      u.searchParams.delete(p);
    }
    return u.toString();
  } catch (e) {
    return String(url || "");
  }
}

function headerValue(headers, name) {
  const low = name.toLowerCase();
  for (const h of headers || []) {
    if ((h.name || "").toLowerCase() === low) return h.value || "";
  }
  return "";
}

function parseContentDispositionFilename(headers) {
  const cd = headerValue(headers, "content-disposition");
  if (!cd) return "";
  const star = /filename\*\s*=\s*(?:UTF-8''|utf-8'')?([^;\r\n]+)/i.exec(cd);
  if (star) {
    try {
      return baseFilename(decodeURIComponent(star[1].trim().replace(/^["']|["']$/g, "")));
    } catch (e) {
      return baseFilename(star[1].trim().replace(/^["']|["']$/g, ""));
    }
  }
  const plain = /filename\s*=\s*"([^"]+)"|filename\s*=\s*([^;\r\n]+)/i.exec(cd);
  if (plain) return baseFilename((plain[1] || plain[2] || "").trim());
  return "";
}

function parseMediaSize(headers) {
  const cr = headerValue(headers, "content-range");
  const m = /\/(\d+)\s*$/i.exec(cr);
  if (m) {
    const total = Number(m[1]);
    if (Number.isFinite(total) && total > 0) return total;
  }
  const cl = Number(headerValue(headers, "content-length"));
  return Number.isFinite(cl) && cl > 0 ? cl : null;
}

function extractFormatHint(url) {
  try {
    const u = new URL(url);
    for (const k of ["format", "fmt", "f", "ext"]) {
      const v = (u.searchParams.get(k) || "").toLowerCase();
      if (IMAGE_EXTS.has(v) || VIDEO_EXTS.has(v) || AUDIO_EXTS.has(v)) {
        return v === "jpeg" ? "jpg" : v;
      }
    }
  } catch (e) {
    /* 忽略 */
  }
  return "";
}

function classifyMedia(url, mime, size, fromDom, cfg) {
  if (!/^https?:/i.test(url || "")) return null;
  if (/^https?:\/\/(?:127\.0\.0\.1|localhost)(?::|\/|$)/i.test(url)) return null;

  const lowMime = String(mime || "").split(";")[0].trim().toLowerCase();
  const ext = extOf(baseFilename(url)) || extractFormatHint(url);

  if (ext === "m3u8" || ext === "m3u" || lowMime.includes("mpegurl")) {
    return { category: "video", kind: "hls", label: "HLS", extHint: "ts" };
  }
  if (ext === "mpd" || lowMime.includes("dash+xml")) {
    return { category: "video", kind: "dash", label: "DASH", extHint: "mpd" };
  }

  // 忽略零碎分片，只有大于 5MB 时视为独立视频流
  if (SEGMENT_EXTS.has(ext) || lowMime === "video/mp2t") {
    if (!fromDom && size !== null && size >= 5 * 1024 * 1024) {
      return { category: "video", kind: "video", label: (ext || "TS").toUpperCase(), extHint: ext || "ts" };
    }
    return null;
  }

  if (lowMime.startsWith("video/") || VIDEO_EXTS.has(ext)) {
    if (!fromDom && size !== null && size < 64 * 1024) return null;
    const hint = VIDEO_EXTS.has(ext) ? ext : (MIME_EXT_MAP[lowMime] || "mp4");
    return { category: "video", kind: "video", label: hint.toUpperCase(), extHint: hint };
  }

  if (lowMime.startsWith("audio/") || AUDIO_EXTS.has(ext)) {
    if (!fromDom && size !== null && size < 24 * 1024) return null;
    const hint = AUDIO_EXTS.has(ext) ? ext : (MIME_EXT_MAP[lowMime] || "mp3");
    return { category: "audio", kind: "audio", label: hint.toUpperCase(), extHint: hint };
  }

  if (cfg.sniffImages && (lowMime.startsWith("image/") || IMAGE_EXTS.has(ext))) {
    if (/favicon|\/1x1\b|pixel|beacon/i.test(url)) return null;
    const minImgBytes = Math.max(1, Number(cfg.minImageKB ?? 25)) * 1024;
    if (!fromDom && size !== null && size < minImgBytes) return null;
    const hint = IMAGE_EXTS.has(ext) ? (ext === "jpeg" ? "jpg" : ext) : (MIME_EXT_MAP[lowMime] || "jpg");
    return { category: "image", kind: "image", label: hint.toUpperCase(), extHint: hint };
  }

  if (cfg.sniffImages && (
    lowMime === "application/pdf" ||
    lowMime === "text/vtt" ||
    lowMime === "application/x-subrip" ||
    OTHER_EXTS.has(ext)
  )) {
    const hint = OTHER_EXTS.has(ext) ? ext : (MIME_EXT_MAP[lowMime] || "pdf");
    return { category: "other", kind: "other", label: hint.toUpperCase(), extHint: hint };
  }

  return null;
}

function resolveNames(entry, meta, fallbackTabTitle = "") {
  const urlBase = baseFilename(entry.url);
  const cdName = entry.cdFilename || "";
  const urlExt = extOf(urlBase);
  const lowMime = String(entry.mime || "").split(";")[0].trim().toLowerCase();
  const ext = (
    extOf(cdName) ||
    (urlExt && urlExt !== "m3u8" && urlExt !== "m3u" ? urlExt : "") ||
    MIME_EXT_MAP[lowMime] ||
    entry.extHint ||
    "bin"
  );

  // 1. 服务端明确给出的非泛化 Content-Disposition 文件名
  if (cdName && !isGenericFilename(cdName)) {
    const clean = sanitizeFilePart(cdName);
    const out = extOf(clean) ? clean : `${clean}.${ext}`;
    return { displayName: out, filename: out };
  }

  // 2. 元素级语义标题（如音乐曲目、图片 alt、链接文案）
  const elemTitle = sanitizeFilePart(entry.elementTitle || "");
  if (elemTitle && !isGenericFilename(elemTitle)) {
    const out = extOf(elemTitle) ? elemTitle : `${elemTitle}.${ext}`;
    return { displayName: out, filename: out };
  }

  // 3. URL 本身具有语义文件名（排除 master.m3u8 / index.m3u8 / hex / 纯数字）
  if (urlBase && !isGenericFilename(urlBase)) {
    const stem = sanitizeFilePart(urlBase.replace(/\.[a-z0-9]{1,8}$/i, ""));
    if (stem) {
      const out = `${stem}.${ext}`;
      return { displayName: out, filename: out };
    }
  }

  // 4. 页面精确标题（JSON-LD / og:title / h1 / 清洗后的 document.title）
  let pageStem = "";
  if (entry.category === "audio") {
    pageStem = sanitizeFilePart(meta?.audioTitle || meta?.title || fallbackTabTitle);
  } else if (entry.category === "video") {
    pageStem = sanitizeFilePart(meta?.videoTitle || meta?.title || fallbackTabTitle);
  } else {
    pageStem = sanitizeFilePart(meta?.pageTitle || meta?.title || fallbackTabTitle);
  }
  if (pageStem) {
    const out = `${pageStem}.${ext}`;
    return { displayName: out, filename: out };
  }

  const fallback = urlBase || `media.${ext}`;
  return { displayName: fallback, filename: fallback };
}

async function persistTabMedia() {
  try {
    if (!chrome.storage?.session) return;
    const dump = {};
    for (const [tid, m] of _tabMedia.entries()) {
      dump[String(tid)] = Array.from(m.values());
    }
    await chrome.storage.session.set({ via54dl_tab_media: dump });
  } catch (e) {
    /* 忽略 */
  }
}

async function hydrateTabMediaIfEmpty() {
  if (_tabMedia.size > 0 || !chrome.storage?.session) return;
  try {
    const res = await chrome.storage.session.get("via54dl_tab_media");
    const dump = res?.via54dl_tab_media || {};
    for (const [tidStr, arr] of Object.entries(dump)) {
      const tid = Number(tidStr);
      if (!Number.isFinite(tid) || !Array.isArray(arr)) continue;
      const m = new Map();
      for (const item of arr) {
        if (item?.key) m.set(item.key, item);
      }
      if (m.size) _tabMedia.set(tid, m);
    }
  } catch (e) {
    /* 忽略 */
  }
}

function imageSortScore(item) {
  if (item?.size && item.size > 0) return Number(item.size);
  if (item?.width > 0 && item?.height > 0) return Math.round(item.width * item.height * 0.35);
  return 0;
}

function getTabMediaList(tabId) {
  const m = _tabMedia.get(tabId);
  if (!m) return [];
  const rank = { hls: 0, video: 1, dash: 2, audio: 3, image: 4, other: 5 };
  return Array.from(m.values()).sort((a, b) => {
    const ra = rank[a.kind] ?? 9;
    const rb = rank[b.kind] ?? 9;
    if (ra !== rb) return ra - rb;
    if (a.category === "image" && b.category === "image") {
      const sa = imageSortScore(a);
      const sb = imageSortScore(b);
      if (sb !== sa) return sb - sa;
      const areaDiff = ((b.width || 0) * (b.height || 0)) - ((a.width || 0) * (a.height || 0));
      if (areaDiff !== 0) return areaDiff;
    }
    return (b.ts || 0) - (a.ts || 0);
  });
}

function broadcastTabMedia(tabId) {
  if (tabId < 0) return;
  const items = getTabMediaList(tabId);
  getCfg().then((cfg) => {
    chrome.tabs.sendMessage(tabId, {
      type: "via54dl-media-updated",
      items,
      floatingButton: Boolean(cfg.sniffMedia && cfg.floatingButton),
    }, () => {
      void chrome.runtime.lastError;
    });
  });
}

function retitleTabItems(tabId) {
  const m = _tabMedia.get(tabId);
  if (!m || !m.size) return;
  const meta = _tabMeta.get(tabId);
  if (!meta) return;
  let changed = false;
  for (const [k, item] of m.entries()) {
    const names = resolveNames(item, meta, meta.title || "");
    if (names.displayName !== item.displayName || names.filename !== item.filename) {
      m.set(k, { ...item, ...names });
      changed = true;
    }
  }
  if (changed) {
    persistTabMedia();
    broadcastTabMedia(tabId);
  }
}

function trimTabBucket(m) {
  const caps = { video: 25, audio: 25, image: 40, other: 12 };
  for (const [cat, limit] of Object.entries(caps)) {
    const entries = Array.from(m.entries()).filter(([, v]) => (v.category || "video") === cat);
    if (entries.length > limit) {
      entries.slice(0, entries.length - limit).forEach(([k]) => m.delete(k));
    }
  }
  while (m.size > 80) {
    m.delete(m.keys().next().value);
  }
}

function recordMedia(tabId, entry, tabTitle = "") {
  if (tabId < 0) return false;
  let m = _tabMedia.get(tabId);
  if (!m) {
    m = new Map();
    _tabMedia.set(tabId, m);
  }
  const key = normalizeMediaKey(entry.url);
  const existing = m.get(key);
  const meta = _tabMeta.get(tabId);
  const mergedInput = {
    url: entry.url,
    category: entry.category || existing?.category || "video",
    kind: entry.kind,
    label: entry.label,
    extHint: entry.extHint,
    mime: entry.mime || existing?.mime || "",
    cdFilename: entry.cdFilename || existing?.cdFilename || "",
    elementTitle: entry.elementTitle || existing?.elementTitle || "",
  };
  const names = resolveNames(mergedInput, meta, tabTitle || meta?.title || "");

  m.set(key, {
    key,
    ...mergedInput,
    displayName: names.displayName,
    filename: names.filename,
    size: entry.size || existing?.size || null,
    sizeHuman: humanSize(entry.size || existing?.size || 0),
    width: entry.width || existing?.width || 0,
    height: entry.height || existing?.height || 0,
    referer: entry.referer || existing?.referer || "",
    headers: { ...(existing?.headers || {}), ...(entry.headers || {}) },
    ts: Date.now(),
  });
  trimTabBucket(m);
  persistTabMedia();
  broadcastTabMedia(tabId);
  refreshBadge();
  return true;
}

if (chrome.webRequest?.onBeforeSendHeaders) {
  const onSend = (details) => {
    if (details.tabId < 0) return;
    const picked = {};
    for (const h of details.requestHeaders || []) {
      const low = (h.name || "").toLowerCase();
      if (low === "referer" || low === "origin" || low === "user-agent" || low === "authorization") {
        picked[h.name] = h.value || "";
      }
    }
    _reqHeaders.set(details.requestId, {
      headers: picked,
      initiator: details.initiator || details.documentUrl || "",
      ts: Date.now(),
    });
    if (_reqHeaders.size > 384) {
      _reqHeaders.delete(_reqHeaders.keys().next().value);
    }
  };
  const filter = {
    urls: ["http://*/*", "https://*/*"],
    types: ["media", "xmlhttprequest", "other", "object", "sub_frame", "image"],
  };
  try {
    chrome.webRequest.onBeforeSendHeaders.addListener(
      onSend, filter, ["requestHeaders", "extraHeaders"]
    );
  } catch (e) {
    chrome.webRequest.onBeforeSendHeaders.addListener(
      onSend, filter, ["requestHeaders"]
    );
  }
}

if (chrome.webRequest?.onResponseStarted) {
  chrome.webRequest.onResponseStarted.addListener(async (details) => {
    const cfg = await getCfg();
    if (!cfg.sniffMedia) return;
    if (details.tabId < 0 || details.statusCode >= 400) return;

    const mime = headerValue(details.responseHeaders, "content-type");
    const size = parseMediaSize(details.responseHeaders);
    const meta = classifyMedia(details.url, mime, size, false, cfg);
    if (!meta) return;

    const reqInfo = _reqHeaders.get(details.requestId);
    _reqHeaders.delete(details.requestId);
    const hdrs = reqInfo?.headers || {};
    const referer = hdrs.Referer || hdrs.referer || reqInfo?.initiator || "";
    const cdFilename = parseContentDispositionFilename(details.responseHeaders);
    const tab = await chrome.tabs.get(details.tabId).catch(() => null);

    recordMedia(details.tabId, {
      url: details.url,
      category: meta.category,
      kind: meta.kind,
      label: meta.label,
      extHint: meta.extHint,
      mime,
      size,
      cdFilename,
      referer,
      headers: hdrs,
    }, tab?.title || "");
  }, {
    urls: ["http://*/*", "https://*/*"],
    types: ["media", "xmlhttprequest", "other", "object", "sub_frame", "image"],
  }, ["responseHeaders"]);
}

async function refreshBadge() {
  const cfg = await getCfg();
  await hydrateTabMediaIfEmpty();

  let activeTabMediaCount = 0;
  try {
    const tabs = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
    if (tabs?.[0]?.id >= 0) {
      activeTabMediaCount = getTabMediaList(tabs[0].id).length;
    }
  } catch (e) {
    /* 忽略 */
  }

  if (!cfg.enabled) {
    await badge(activeTabMediaCount > 0 ? `V${activeTabMediaCount}` : "OFF", "#7f8c8d");
    await chrome.action.setTitle({ title: "via54dl 自动接管已暂停（仍可手动下载探测媒体）" });
    return;
  }

  try {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 2500);
    const resp = await fetch(`${cfg.apiBase}/v1/stats`, {
      headers: apiHeaders(cfg),
      signal: controller.signal,
    }).finally(() => clearTimeout(timer));
    const data = await resp.json();
    const active = data?.data?.active_tasks ?? data?.data?.active ?? 0;
    const speed = data?.data?.total_speed_human || data?.data?.speed_human || "";
    if (active > 0) {
      await badge(String(active), "#2d7ff9");
      await chrome.action.setTitle({ title: `via54dl 正在下载 ${active} 个任务 ${speed}`.trim() });
    } else if (activeTabMediaCount > 0) {
      await badge(String(activeTabMediaCount), "#1e8449");
      await chrome.action.setTitle({ title: `via54dl 本页已探测 ${activeTabMediaCount} 个可下载资源` });
    } else {
      await badge("");
      await chrome.action.setTitle({ title: "via54dl 待命（后台服务在线）" });
    }
  } catch (e) {
    await badge("!", "#c0392b");
    await chrome.action.setTitle({ title: "via54dl 未连接，检查主程序是否在后台运行" });
  }
}

// ---------------- 常规文件下载接管 ----------------
const _inFlightIds = new Set();

async function handleDownloadDetermine(item, suggest) {
  let suggested = false;
  const finish = () => {
    if (!suggested) {
      suggested = true;
      try {
        suggest();
      } catch (e) {
        /* 忽略 */
      }
    }
  };

  if (_inFlightIds.has(item.id)) {
    finish();
    return;
  }
  _inFlightIds.add(item.id);
  try {
    const cfg = await getCfg();
    const targetUrl = item.finalUrl || item.url || "";
    if (!cfg.enabled || !/^https?:/i.test(targetUrl)) {
      finish();
      return;
    }

    const size = sizeFromItem(item);
    const minBytes = Math.max(0, cfg.minSizeMB) * 1024 * 1024;
    if (size !== null && size < minBytes) {
      finish();
      return;
    }

    const name = baseFilename(item.filename) || baseFilename(targetUrl) || "download.bin";
    const ext = extOf(name);
    if (ext && cfg.skipExtensions.map((x) => x.trim().toLowerCase()).includes(ext)) {
      finish();
      return;
    }

    const [cookie, tab] = await Promise.all([
      cookiesFor(targetUrl, item.referrer || ""),
      item.tabId >= 0 ? chrome.tabs.get(item.tabId).catch(() => null) : Promise.resolve(null),
    ]);

    const payload = {
      url: targetUrl,
      filename: name,
      referer: item.referrer || tab?.url || "",
      cookie,
      userAgent: navigator.userAgent,
      mime: item.mime || "",
      size: size || undefined,
      source: "chrome-extension",
      headers: {},
    };

    const task = await handoff(payload, 3000);
    finish();
    if (cfg.autoErase) {
      await chrome.downloads.cancel(item.id).catch(() => {});
      await chrome.downloads.erase({ id: item.id }).catch(() => {});
    }
    if (cfg.notify) {
      notifyUser("已交给 via54dl", `${payload.filename || payload.url}\n任务 ${task.id}`);
    }
    refreshBadge();
  } catch (e) {
    finish();
    console.warn("[via54dl] 接管失败，交由浏览器继续", e);
    await badge("!", "#c0392b");
  } finally {
    _inFlightIds.delete(item.id);
  }
}

chrome.downloads.onDeterminingFilename.addListener((item, suggest) => {
  handleDownloadDetermine(item, suggest);
  return true;
});

function setupContextMenus() {
  if (!chrome.contextMenus) return;
  try {
    chrome.contextMenus.removeAll(() => {
      void chrome.runtime.lastError;
      const items = [
        { id: "via54dl-download-link", title: "使用 via54dl 下载链接", contexts: ["link"] },
        { id: "via54dl-download-image", title: "使用 via54dl 下载图片", contexts: ["image"] },
        { id: "via54dl-download-video", title: "使用 via54dl 下载视频", contexts: ["video"] },
        { id: "via54dl-download-audio", title: "使用 via54dl 下载音频", contexts: ["audio"] },
      ];
      for (const it of items) {
        chrome.contextMenus.create(it, () => {
          void chrome.runtime.lastError;
        });
      }
    });
  } catch (e) {
    /* 忽略 */
  }
}

async function probeUrl(url, headers = {}, timeoutMs = 3500) {
  const cfg = await getCfg();
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const resp = await fetch(`${cfg.apiBase}/v1/probe`, {
      method: "POST",
      headers: apiHeaders(cfg),
      body: JSON.stringify({ url, headers }),
      signal: controller.signal,
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok || data.ok === false) return null;
    return data.data || null;
  } catch (e) {
    return null;
  } finally {
    clearTimeout(timer);
  }
}

chrome.contextMenus?.onClicked.addListener(async (info, tab) => {
  const tabId = tab?.id ?? -1;
  const pageTitle = tab?.title || "";
  const referer = info.pageUrl || tab?.url || "";
  const cfg = await getCfg();

  try {
    if (info.menuItemId === "via54dl-download-link" && info.linkUrl && /^https?:/i.test(info.linkUrl)) {
      const linkExt = extOf(baseFilename(info.linkUrl));
      // 链接包裹图片/音视频且链接本身无文件扩展名时，优先下载实际嵌入的媒体资源
      if (
        !linkExt &&
        ["image", "video", "audio"].includes(info.mediaType) &&
        info.srcUrl &&
        /^https?:/i.test(info.srcUrl)
      ) {
        await submitDetectedMedia({
          url: info.srcUrl,
          category: info.mediaType,
          referer,
          title: pageTitle,
        }, tab, { notify: cfg.notify });
        return;
      }

      const cookie = await cookiesFor(info.linkUrl, referer);
      let probedMime = "";
      if (!linkExt) {
        const probe = await probeUrl(info.linkUrl, {
          Cookie: cookie,
          Referer: referer,
          "User-Agent": navigator.userAgent,
        });
        probedMime = String(probe?.content_type || "").split(";")[0].trim().toLowerCase();
        if (probedMime.startsWith("text/html")) {
          notifyUser(
            "该链接指向网页 (HTML)",
            "并非媒体或压缩包文件，请改用右键「使用 via54dl 下载图片/视频」或从扩展弹窗选择探测到的资源"
          );
          return;
        }
      }

      const task = await handoff({
        url: info.linkUrl,
        filename: baseFilename(info.linkUrl) || undefined,
        referer,
        cookie,
        mime: probedMime,
        userAgent: navigator.userAgent,
        source: "chrome-context-menu",
        headers: {},
      }, 4000);
      if (cfg.notify) notifyUser("已加入 via54dl", `${task.out_path?.split(/[\\/]/).pop() || baseFilename(info.linkUrl) || info.linkUrl}\n任务 ${task.id}`);
      refreshBadge();
      return;
    }

    if (info.menuItemId === "via54dl-download-image" && info.srcUrl && /^https?:/i.test(info.srcUrl)) {
      const names = resolveNames({
        url: info.srcUrl, category: "image", extHint: "jpg",
      }, _tabMeta.get(tabId), pageTitle);
      const task = await submitDetectedMedia({
        url: info.srcUrl, category: "image", filename: names.filename, referer,
      }, tab, { notify: cfg.notify });
      if (cfg.notify && task) refreshBadge();
      return;
    }

    if (info.menuItemId === "via54dl-download-video" || info.menuItemId === "via54dl-download-audio") {
      const wantCat = info.menuItemId === "via54dl-download-audio" ? "audio" : "video";
      if (info.srcUrl && /^https?:/i.test(info.srcUrl)) {
        await submitDetectedMedia({
          url: info.srcUrl, category: wantCat, referer, title: pageTitle,
        }, tab, { notify: cfg.notify });
        return;
      }
      await hydrateTabMediaIfEmpty();
      const cand = getTabMediaList(tabId).find((x) => x.category === wantCat)
        || getTabMediaList(tabId)[0];
      if (!cand) {
        notifyUser("via54dl 未捕获到流", "请先点击播放后再试，或从右上角扩展弹窗选择资源");
        return;
      }
      await submitDetectedMedia(cand, tab, { notify: cfg.notify });
    }
  } catch (e) {
    await badge("!", "#c0392b");
    notifyUser("via54dl 投递失败", e.message || String(e));
  }
});

// ---------------- Tab 生命周期 & 消息路由 ----------------
chrome.tabs.onRemoved.addListener((tabId) => {
  if (_tabMedia.delete(tabId)) persistTabMedia();
  _tabUrl.delete(tabId);
  _tabMeta.delete(tabId);
});

chrome.tabs.onUpdated.addListener((tabId, changeInfo) => {
  if (!changeInfo.url) return;
  const next = stripHash(changeInfo.url);
  const prev = _tabUrl.get(tabId);
  if (prev && prev !== next) {
    _tabMedia.delete(tabId);
    _tabMeta.delete(tabId);
    persistTabMedia();
    refreshBadge();
  }
  _tabUrl.set(tabId, next);
});

chrome.tabs.onActivated.addListener(() => {
  refreshBadge();
});

async function submitDetectedMedia(media, tab, opts = {}) {
  const targetUrl = media.url;
  const tabId = tab?.id ?? -1;
  const referer = media.referer || tab?.url || "";
  const cookie = await cookiesFor(targetUrl, referer);
  const meta = tabId >= 0 ? _tabMeta.get(tabId) : null;
  const resolved = resolveNames({
    url: targetUrl,
    category: media.category || "video",
    extHint: media.extHint,
    mime: media.mime || "",
    cdFilename: media.cdFilename || "",
    elementTitle: media.elementTitle || media.title || "",
  }, meta, media.title || tab?.title || "");

  const filename = media.filename && !isGenericFilename(media.filename)
    ? media.filename
    : resolved.filename;

  const extra = { ...(media.headers || {}) };
  delete extra.Cookie;
  delete extra.cookie;
  delete extra.Referer;
  delete extra.referer;
  delete extra["User-Agent"];
  delete extra["user-agent"];

  const task = await handoff({
    url: targetUrl,
    filename,
    referer,
    cookie,
    userAgent: media.headers?.["User-Agent"] || navigator.userAgent,
    mime: media.mime || "",
    size: media.size || undefined,
    source: "chrome-media-sniff",
    headers: extra,
  }, 5000);

  if (opts.notify !== false) {
    const cfg = await getCfg();
    if (cfg.notify) {
      notifyUser("已加入 via54dl", `${filename}\n任务 ${task.id}`);
    }
  }
  refreshBadge();
  return task;
}

chrome.runtime.onMessage?.addListener((msg, sender, sendResponse) => {
  (async () => {
    await hydrateTabMediaIfEmpty();
    const cfg = await getCfg();
    const tabId = typeof msg?.tabId === "number" ? msg.tabId : sender.tab?.id;

    if (msg?.type === "via54dl-refresh") {
      await refreshBadge();
      return { ok: true };
    }

    if (msg?.type === "via54dl-page-meta") {
      if (typeof tabId === "number" && tabId >= 0 && msg.meta) {
        _tabMeta.set(tabId, msg.meta);
        retitleTabItems(tabId);
      }
      return { ok: true };
    }

    if (msg?.type === "via54dl-get-media") {
      const items = typeof tabId === "number" ? getTabMediaList(tabId) : [];
      return {
        ok: true,
        items,
        sniffMedia: Boolean(cfg.sniffMedia),
        floatingButton: Boolean(cfg.sniffMedia && cfg.floatingButton),
      };
    }

    if (msg?.type === "via54dl-dom-media") {
      if (cfg.sniffMedia && typeof tabId === "number" && tabId >= 0) {
        let added = 0;
        for (const item of msg.items || []) {
          const meta = classifyMedia(item.url, item.mime || "", null, true, cfg);
          if (!meta) continue;
          recordMedia(tabId, {
            url: item.url,
            category: item.category || meta.category,
            kind: meta.kind,
            label: meta.label,
            extHint: meta.extHint,
            mime: item.mime || "",
            elementTitle: item.title || "",
            width: item.width || 0,
            height: item.height || 0,
            size: null,
            referer: sender.tab?.url || "",
          }, sender.tab?.title || "");
          added += 1;
        }
        return { ok: true, added, items: getTabMediaList(tabId) };
      }
      return { ok: true, added: 0, items: [] };
    }

    if (msg?.type === "via54dl-clear-media") {
      if (typeof tabId === "number") {
        _tabMedia.delete(tabId);
        await persistTabMedia();
        broadcastTabMedia(tabId);
        await refreshBadge();
      }
      return { ok: true };
    }

    if (msg?.type === "via54dl-download-media") {
      const tab = typeof tabId === "number" && tabId >= 0
        ? await chrome.tabs.get(tabId).catch(() => sender.tab || null)
        : (sender.tab || null);
      const task = await submitDetectedMedia(msg.media || {}, tab);
      return { ok: true, task };
    }

    if (msg?.type === "via54dl-download-batch") {
      const tab = typeof tabId === "number" && tabId >= 0
        ? await chrome.tabs.get(tabId).catch(() => sender.tab || null)
        : (sender.tab || null);
      const list = Array.isArray(msg.items) ? msg.items.slice(0, 20) : [];
      let submitted = 0;
      for (const item of list) {
        try {
          await submitDetectedMedia(item, tab, { notify: false });
          submitted += 1;
        } catch (e) {
          /* 继续投递下一项 */
        }
      }
      if (cfg.notify && submitted > 0) {
        notifyUser("批量任务已投递", `成功加入 ${submitted} / ${list.length} 个资源到 via54dl`);
      }
      return { ok: true, submitted };
    }

    return { ok: false, error: "unknown message" };
  })()
    .then(sendResponse)
    .catch((err) => sendResponse({ ok: false, error: err?.message || String(err) }));
  return true;
});

function ensureAlarm() {
  chrome.alarms?.create?.("via54dl-badge", { periodInMinutes: 0.5 });
}

chrome.runtime.onInstalled.addListener(() => {
  ensureAlarm();
  setupContextMenus();
  refreshBadge();
});

chrome.runtime.onStartup?.addListener(() => {
  ensureAlarm();
  setupContextMenus();
  refreshBadge();
});

chrome.alarms?.onAlarm.addListener((a) => {
  if (a.name === "via54dl-badge") refreshBadge();
});

chrome.storage.onChanged.addListener((changes) => {
  if (Object.keys(changes).length) refreshBadge();
});

ensureAlarm();
