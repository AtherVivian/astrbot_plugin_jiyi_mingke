// 记忆回廊 —— 《记忆铭刻》插件页面
const bridge = window.AstrBotPluginView;
const $ = (id) => document.getElementById(id);

const state = {
  tab: "corridor", // corridor | core | diary
  mode: "board", // board | detail | settings | diary
  items: [],
  current: null, // 当前解析的记忆
  busy: false,
};

const FRAG_W = 168;
const FRAG_H = 118;

// ---------------- 工具 ----------------
function toast(msg, ms = 2600) {
  const t = $("toast");
  t.textContent = msg;
  t.hidden = false;
  clearTimeout(toast._t);
  toast._t = setTimeout(() => (t.hidden = true), ms);
}

function hash(str) {
  let h = 2166136261;
  for (let i = 0; i < str.length; i++) h = Math.imul(h ^ str.charCodeAt(i), 16777619);
  return (h >>> 0) / 4294967295;
}

// ---------------- 左侧菜单 ----------------
function renderSide() {
  document.querySelectorAll(".tab").forEach((el) => {
    const active = state.mode !== "settings" && el.dataset.tab === state.tab;
    el.classList.toggle("active", active);
    el.classList.toggle("has-sub", active && state.mode === "detail");
  });
  document.querySelectorAll(".sub").forEach((el) => {
    const show = state.mode === "detail" && state.current && el.dataset.sub === state.tab;
    el.classList.toggle("show", !!show);
    el.classList.toggle("active", !!show);
    el.innerHTML = show ? `<span class="t">-${escapeHtml(state.current.title)}</span><span class="arrow"></span>` : "";
  });
  $("settingsBtn").classList.toggle("active", state.mode === "settings");
}

function escapeHtml(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
}

function showView(mode) {
  state.mode = mode;
  $("corridorView").hidden = mode !== "board";
  $("detailView").hidden = mode !== "detail";
  $("settingsView").hidden = mode !== "settings";
  $("diaryView").hidden = mode !== "diary";
  renderSide();
}

// ---------------- 主菜单：片段画布 ----------------
async function loadBoard() {
  const res = await bridge.apiGet("memories", { tab: state.tab }).catch((e) => {
    toast(e.message);
    throw e;
  });
  state.items = res.items || [];
  renderBoard();
  loadContext();
}

function defaultPos(item, index, w, h) {
  // 没有保存过位置的片段：沿着时间线蛇形散开，加一点确定性的随机偏移
  const cols = Math.max(1, Math.floor((w - 80) / (FRAG_W + 50)));
  const row = Math.floor(index / cols);
  let col = index % cols;
  if (row % 2 === 1) col = cols - 1 - col;
  const jx = (hash(item.id) - 0.5) * 50;
  const jy = (hash(item.id + "y") - 0.5) * 60;
  return {
    x: Math.max(10, 60 + col * (FRAG_W + 50) + jx),
    y: Math.max(10, 40 + row * (FRAG_H + 70) + jy),
  };
}

function renderBoard() {
  const frags = $("frags");
  frags.innerHTML = "";
  const board = $("board");
  const w = board.clientWidth || 900;
  const h = board.clientHeight || 600;
  $("empty").hidden = state.items.length > 0;
  $("empty").textContent = state.tab === "core" ? "还没有核心记忆。" : "这里还没有记忆片段。";

  // 时间从旧到新排列，连线也按这个顺序
  const ordered = [...state.items].sort((a, b) => a.ts - b.ts);
  ordered.forEach((item, i) => {
    if (item.x == null || item.y == null) Object.assign(item, defaultPos(item, i, w, h));
    const el = document.createElement("div");
    el.className = "frag";
    if (item.is_core) el.classList.add("core");
    if (item.stage === "old") el.classList.add("dim");
    if (item.stage === "dusty") el.classList.add("dusty");
    el.dataset.id = item.id;
    el.style.left = `${item.x}px`;
    el.style.top = `${item.y}px`;
    el.style.setProperty("--rot", `${((hash(item.id + "r") - 0.5) * 16).toFixed(1)}deg`);
    el.title = `${item.stage_name} · ${item.when}`;
    el.innerHTML = `<div class="win"><span class="t">-${escapeHtml(item.title)}-</span><span class="meta">${escapeHtml(item.stage_name)}</span></div>`;
    makeDraggable(el, item);
    el.addEventListener("dblclick", () => openDetail(item.id, el));
    frags.appendChild(el);
  });
  state.ordered = ordered;
  drawThreads();
}

