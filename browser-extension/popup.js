const DEFAULTS = { apiBase: "http://127.0.0.1:8770", token: "" };

function esc(s) {
  return String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
}

async function render() {
  const cfg = { ...DEFAULTS, ...(await chrome.storage.sync.get(DEFAULTS)) };
  const headers = cfg.token ? { "X-API-Token": cfg.token } : {};
  const list = document.getElementById("list");
  try {
    const resp = await fetch(`${cfg.apiBase}/v1/downloads`, { headers });
    const data = await resp.json();
    const tasks = (data?.data?.tasks || data?.data || []).slice(0, 6);
    if (!tasks.length) {
      list.className = "empty";
      list.textContent = "暂无任务";
      return;
    }
    list.className = "";
    list.innerHTML = tasks
      .map((t) => {
        const pct = Math.max(0, Math.min(100, Number(t.progress || 0) * 100));
        return `<div class="task">
          <div class="name">${esc((t.out_path || t.url || "").split(/[\\/]/).pop())}</div>
          <div class="meta">${esc(t.status)} · ${esc(t.speed_human || "")} · ${pct.toFixed(0)}%</div>
          <div class="bar"><i style="width:${pct}%"></i></div>
        </div>`;
      })
      .join("");
  } catch (e) {
    list.className = "empty";
    list.textContent = `未连接控制面（${e.message}）`;
  }
}

document.getElementById("open-options").addEventListener("click", (e) => {
  e.preventDefault();
  chrome.runtime.openOptionsPage();
});

render();
setInterval(render, 2000);
