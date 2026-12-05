const DEFAULTS = {
  apiBase: "http://127.0.0.1:8770",
  token: "",
  enabled: true,
  minSizeMB: 1,
  skipExtensions: ["torrent"],
  autoErase: true,
  notify: true,
};

const $ = (id) => document.getElementById(id);

function setMsg(text, isErr) {
  const el = $("msg");
  el.textContent = text;
  el.className = isErr ? "err" : "";
}

async function load() {
  const cfg = { ...DEFAULTS, ...(await chrome.storage.sync.get(DEFAULTS)) };
  $("enabled").checked = !!cfg.enabled;
  $("apiBase").value = cfg.apiBase;
  $("token").value = cfg.token || "";
  $("minSizeMB").value = cfg.minSizeMB ?? 1;
  $("skipExtensions").value = (cfg.skipExtensions || []).join(", ");
  $("autoErase").checked = !!cfg.autoErase;
  $("notify").checked = !!cfg.notify;
}

$("save").addEventListener("click", async () => {
  const cfg = {
    enabled: $("enabled").checked,
    apiBase: $("apiBase").value.trim().replace(/\/+$/, "") || DEFAULTS.apiBase,
    token: $("token").value.trim(),
    minSizeMB: Math.max(0, Number($("minSizeMB").value) || 0),
    skipExtensions: $("skipExtensions").value
      .split(",")
      .map((x) => x.trim().toLowerCase())
      .filter(Boolean),
    autoErase: $("autoErase").checked,
    notify: $("notify").checked,
  };
  await chrome.storage.sync.set(cfg);
  setMsg("已保存");
});

$("test").addEventListener("click", async () => {
  const base = $("apiBase").value.trim().replace(/\/+$/, "") || DEFAULTS.apiBase;
  const token = $("token").value.trim();
  const headers = token ? { "X-API-Token": token } : {};
  try {
    const resp = await fetch(`${base}/health`, { headers });
    const data = await resp.json();
    if (!resp.ok || data.ok === false) throw new Error(data.error || `HTTP ${resp.status}`);
    const cap = (data.data?.capabilities || []).join(", ");
    setMsg(`连通：${data.data?.version || "?"} / ${cap}`);
  } catch (e) {
    setMsg(`连接失败：${e.message}`, true);
  }
});

load();