function drawThreads() {
  const svg = $("threads");
  const ordered = state.ordered || [];
  let maxX = 0;
  let maxY = 0;
  const paths = [];
  for (let i = 0; i < ordered.length; i++) {
    const a = ordered[i];
    maxX = Math.max(maxX, a.x + FRAG_W);
    maxY = Math.max(maxY, a.y + FRAG_H);
    if (i === 0) continue;
    const p = ordered[i - 1];
    // 从上一段记忆的底边连到下一段记忆的侧边，像一根松垂的线
    const x1 = p.x + FRAG_W * 0.5;
    const y1 = p.y + FRAG_H;
    const x2 = a.x + (a.x > p.x ? 0 : FRAG_W);
    const y2 = a.y + FRAG_H * 0.5;
    const sag = 60 + hash(a.id + "s") * 50;
    paths.push(`<path d="M${x1},${y1} C${x1},${y1 + sag} ${x2 - (a.x > p.x ? sag : -sag)},${y2 + sag * 0.6} ${x2},${y2}"/>`);
  }
  const W = Math.max(maxX + 80, $("board").clientWidth);
  const H = Math.max(maxY + 120, $("board").clientHeight);
  svg.setAttribute("width", W);
  svg.setAttribute("height", H);
  $("frags").style.width = `${W}px`;
  $("frags").style.height = `${H}px`;
  svg.innerHTML = paths.join("");
}

function makeDraggable(el, item) {
  let start = null;
  el.addEventListener("pointerdown", (e) => {
    if (e.button !== 0) return;
    start = { px: e.clientX, py: e.clientY, x: item.x, y: item.y, moved: false };
    el.setPointerCapture(e.pointerId);
  });
  el.addEventListener("pointermove", (e) => {
    if (!start) return;
    const dx = e.clientX - start.px;
    const dy = e.clientY - start.py;
    if (!start.moved && Math.hypot(dx, dy) < 4) return;
    start.moved = true;
    el.classList.add("dragging");
    item.x = Math.max(0, start.x + dx);
    item.y = Math.max(0, start.y + dy);
    el.style.left = `${item.x}px`;
    el.style.top = `${item.y}px`;
    drawThreads();
  });
  const end = () => {
    if (!start) return;
    const moved = start.moved;
    start = null;
    el.classList.remove("dragging");
    if (moved) bridge.apiPost(`memory/${item.id}/position`, { x: Math.round(item.x), y: Math.round(item.y) }).catch((e) => toast(e.message));
  };
  el.addEventListener("pointerup", end);
  el.addEventListener("pointercancel", end);
}

// ---------------- 记忆解析 ----------------
async function openDetail(id, fromEl) {
  if (state.busy) return;
  state.busy = true;
  try {
    const req = bridge.apiGet(`memory/${id}`);
    if (fromEl) await zoomFragment(fromEl);
    const res = await req.catch((e) => {
      toast(e.message);
      return null;
    });
    document.querySelectorAll(".fly").forEach((n) => n.remove());
    if (!res) {
      showView("board");
      return;
    }
    state.current = res.memory;
    renderDetail();
    showView("detail");
    const dv = $("detailView");
    dv.classList.remove("reveal");
    void dv.offsetWidth;
    dv.classList.add("reveal");
    $("paper").scrollTop = 0;
  } finally {
    state.busy = false;
  }
}

/** 片段被放大的动画：克隆片段，从原位置放大到整个主区域，然后淡出。 */
function zoomFragment(el) {
  const from = el.getBoundingClientRect();
  const to = $("stage").getBoundingClientRect();
  const fly = el.cloneNode(true);
  fly.classList.add("fly");
  fly.classList.remove("dragging");
  Object.assign(fly.style, { left: `${from.left}px`, top: `${from.top}px`, width: `${from.width}px`, height: `${from.height}px`, margin: 0 });
  document.body.appendChild(fly);
  const sx = to.width / from.width;
  const sy = to.height / from.height;
  const dx = to.left - from.left;
  const dy = to.top - from.top;
  const anim = fly.animate(
    [
      { transform: "translate(0,0) scale(1)", opacity: 1, filter: "brightness(1)" },
      { transform: `translate(${dx * 0.55}px,${dy * 0.55}px) scale(${1 + (sx - 1) * 0.55},${1 + (sy - 1) * 0.55})`, opacity: 1, offset: 0.6 },
      { transform: `translate(${dx}px,${dy}px) scale(${sx},${sy})`, opacity: 0, filter: "brightness(1.8)" },
    ],
    { duration: 700, easing: "cubic-bezier(.5,0,.2,1)", fill: "forwards" },
  );
  return anim.finished.catch(() => {});
}

