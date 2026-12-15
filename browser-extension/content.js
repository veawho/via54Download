// via54dl 网页标题精准匹配、多元素（视频/音频/图片/附件）嗅探 & 悬浮下载按钮（Closed Shadow DOM）
(() => {
  "use strict";
  if (window.top !== window) return;

  let currentItems = [];
  let floatingEnabled = true;
  let dismissed = false;
  let panelOpen = false;
  let activeCat = "all";
  let imgSortAsc = false;
  let rootHost = null;
  let shadow = null;
  let scanTimer = null;
  let lastMetaSig = "";

  const SITE_SUFFIX_RE = /(?:_哔哩哔哩_bilibili|\s*[-_—|]\s*(?:哔哩哔哩|bilibili|YouTube|网易云音乐|QQ音乐|酷狗音乐|酷我音乐|爱奇艺|腾讯视频|优酷|芒果TV|知乎|抖音|小红书|AcFun|西瓜视频|微博视频|腾讯网|新浪视频))\s*$/i;
  const UNREAD_PREFIX_RE = /^(?:[\(\[\【]\s*\d+\+?\s*[\)\]\】]\s*)+/;

  function cleanTitleText(raw) {
    let s = String(raw || "").replace(/\s+/g, " ").trim();
    s = s.replace(UNREAD_PREFIX_RE, "").trim();
    for (let i = 0; i < 2; i++) {
      s = s.replace(SITE_SUFFIX_RE, "").trim();
    }
    return s.slice(0, 120);
  }

  function flattenLdNodes(val, out = []) {
    if (!val || typeof val !== "object") return out;
    if (Array.isArray(val)) {
      val.forEach((x) => flattenLdNodes(x, out));
      return out;
    }
    out.push(val);
    if (val["@graph"]) flattenLdNodes(val["@graph"], out);
    return out;
  }

  function extractArtist(node) {
    const raw = node.byArtist || node.author || node.creator;
    if (!raw) return "";
    if (typeof raw === "string") return raw.trim();
    if (Array.isArray(raw)) {
      return raw.map((a) => (typeof a === "string" ? a : a?.name || "")).filter(Boolean).join(", ");
    }
    return String(raw.name || "").trim();
  }

  function extractPageMeta() {
    let videoTitle = "";
    let audioTitle = "";
    let artist = "";

    document.querySelectorAll('script[type="application/ld+json"]').forEach((el) => {
      try {
        const parsed = JSON.parse(el.textContent || "");
        for (const node of flattenLdNodes(parsed)) {
          const types = [].concat(node["@type"] || []).map((t) => String(t).toLowerCase());
          const name = cleanTitleText(node.name || node.headline || "");
          if (!name) continue;
          if (types.some((t) => t.includes("music") || t.includes("audio"))) {
            const art = cleanTitleText(extractArtist(node));
            artist = artist || art;
            if (!audioTitle) audioTitle = art && !name.includes(art) ? `${art} - ${name}` : name;
          } else if (types.some((t) => t.includes("video") || t.includes("movie") || t.includes("episode"))) {
            if (!videoTitle) videoTitle = name;
          }
        }
      } catch (e) {
        /* 忽略非法 JSON-LD */
      }
    });

    const ogTitle = cleanTitleText(
      document.querySelector('meta[property="og:title"]')?.getAttribute("content") ||
      document.querySelector('meta[name="twitter:title"]')?.getAttribute("content") ||
      document.querySelector('meta[itemprop="name"]')?.getAttribute("content") || ""
    );

    let h1Title = "";
    const h1El = document.querySelector("h1");
    if (h1El) {
      const t = cleanTitleText(h1El.textContent || "");
      if (t.length >= 2 && t.length <= 100) h1Title = t;
    }

    const docTitle = cleanTitleText(document.title || "");
    const bestTitle = videoTitle || audioTitle || ogTitle || h1Title || docTitle;

    return {
      title: bestTitle,
      videoTitle: videoTitle || ogTitle || h1Title || docTitle,
      audioTitle: audioTitle || ogTitle || h1Title || docTitle,
      pageTitle: docTitle || ogTitle || h1Title,
      artist,
      url: location.href,
    };
  }

  function pushPageMeta(force = false) {
    const meta = extractPageMeta();
    const sig = JSON.stringify(meta);
    if (!force && sig === lastMetaSig) return;
    lastMetaSig = sig;
    chrome.runtime.sendMessage({ type: "via54dl-page-meta", meta }, () => {
      void chrome.runtime.lastError;
    });
  }

  function pickBestSrcsetUrl(srcset) {
    if (!srcset) return "";
    let bestUrl = "";
    let bestScore = -1;
    for (const part of String(srcset).split(",")) {
      const tokens = part.trim().split(/\s+/);
      if (!tokens[0]) continue;
      let score = 1;
      if (tokens[1]) {
        const m = /^(\d+(?:\.\d+)?)(w|x)$/i.exec(tokens[1]);
        if (m) score = Number(m[1]) * (m[2].toLowerCase() === "w" ? 1 : 1000);
      }
      if (score > bestScore) {
        bestScore = score;
        bestUrl = tokens[0];
      }
    }
    try {
      return bestUrl ? new URL(bestUrl, location.href).toString() : "";
    } catch (e) {
      return bestUrl;
    }
  }

  function nearestTitle(el, allowAnchorText = false) {
    const candidates = [
      el.getAttribute("data-title"),
      el.getAttribute("title"),
      el.getAttribute("alt"),
      el.getAttribute("aria-label"),
    ];
    if (allowAnchorText) candidates.push(el.getAttribute("download"), el.textContent);
    const fig = el.closest("figure");
    if (fig) candidates.push(fig.querySelector("figcaption")?.textContent);
    const card = el.closest("article, section, li, .card, .item, [class*='video'], [class*='song']");
    if (card) candidates.push(card.querySelector("h1, h2, h3, .title")?.textContent);

    for (const raw of candidates) {
      const s = cleanTitleText(raw);
      if (s && s.length >= 2 && s.length <= 100) return s;
    }
    return "";
  }

  const DOC_LINK_EXT_RE = /\.(pdf|epub|zip|rar|7z|docx|xlsx|pptx|srt|vtt|ass|lrc|mp3|flac|m4a|wav|ogg|mp4|mkv|webm)(?:$|\?)/i;

  function collectDomElements() {
    const found = [];
    const seen = new Set();
    const push = (item) => {
      if (!item?.url || !/^https?:/i.test(item.url) || seen.has(item.url)) return;
      seen.add(item.url);
      found.push(item);
    };

    // 1. <video> / <audio> / <source>
    document.querySelectorAll("video, audio").forEach((el) => {
      const tag = el.tagName.toLowerCase();
      const title = nearestTitle(el);
      if (el.currentSrc) push({ url: el.currentSrc, mime: el.type || "", title, category: tag });
      if (el.src) push({ url: el.src, mime: el.type || "", title, category: tag });
      el.querySelectorAll("source").forEach((srcEl) => {
        if (srcEl.src) push({ url: srcEl.src, mime: srcEl.type || "", title, category: tag });
      });
    });

    // 2. <img> / <picture><source>
    document.querySelectorAll("img").forEach((img) => {
      const w = img.naturalWidth || 0;
      const h = img.naturalHeight || 0;
      const lazyOrig = img.getAttribute("data-original") || img.getAttribute("data-src") || "";
      let srcsetUrl = pickBestSrcsetUrl(img.getAttribute("srcset") || "");
      const pic = img.closest("picture");
      if (!srcsetUrl && pic) {
        const s = pic.querySelector("source[srcset]");
        if (s) srcsetUrl = pickBestSrcsetUrl(s.getAttribute("srcset") || "");
      }
      const hasHighHint = Boolean(lazyOrig || srcsetUrl);
      if (!((w >= 200 && h >= 200) || (w >= 150 && hasHighHint))) return;

      let chosen = lazyOrig || srcsetUrl || img.currentSrc || img.src;
      try {
        chosen = new URL(chosen, location.href).toString();
      } catch (e) {
        /* 保持原值 */
      }
      push({
        url: chosen,
        mime: "",
        title: nearestTitle(img),
        category: "image",
        width: w,
        height: h,
      });
    });

    // 3. 可下载文档/字幕/压缩包/直链音视频 <a>
    document.querySelectorAll("a[href]").forEach((a) => {
      const href = a.href || "";
      if (!/^https?:/i.test(href)) return;
      const hasDl = a.hasAttribute("download");
      const m = DOC_LINK_EXT_RE.exec(href);
      if (!hasDl && !m) return;
      const ext = m ? m[1].toLowerCase() : "";
      let cat = "other";
      if (["mp4", "mkv", "webm"].includes(ext)) cat = "video";
      else if (["mp3", "flac", "m4a", "wav", "ogg"].includes(ext)) cat = "audio";
      push({
        url: href,
        mime: "",
        title: nearestTitle(a, true),
        category: cat,
      });
    });

    return found.slice(0, 80);
  }

  function pushDomScan() {
    pushPageMeta();
    const items = collectDomElements();
    if (!items.length) return;
    chrome.runtime.sendMessage({ type: "via54dl-dom-media", items }, (res) => {
      void chrome.runtime.lastError;
      if (res?.ok && Array.isArray(res.items)) {
        currentItems = res.items;
        renderOverlay();
      }
    });
  }

  function scheduleDomScan() {
    if (scanTimer) return;
    scanTimer = setTimeout(() => {
      scanTimer = null;
      pushDomScan();
    }, 800);
  }

  function ensureShadow() {
    if (shadow) return shadow;
    rootHost = document.createElement("div");
    rootHost.setAttribute("data-via54dl-overlay", "1");
    rootHost.style.all = "initial";
    shadow = rootHost.attachShadow({ mode: "closed" });
    (document.documentElement || document.body).appendChild(rootHost);
    return shadow;
  }

  function removeOverlay() {
    if (rootHost && rootHost.parentNode) {
      rootHost.parentNode.removeChild(rootHost);
    }
    rootHost = null;
    shadow = null;
  }

  function itemSizeScore(item) {
    if (item?.size && item.size > 0) return Number(item.size);
    if (item?.width > 0 && item?.height > 0) return Math.round(item.width * item.height * 0.35);
    return 0;
  }

  function filteredItems() {
    const base = activeCat === "all"
      ? [...currentItems]
      : currentItems.filter((x) => (x.category || "video") === activeCat);
    if (activeCat === "image") {
      base.sort((a, b) => imgSortAsc
        ? (itemSizeScore(a) - itemSizeScore(b))
        : (itemSizeScore(b) - itemSizeScore(a)));
    }
    return base;
  }

  function renderOverlay() {
    const avCount = currentItems.filter(
      (x) => x.category === "video" || x.category === "audio"
    ).length;
    if (!floatingEnabled || dismissed || avCount === 0) {
      removeOverlay();
      return;
    }

    const root = ensureShadow();
    root.innerHTML = "";

    const style = document.createElement("style");
    style.textContent = `
      .wrap {
        position: fixed;
        top: 76px;
        right: 18px;
        z-index: 2147483647;
        font: 12px/1.45 "Segoe UI", "Microsoft YaHei", sans-serif;
        color: #1f2937;
      }
      .pill {
        display: inline-flex;
        align-items: center;
        gap: 6px;
        background: rgba(17, 24, 39, 0.9);
        color: #fff;
        border: 1px solid rgba(255,255,255,0.16);
        border-radius: 18px;
        padding: 6px 10px 6px 12px;
        box-shadow: 0 6px 18px rgba(0,0,0,0.28);
        cursor: pointer;
        user-select: none;
      }
      .pill:hover { background: rgba(37, 99, 235, 0.95); }
      .dot { width: 7px; height: 7px; border-radius: 50%; background: #22c55e; }
      .close {
        margin-left: 4px; border: none; background: transparent;
        color: rgba(255,255,255,0.75); cursor: pointer; font-size: 14px; line-height: 1; padding: 0 2px;
      }
      .close:hover { color: #fff; }
      .menu {
        margin-top: 6px; width: 350px; max-height: 360px; overflow-y: auto;
        background: #fff; border: 1px solid #e5e7eb; border-radius: 8px;
        box-shadow: 0 10px 28px rgba(0,0,0,0.22); padding: 8px;
      }
      .menu-hdr {
        display: flex; justify-content: space-between; align-items: center;
        font-weight: 600; padding-bottom: 6px; border-bottom: 1px solid #f3f4f6; margin-bottom: 6px;
      }
      .tabs { display: flex; gap: 4px; margin-bottom: 6px; flex-wrap: wrap; }
      .tab {
        border: 1px solid #e5e7eb; background: #f9fafb; color: #374151;
        border-radius: 12px; padding: 2px 8px; font-size: 11px; cursor: pointer;
      }
      .tab.on { background: #2563eb; border-color: #2563eb; color: #fff; }
      .row {
        display: flex; align-items: center; gap: 8px; padding: 6px 0; border-bottom: 1px solid #f3f4f6;
      }
      .row:last-child { border-bottom: none; }
      .tag {
        font-size: 10px; font-weight: 700; padding: 2px 5px; border-radius: 4px;
        background: #e0f2fe; color: #0369a1; flex-shrink: 0;
      }
      .tag.hls { background: #dcfce7; color: #15803d; }
      .tag.audio { background: #fef3c7; color: #b45309; }
      .tag.image { background: #f3e8ff; color: #7e22ce; }
      .info { flex: 1; min-width: 0; }
      .name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-weight: 500; }
      .sub { font-size: 11px; color: #6b7280; }
      .dl {
        border: 1px solid #2563eb; background: #2563eb; color: #fff;
        border-radius: 4px; padding: 3px 8px; font-size: 11px; cursor: pointer; flex-shrink: 0;
      }
      .dl:disabled { background: #9ca3af; border-color: #9ca3af; cursor: default; }
      .clr { border: none; background: transparent; color: #6b7280; font-size: 11px; cursor: pointer; }
      .clr:hover { color: #111827; }
    `;
    root.appendChild(style);

    const wrap = document.createElement("div");
    wrap.className = "wrap";

    const pill = document.createElement("div");
    pill.className = "pill";
    const dot = document.createElement("span");
    dot.className = "dot";
    const title = document.createElement("span");
    title.textContent = `下载媒体 (${currentItems.length})`;
    const closeBtn = document.createElement("button");
    closeBtn.className = "close";
    closeBtn.textContent = "×";
    closeBtn.title = "在当前页面隐藏";
    closeBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      dismissed = true;
      panelOpen = false;
      removeOverlay();
    });
    pill.append(dot, title, closeBtn);
    pill.addEventListener("click", () => {
      panelOpen = !panelOpen;
      renderOverlay();
    });
    wrap.appendChild(pill);

    if (panelOpen) {
      const menu = document.createElement("div");
      menu.className = "menu";

      const hdr = document.createElement("div");
      hdr.className = "menu-hdr";
      const hdrText = document.createElement("span");
      hdrText.textContent = "via54dl 探测到的资源";
      const hdrActions = document.createElement("span");
      if (activeCat === "image") {
        const sortBtn = document.createElement("button");
        sortBtn.className = "clr";
        sortBtn.style.marginRight = "8px";
        sortBtn.textContent = imgSortAsc ? "大小 ↑" : "大小 ↓";
        sortBtn.addEventListener("click", () => {
          imgSortAsc = !imgSortAsc;
          renderOverlay();
        });
        hdrActions.appendChild(sortBtn);
      }
      const clrBtn = document.createElement("button");
      clrBtn.className = "clr";
      clrBtn.textContent = "清空列表";
      clrBtn.addEventListener("click", () => {
        chrome.runtime.sendMessage({ type: "via54dl-clear-media" }, () => {
          void chrome.runtime.lastError;
        });
      });
      hdrActions.appendChild(clrBtn);
      hdr.append(hdrText, hdrActions);
      menu.appendChild(hdr);

      const tabs = document.createElement("div");
      tabs.className = "tabs";
      for (const [k, label] of [["all", "全部"], ["video", "视频"], ["audio", "音乐"], ["image", "图片"], ["other", "其他"]]) {
        const cnt = k === "all" ? currentItems.length : currentItems.filter((x) => x.category === k).length;
        if (k !== "all" && cnt === 0) continue;
        const btn = document.createElement("button");
        btn.className = `tab ${activeCat === k ? "on" : ""}`;
        btn.textContent = `${label} ${cnt}`;
        btn.addEventListener("click", () => {
          activeCat = k;
          renderOverlay();
        });
        tabs.appendChild(btn);
      }
      menu.appendChild(tabs);

      for (const item of filteredItems().slice(0, 12)) {
        const row = document.createElement("div");
        row.className = "row";

        const tag = document.createElement("span");
        const tagCls = item.kind === "hls" ? "hls" : (item.category || "");
        tag.className = `tag ${tagCls}`;
        tag.textContent = item.label || "MEDIA";

        const info = document.createElement("div");
        info.className = "info";
        const name = document.createElement("div");
        name.className = "name";
        name.textContent = item.displayName || item.filename || item.url;
        name.title = item.url;
        const sub = document.createElement("div");
        sub.className = "sub";
        const dim = item.width && item.height ? `${item.width}×${item.height}` : "";
        sub.textContent = [dim, item.sizeHuman || (item.kind === "hls" ? "流媒体清单" : "")]
          .filter(Boolean)
          .join(" · ");
        info.append(name, sub);

        const dl = document.createElement("button");
        dl.className = "dl";
        dl.textContent = "下载";
        dl.addEventListener("click", () => {
          dl.disabled = true;
          dl.textContent = "投递中";
          chrome.runtime.sendMessage({
            type: "via54dl-download-media",
            media: { ...item, title: item.title || extractPageMeta().title },
          }, (res) => {
            void chrome.runtime.lastError;
            dl.textContent = res?.ok ? "已加入" : "失败";
            if (!res?.ok) dl.disabled = false;
          });
        });

        row.append(tag, info, dl);
        menu.appendChild(row);
      }
      wrap.appendChild(menu);
    }

    root.appendChild(wrap);
  }

  chrome.runtime.onMessage.addListener((msg) => {
    if (msg?.type === "via54dl-media-updated") {
      currentItems = Array.isArray(msg.items) ? msg.items : [];
      if (typeof msg.floatingButton === "boolean") floatingEnabled = msg.floatingButton;
      renderOverlay();
    }
  });

  pushPageMeta(true);
  chrome.runtime.sendMessage({ type: "via54dl-get-media" }, (res) => {
    void chrome.runtime.lastError;
    if (res?.ok) {
      currentItems = Array.isArray(res.items) ? res.items : [];
      if (typeof res.floatingButton === "boolean") floatingEnabled = res.floatingButton;
      renderOverlay();
    }
    pushDomScan();
  });

  document.addEventListener("loadedmetadata", (e) => {
    if (e.target && (e.target.tagName === "VIDEO" || e.target.tagName === "AUDIO")) {
      scheduleDomScan();
    }
  }, true);

  window.addEventListener("popstate", () => {
    dismissed = false;
    pushPageMeta(true);
    scheduleDomScan();
  });

  const titleEl = document.querySelector("title");
  if (titleEl) {
    new MutationObserver(() => pushPageMeta()).observe(titleEl, {
      childList: true,
      characterData: true,
      subtree: true,
    });
  }

  if (document.documentElement) {
    new MutationObserver(() => scheduleDomScan()).observe(document.documentElement, {
      childList: true,
      subtree: true,
      attributes: true,
      attributeFilter: ["src", "srcset"],
    });
  }

  let lastHref = location.href;
  setInterval(() => {
    if (location.href !== lastHref) {
      lastHref = location.href;
      dismissed = false;
      pushPageMeta(true);
      scheduleDomScan();
    } else {
      pushPageMeta();
    }
  }, 1500);
})();