function renderDetail() {
  const m = state.current;
  $("dTitle").textContent = `【${m.title}】`;
  $("dWeight").textContent = m.weight || "未评定";
  $("dStage").textContent = m.stage_name;
  $("dWhen").textContent = m.when;
  $("dRecollection").textContent = m.recollection || "……";
  $("dThought").textContent = m.thought || "（还没有想法）";
  $("dEmotions").innerHTML = m.emotions
    .map((e) => {
      const v = e.delta;
      if (v == null || v === 0) return `<li>${e.name}：-</li>`;
      const cls = v > 0 ? "up" : "down";
      return `<li>${e.name}：<span class="${cls}">${v > 0 ? "+" : ""}${Math.round(v * 10) / 10}</span></li>`;
    })
    .join("");
  renderDevelop();
}

function renderDevelop() {
  const m = state.current;
  const img = $("devImg");
  if (m.develop_image) {
    img.src = m.develop_image;
    img.hidden = false;
  } else {
    img.removeAttribute("src");
    img.hidden = true;
  }
  $("devEmpty").hidden = !!m.develop_image;
  $("devEmpty").textContent = m.can_develop ? "底片还没有冲洗。" : "这段记忆已经太模糊，显影不出画面了。";
  $("devText").textContent = m.develop_text ? `“${m.develop_text}”` : "";
  $("devAi").disabled = !m.can_develop;
  $("devAi").textContent = m.develop_kind === "ai" ? "重新显影" : "AI 显影";
  $("devClear").hidden = !(m.develop_image || m.develop_text);
}

async function developAi() {
  const m = state.current;
  if (!m) return;
  $("devBusy").hidden = false;
  $("devEmpty").hidden = true;
  $("devImg").hidden = true;
  $("devAi").disabled = true;
  try {
    const res = await bridge.apiPost(`memory/${m.id}/develop`, {});
    if (state.current?.id === m.id) state.current = res.memory;
  } catch (e) {
    toast(e.message);
  } finally {
    $("devBusy").hidden = true;
    if (state.current?.id === m.id) renderDevelop();
  }
}

async function developUpload(file) {
  const m = state.current;
  if (!m || !file) return;
  if (file.size > 5 * 1024 * 1024) return toast("图片太大（上限 5MB）");
  $("devBusy").hidden = false;
  try {
    const res = await bridge.upload(`memory/${m.id}/develop/upload`, file);
    if (state.current?.id === m.id) state.current = res.memory;
  } catch (e) {
    toast(e.message);
  } finally {
    $("devBusy").hidden = true;
    $("devFile").value = "";
    if (state.current?.id === m.id) renderDevelop();
  }
}

async function developClear() {
  const m = state.current;
  if (!m) return;
  try {
    const res = await bridge.apiPost(`memory/${m.id}/develop/clear`, {});
    state.current = res.memory;
    renderDevelop();
  } catch (e) {
    toast(e.message);
  }
}

function backToBoard() {
  state.current = null;
  showView("board");
  loadBoard().catch(() => {});
}

// ---------------- 设置 ----------------
let settingsCache = null;

async function openSettings() {
  if (state.mode === "settings" || state.busy) return;
  state.busy = true;
  try {
    const req = bridge.apiGet("settings");
    await gearZoom();
    settingsCache = await req.catch((e) => {
      toast(e.message);
      return null;
    });
    if (!settingsCache) return;
    renderSettings();
    state.current = null;
    showView("settings");
    const sv = $("settingsView");
    sv.classList.remove("reveal");
    void sv.offsetWidth;
    sv.classList.add("reveal");
  } finally {
    state.busy = false;
    document.querySelectorAll(".gear-fly").forEach((n) => n.remove());
  }
}

/** 点击“设置”：齿轮放大并透明化，变成设置页的背景齿轮。 */
function gearZoom() {
  const g = $("sideGear").getBoundingClientRect();
  const stage = $("stage").getBoundingClientRect();
  const size = Math.min(stage.height * 0.78, stage.width * 0.78);
  const fly = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  fly.setAttribute("viewBox", "0 0 100 100");
  fly.classList.add("gear-fly");
  fly.innerHTML = '<use href="#gearShape"/>';
  Object.assign(fly.style, { left: `${g.left}px`, top: `${g.top}px`, width: `${g.width}px`, height: `${g.height}px` });
  document.body.appendChild(fly);
  const cx = stage.left + stage.width / 2 - (g.left + g.width / 2);
  const cy = stage.top + stage.height / 2 - (g.top + g.height / 2);
  const scale = size / g.width;
  const anim = fly.animate(
    [
      { transform: "translate(0,0) scale(1) rotate(0deg)", opacity: 1 },
      { transform: `translate(${cx}px,${cy}px) scale(${scale}) rotate(120deg)`, opacity: 0.14 },
    ],
    { duration: 750, easing: "cubic-bezier(.45,0,.2,1)", fill: "forwards" },
  );
  return anim.finished.catch(() => {});
}

function backupRows(form) {
  const make = (label, i, control) => {
    const row = document.createElement("div");
    row.className = "row";
    row.style.setProperty("--i", i);
    const name = document.createElement("span");
    name.className = "name";
    name.textContent = label;
    row.appendChild(name);
    row.appendChild(control);
    form.appendChild(row);
    return row;
  };
  const down = document.createElement("button");
  down.type = "button";
  down.className = "pill action";
  down.textContent = "下载记忆备份";
  down.addEventListener("click", async () => {
    down.disabled = true;
    down.textContent = "正在打包……";
    try {
      const stamp = new Date().toISOString().slice(0, 16).replace(/[-:T]/g, "");
      await bridge.download("backup", {}, `memory_backup_${stamp}.zip`);
    } catch (e) {
      toast(e.message);
    } finally {
      down.disabled = false;
      down.textContent = "下载记忆备份";
    }
  });
  make("备份", 0, down);

  const up = document.createElement("label");
  up.className = "pill action";
  up.innerHTML = '<span>上传记忆备份</span><input type="file" accept=".zip,application/zip" />';
  const input = up.querySelector("input");
  let pending = null;
  input.addEventListener("change", () => {
    pending = input.files[0] || null;
    input.value = "";
    if (!pending) return;
    up.classList.add("warn");
    up.firstChild.textContent = "会覆盖现在的记忆，点这里确定";
    clearTimeout(up._t);
    up._t = setTimeout(() => {
      pending = null;
      up.classList.remove("warn");
      up.firstChild.textContent = "上传记忆备份";
    }, 8000);
  });
  up.addEventListener("click", async (e) => {
    if (!pending) return; // 第一次点击：打开文件选择
    e.preventDefault();
    clearTimeout(up._t);
    const file = pending;
    pending = null;
    up.classList.remove("warn");
    up.firstChild.textContent = "正在恢复……";
    try {
      const res = await bridge.upload("backup/restore", file);
      toast(`已恢复 ${res.memories} 条记忆（恢复前的数据另存为 ${res.safety}）`, 5000);
    } catch (err) {
      toast(err.message);
    } finally {
      up.firstChild.textContent = "上传记忆备份";
    }
  });
  make("上传", 1, up);
}

function renderSettings() {
  const form = $("settingsForm");
  form.innerHTML = "";
  backupRows(form);
  settingsCache.items.forEach((it, j) => {
    const i = j + 2;
    const row = document.createElement("div");
    row.className = "row";
    row.style.setProperty("--i", i);
    const name = document.createElement("label");
    name.className = "name";
    name.textContent = it.label;
    name.htmlFor = `set_${it.key}`;
    if (it.hint) {
      const help = document.createElement("span");
      help.className = "help";
      help.tabIndex = 0;
      help.innerHTML = `?<span class="tip">${escapeHtml(it.hint)}</span>`;
      name.appendChild(help);
    }
    row.appendChild(name);
    row.appendChild(buildControl(it, row));
    form.appendChild(row);
  });
}

function buildControl(it, row) {
  const pill = document.createElement("div");
  pill.className = "pill";
  if (it.type === "provider") {
    pill.classList.add("select");
    const sel = document.createElement("select");
    sel.id = `set_${it.key}`;
    const opts = [{ id: "", name: "（当前默认对话模型）" }, ...settingsCache.providers];
    if (it.value && !opts.some((o) => o.id === it.value)) opts.push({ id: it.value, name: `${it.value}（未找到）` });
    sel.innerHTML = opts.map((o) => `<option value="${escapeHtml(o.id)}">${escapeHtml(o.id ? `${o.id}` : o.name)}</option>`).join("");
    sel.value = it.value || "";
    sel.addEventListener("change", () => save(it, sel.value, row));
    pill.appendChild(sel);
    return pill;
  }
  if (it.type === "bool") {
    pill.classList.add("toggle");
    pill.id = `set_${it.key}`;
    pill.tabIndex = 0;
    pill.setAttribute("role", "switch");
    const paint = () => {
      pill.classList.toggle("on", !!it.value);
      pill.setAttribute("aria-checked", String(!!it.value));
      pill.firstChild.textContent = it.value ? "开启" : "关闭";
    };
    pill.innerHTML = '<span></span><span class="knob"></span>';
    const flip = () => {
      it.value = !it.value;
      paint();
      save(it, it.value, row);
    };
    pill.addEventListener("click", flip);
    pill.addEventListener("keydown", (e) => {
      if (e.key === " " || e.key === "Enter") {
        e.preventDefault();
        flip();
      }
    });
    paint();
    return pill;
  }
  const input = document.createElement("input");
  input.id = `set_${it.key}`;
  input.type = it.type === "string" ? "text" : it.type === "time" ? "time" : "number";
  if (it.type === "int") input.step = "1";
  if (it.type === "float") input.step = "any";
  input.value = it.value ?? "";
  pill.appendChild(input);
  if (it.unit) {
    pill.classList.add("has-unit");
    const u = document.createElement("span");
    u.className = "unit";
    u.textContent = it.unit;
    pill.appendChild(u);
  }
  let timer = null;
  const commit = () => {
    clearTimeout(timer);
    if (input.value === "" && it.type !== "string") return;
    save(it, input.value, row, (v) => {
      if (document.activeElement !== input) input.value = v;
    });
  };
  input.addEventListener("input", () => {
    clearTimeout(timer);
    timer = setTimeout(commit, 600); // 实时保存（输入停顿后）
  });
  input.addEventListener("change", commit);
  input.addEventListener("blur", () => {
    if (input.value === "" && it.type !== "string") input.value = it.value ?? "";
  });
  return pill;
}

async function save(it, value, row, onSaved) {
  try {
    const res = await bridge.apiPost("settings", { key: it.key, value });
    it.value = res.value;
    row.classList.remove("error");
    onSaved?.(res.value);
    const tip = $("savedTip");
    tip.classList.add("show");
    clearTimeout(save._t);
    save._t = setTimeout(() => tip.classList.remove("show"), 1200);
  } catch (e) {
    row.classList.add("error");
    toast(e.message);
  }
}

// ---------------- 上下文占用 ----------------
function fmtTokens(n) {
  if (n >= 1e6) return (n / 1e6).toFixed(n >= 1e7 ? 0 : 1) + "M";
  if (n >= 1000) return (n / 1000).toFixed(n >= 1e5 ? 0 : 1) + "k";
  return String(n);
}
function ago(sec) {
  if (sec < 60) return "刚刚";
  if (sec < 3600) return `${Math.floor(sec / 60)} 分钟前`;
  if (sec < 86400) return `${Math.floor(sec / 3600)} 小时前`;
  return `${Math.floor(sec / 86400)} 天前`;
}
function ctxLevel(r) {
  return r >= 0.85 ? "hot" : r >= 0.6 ? "warm" : "";
}

async function loadContext() {
  let res;
  try {
    res = await bridge.apiGet("context");
  } catch {
    return;
  }
  const list = res.sessions || [];
  const box = $("ctxCard");
  const pct = (s) => Math.min(1, s.limit ? s.used / s.limit : 0);
  if (!list.length) {
    box.innerHTML = '<h4>上下文</h4><p class="ctx-empty">下一次对话结束后显示。</p>';
    return;
  }
  const m = list[0];
  const r = pct(m);
  box.innerHTML =
    `<h4>上下文</h4>
     <div class="ctx-main" title="${escapeHtml(m.session)}">
       <div class="nums"><b>${fmtTokens(m.used)}</b> / ${fmtTokens(m.limit)}<span>${Math.round(r * 100)}%</span></div>
       <div class="cbar ${ctxLevel(r)}"><i style="width:${(r * 100).toFixed(1)}%"></i></div>
       <div class="who">${escapeHtml(m.session)}</div>
       <div class="who">${escapeHtml(m.model || "")} · ${ago(Math.max(0, res.now - m.at))}</div>
     </div>` +
    list
      .slice(1, 3)
      .map((s) => {
        const k = pct(s);
        return `<div class="ctx-row" title="${escapeHtml(s.session)}：${s.used} / ${s.limit} tokens">
          <span class="n">${escapeHtml(s.session)}</span><div class="cbar ${ctxLevel(k)}"><i style="width:${(k * 100).toFixed(1)}%"></i></div><span>${Math.round(k * 100)}%</span></div>`;
      })
      .join("");
}
setInterval(() => state.mode === "board" && !document.hidden && loadContext(), 15000);

// ---------------- 陪伴日记 ----------------
const diary = { people: [], person: null, entries: [], page: 0 };

async function openDiary() {
  showView("diary");
  const dv = $("diaryView");
  dv.classList.remove("reveal");
  void dv.offsetWidth;
  dv.classList.add("reveal");
  try {
    const res = await bridge.apiGet("people");
    diary.people = res.people || [];
    diary.diaryTime = res.diary_time;
  } catch (e) {
    toast(e.message);
    diary.people = [];
  }
  if (!diary.people.some((p) => p.person === diary.person)) diary.person = diary.people[0]?.person || null;
  renderPeople();
  await loadEntries();
}

function trustWord(t) {
  if (t >= 85) return "无话不谈";
  if (t >= 65) return "很信赖";
  if (t >= 45) return "熟悉";
  if (t >= 25) return "认识";
  return "陌生";
}

function renderPeople() {
  const ul = $("people");
  ul.innerHTML = "";
  $("peopleEmpty").hidden = diary.people.length > 0;
  diary.people.forEach((p) => {
    const li = document.createElement("li");
    li.className = "person" + (p.person === diary.person ? " active" : "");
    li.innerHTML = `
      <div class="pname"><b>${escapeHtml(p.name)}</b><span>${escapeHtml(p.platform)}</span></div>
      <div class="trust"><i style="width:${p.trust}%"></i></div>
      <div class="pmeta">信赖 ${p.trust} · ${trustWord(p.trust)} · ${p.diary_count} 篇</div>`;
    li.addEventListener("click", () => {
      if (diary.person === p.person) return;
      diary.person = p.person;
      renderPeople();
      loadEntries();
    });
    ul.appendChild(li);
  });
}

async function loadEntries() {
  diary.entries = [];
  diary.page = 0;
  if (diary.person) {
    try {
      const res = await bridge.apiGet("diary", { person: diary.person });
      diary.entries = res.entries || [];
    } catch (e) {
      toast(e.message);
    }
  }
  renderPersonHead();
  renderEntry();
}

function fieldEditor(p, field, label) {
  const wrap = document.createElement("div");
  wrap.className = "field";
  const locked = p[field === "call_name" ? "call_locked" : "relation_locked"];
  wrap.innerHTML = `<span class="k">${label}</span>`;
  const input = document.createElement("input");
  input.value = p[field] || "";
  input.placeholder = "还没定";
  input.maxLength = field === "call_name" ? 30 : 60;
  const who = document.createElement("span");
  who.className = "who" + (locked ? " mine" : "");
  who.textContent = locked ? "你定的" : "AI 定的";
  const reset = document.createElement("button");
  reset.type = "button";
  reset.className = "link";
  reset.textContent = "交给 AI";
  reset.hidden = !locked;
  const send = async (value) => {
    try {
      const res = await bridge.apiPost("person", { person: p.person, field, value });
      Object.assign(p, {
        call_name: res.person.call_name,
        relation: res.person.relation,
        call_locked: !!res.person.call_locked,
        relation_locked: !!res.person.relation_locked,
      });
      renderPersonHead();
    } catch (e) {
      toast(e.message);
    }
  };
  input.addEventListener("change", () => {
    const v = input.value.trim();
    if (v === (p[field] || "")) return;
    send(v || null);
  });
  input.addEventListener("keydown", (e) => e.key === "Enter" && input.blur());
  reset.addEventListener("click", () => send(null));
  wrap.append(input, who, reset);
  return wrap;
}

function renderPersonHead() {
  const head = $("personHead");
  head.innerHTML = "";
  const p = diary.people.find((x) => x.person === diary.person);
  if (!p) return;
  const top = document.createElement("div");
  top.className = "ph-top";
  top.innerHTML = `<h2>${escapeHtml(p.name)}</h2><span class="ph-trust">信赖值 <b>${p.trust}</b> / 100</span>`;
  const write = document.createElement("button");
  write.type = "button";
  write.className = "ghost small";
  write.textContent = "现在写今天的";
  write.title = `平时会在每天 ${diary.diaryTime || "23:00"} 自动写`;
  write.addEventListener("click", async () => {
    write.disabled = true;
    write.textContent = "正在写……";
    try {
      await bridge.apiPost("diary/write", { person: p.person });
      const keep = p.person;
      await openDiary();
      diary.person = keep;
    } catch (e) {
      toast(e.message);
      write.disabled = false;
      write.textContent = "现在写今天的";
    }
  });
  top.appendChild(write);
  head.appendChild(top);
  const fields = document.createElement("div");
  fields.className = "fields";
  fields.append(fieldEditor(p, "call_name", "我怎么称呼它"), fieldEditor(p, "relation", "它和我的关系"));
  head.appendChild(fields);
}

function renderEntry() {
  const el = $("entry");
  const e = diary.entries[diary.page];
  $("prevDay").disabled = diary.page >= diary.entries.length - 1;
  $("nextDay").disabled = diary.page <= 0;
  $("pageNo").textContent = diary.entries.length ? `${diary.entries.length - diary.page} / ${diary.entries.length}` : "";
  if (!diary.person) {
    el.innerHTML = '<p class="page-empty">选择左边的一个人，翻开和 TA 的日记。</p>';
    return;
  }
  if (!e) {
    el.innerHTML = `<p class="page-empty">还没有日记。每天 ${escapeHtml(diary.diaryTime || "23:00")} 会把当天的对话写成一篇。</p>`;
    return;
  }
  const d = e.trust_after - e.trust_before;
  const delta = d ? `<span class="${d > 0 ? "up" : "down"}">${d > 0 ? "+" : ""}${d}</span>` : "<span>±0</span>";
  el.innerHTML = `
    <h3 class="date">${escapeHtml(e.date_label)}</h3>
    <section><h4>今天聊了什么</h4><p>${escapeHtml(e.chat)}</p></section>
    <section><h4>我的感想</h4><p>${escapeHtml(e.feeling)}</p></section>
    <section><h4>明天想干什么</h4><p>${escapeHtml(e.tomorrow)}</p></section>
    <p class="trust-line">信赖值 ${e.trust_before} → ${e.trust_after} ${delta}</p>`;
  el.classList.remove("turn");
  void el.offsetWidth;
  el.classList.add("turn");
}

$("prevDay").addEventListener("click", () => {
  if (diary.page < diary.entries.length - 1) {
    diary.page++;
    renderEntry();
  }
});
$("nextDay").addEventListener("click", () => {
  if (diary.page > 0) {
    diary.page--;
    renderEntry();
  }
});

// ---------------- 事件 ----------------
function selectTab(tab) {
  if (state.busy) return;
  state.tab = tab;
  state.current = null;
  if (tab === "diary") {
    openDiary();
    return;
  }
  showView("board");
  loadBoard().catch(() => {});
}

document.querySelectorAll(".tab").forEach((el) => el.addEventListener("click", () => selectTab(el.dataset.tab)));
$("settingsBtn").addEventListener("click", openSettings);
$("backBtn").addEventListener("click", backToBoard);
$("devAi").addEventListener("click", developAi);
$("devClear").addEventListener("click", developClear);
$("devFile").addEventListener("change", (e) => developUpload(e.target.files[0]));
window.addEventListener("resize", () => state.mode === "board" && drawThreads());

await bridge.ready();
showView("board");
loadBoard().catch(() => {});
