"use strict";
/* vidpack GUI page. All settings, labels and conditions come from Python (app.Session.schema,
   built from vidpack/options.py): this file only draws them and sends choices back. */

const vp = { data: null, page: "home", dropTarget: null, run: null, notices: [], customOpen: {},
             pending: null,      // a number typed but not confirmed yet: async () => true when it was taken over
             visit: 0 };         // counts page changes, so that a slow answer does not pull the user back
window.vp = vp;

// ------------------------------------------------------------------ small DOM helpers
function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") el.className = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "text") el.textContent = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat()) {
    if (kid === null || kid === undefined || kid === false) continue;
    el.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return el;
}
const main = () => document.getElementById("main");
function setMain(...kids) {
  const m = main();
  m.replaceChildren(...kids.flat(Infinity).filter(k => k !== null && k !== undefined && k !== false));
  m.scrollTop = 0;
}

function toast(text, level = "info") {
  const t = h("div", { class: `toast ${level}`, text });
  document.getElementById("toasts").append(t);
  setTimeout(() => t.remove(), level === "error" ? 8000 : 4500);
}

async function call(name, ...args) {
  try {
    const r = await window.pywebview.api[name](...args);
    if (r && r.error) { toast(r.error, "error"); return null; }
    return r;
  } catch (e) {
    toast(`${name} 出错：${e}`, "error");
    return null;
  }
}

function fmtTime(sec) {
  if (sec === null || sec === undefined || !isFinite(sec)) return "";
  sec = Math.max(0, Math.round(sec));
  const m = Math.floor(sec / 60), s = sec % 60;
  return m >= 60 ? `${Math.floor(m / 60)}:${String(m % 60).padStart(2, "0")}:${String(s).padStart(2, "0")}`
                 : `${m}:${String(s).padStart(2, "0")}`;
}

// ------------------------------------------------------------------ messages from Python
const handlers = {
  toast: d => toast(d.text, d.level),
  view: d => { vp.data = d; if (["home", "custom", "predict"].includes(vp.page)) show(vp.page); else renderNav(); },
  file: d => runFile(d),
  progress: d => runProgress(d),
  log: d => runLog(d.text, d.level),
  finished: d => runFinished(d),
  done: d => runDone(d),
};
vp.on = (kind, data) => { const f = handlers[kind]; if (f) f(data); };
vp.batch = list => { for (const [kind, data] of list) vp.on(kind, data); };

// ------------------------------------------------------------------ navigation
const NAV = [
  { key: "home", label: "开始" },
  { key: "custom", label: "定制" },
  { sep: true },
  { key: "stats", label: "素材统计" },
  { key: "history", label: "处理记录" },
];

function renderNav() {
  const running = vp.run && !vp.run.done;
  const items = NAV.map(n => n.sep ? h("div", { class: "nav-sep" }) :
    h("button", { class: "nav-item" + (vp.page === n.key ? " active" : ""), disabled: running,
                  onclick: () => go(n.key) }, n.label));
  if (vp.run) items.unshift(h("button", { class: "nav-item" + (vp.page === "run" ? " active" : ""),
                                          onclick: () => show("run") }, running ? `● 正在${vp.run.pv.predict ? "预测" : "压缩"}` : "上次运行结果"));
  document.getElementById("nav-items").replaceChildren(...items);
  const d = vp.data;
  document.getElementById("nav-foot").replaceChildren(
    d ? h("div", {}, h("div", { text: "输入文件夹里" }), h("b", { text: d.input_count })) : "");
}

function show(page, arg) {
  vp.page = page;
  vp.pending = null;
  vp.visit++;
  renderNav();
  ({ home: renderHome, custom: renderCustom, stats: renderStats, history: renderHistory,
     predict: renderPredict, run: renderRun, preview: () => renderPreview(arg) })[page]();
}

// ------------------------------------------------------------------ option lookup
function option(key) {
  for (const g of vp.data.schema.groups) for (const o of g.options) if (o.key === key) return o;
  return null;
}
/* Before anything else happens on the page: take over a number that was typed without pressing 确定.
   False when it is not acceptable (the reason is on screen and the page stays). */
async function takePending() {
  const p = vp.pending;
  return p ? await p() : true;
}
async function go(page) {
  if (await takePending()) show(page);
}

async function setOption(key, value) {
  if (!await takePending()) return;
  const r = await call("set_option", key, value);
  if (r) { vp.data = r; show(vp.page); }
}

// ------------------------------------------------------------------ folders (drop target + picker)
function folderRow(key, withLabel = true) {
  const o = option(key);
  const zone = h("div", { class: "folder", "data-drop": key },
    withLabel ? h("span", { class: "label", text: o.label }) : null,
    h("span", { class: "path", title: o.value || o.empty_label, text: o.value || o.empty_label }),
    h("button", { class: "btn", onclick: async () => { if (!await takePending()) return; const r = await call("pick_folder", key); if (r) { vp.data = r; show(vp.page); } } }, "选择…"),
    o.value ? h("button", { class: "btn", onclick: () => setOption(key, "") }, "默认") : null);
  return zone;
}
function foldersCard() {
  return h("div", { class: "card" },
    h("h2", { text: "文件夹" }),
    h("p", { class: "card-help", text: "可以把文件夹从资源管理器拖进窗口：拖到输出那一行设为输出文件夹，拖到其他地方设为输入文件夹。" }),
    h("div", { class: "folders" }, folderRow("input"), folderRow("output")));
}

// ------------------------------------------------------------------ home
function renderHome() {
  const s = vp.data.schema;
  const act = k => s.actions.find(a => a.key === k);
  const start = (k, primary) => h("button", { class: "start" + (primary ? " primary" : ""), onclick: () => prepare(k) },
    h("b", { text: act(k).label }), h("span", { text: act(k).help }));
  setMain(
    h("h1", { text: "开始" }),
    h("p", { class: "sub", text: "选一种方式，先看预览，确认后才会开始压缩。原文件绝不修改。" }),
    ...vp.notices.map(n => h("div", { class: "notice warning", text: "注意：" + n })),
    h("div", { class: "starts" }, start("quick", true), start("last"), start("test")),
    h("div", { class: "card" }, h("div", { class: "row" },
      h("div", {}, h("h2", { text: act("predict").label }), h("span", { class: "muted", text: act("predict").help })),
      h("div", { class: "spacer" }),
      h("button", { class: "btn", onclick: () => show("predict") }, "预测 CQ…"))),
    foldersCard(),
    h("div", { class: "card" }, h("h2", { text: "上次的设置" }),
      h("div", { class: "row" }, h("span", { class: "summary", text: s.summary }), h("div", { class: "spacer" }),
        h("button", { class: "btn", onclick: () => show("custom") }, "定制…"))));
}

// ------------------------------------------------------------------ custom: one generic control per option
function segment(o, choices, current, onPick) {
  return h("div", { class: "seg" }, choices.map(c => {
    const [main, ...rest] = String(c.label).split(/\s{2,}/);
    return h("button", { class: JSON.stringify(c.value) === JSON.stringify(current) ? "on" : "",
                         title: c.disabled || c.help || "", disabled: !!c.disabled, onclick: () => onPick(c.value) },
      main, rest.length ? h("small", { text: rest.join(" ") }) : (c.small ? h("small", { text: c.small }) : null));
  }));
}

function customInputs(o) {
  const c = o.custom;
  const scale = c.scale || 1;
  const cur = [o.value === null ? "" : (c.base || 0) + o.value / scale];
  const inputs = cur.map(v => h("input", { type: "number", min: c.min, max: c.max, step: "any", value: v }));
  const take = async () => {
    const r = await call("set_custom", o.key, inputs.map(i => i.value));
    if (r) { vp.data = r; vp.pending = null; }
    return !!r;
  };
  const apply = async () => { if (await take()) show(vp.page); };
  inputs.forEach(i => {
    i.addEventListener("keydown", e => { if (e.key === "Enter") apply(); });
    i.addEventListener("input", async () => {
      const other = vp.pending;            // typed into another field before: take that one over first
      const empty = o.value === null && inputs.every(x => x.value === "");      // nothing there before or now
      vp.pending = empty ? null : take;
      if (other && other !== take && await other()) vp.pending = take;
    });
  });
  return h("span", { class: "custom" },
    inputs[0], c.unit ? h("span", { text: c.unit }) : null,
    h("button", { class: "btn", onclick: apply }, "确定"));
}

function control(o) {
  if (o.type === "dir") return folderRow(o.key, false);
  let choices = o.choices.map(c => ({ ...c }));
  if (o.type === "qrel") choices = choices.map(c => ({ ...c, small: c.help }));
  if (o.type === "number") choices = choices.map(c => ({ ...c, small: c.help }));
  const known = choices.some(c => JSON.stringify(c.value) === JSON.stringify(o.value));
  const parts = choices.length
    ? [segment(o, choices, o.value, v => { vp.customOpen[o.key] = false; setOption(o.key, v); })] : [];
  if (o.custom) {
    const open = vp.customOpen[o.key] || !known;
    parts.push(open ? customInputs(o)
                    : h("button", { class: "btn", style: "margin-left:8px", onclick: async () => {
                        if (await takePending()) { vp.customOpen[o.key] = true; show(vp.page); } } }, "自定义…"));
  }
  return h("div", { class: "row" }, parts);
}

function optionRow(o) {
  const showValue = o.type !== "choice" && o.type !== "dir";
  const picked = o.type === "choice" ? o.choices.find(c => JSON.stringify(c.value) === JSON.stringify(o.value)) : null;
  const help = [picked && picked.help ? `${picked.label}：${picked.help}` : "", o.help].filter(Boolean).join("　");
  return h("div", { class: "opt" },
    h("div", {}, h("div", { class: "name", text: o.label }), showValue ? h("div", { class: "value", text: o.text }) : null),
    control(o),
    help ? h("div", { class: "help", text: help }) : null);
}

function renderCustom() {
  const s = vp.data.schema;
  const cards = s.groups.filter(g => !g.own_page).map(g => {
    const opts = g.options.filter(o => o.visible);
    return h("div", { class: "card" },
      h("h2", { text: g.label }),
      g.help ? h("p", { class: "card-help", text: g.help }) : null,
      opts.map(optionRow));
  });
  setMain(
    h("div", { class: "row" },
      h("div", {}, h("h1", { text: "定制" }), h("p", { class: "sub", text: "改动会自动保存，下次“按上次设置开始”就用这些设置。" })),
      h("div", { class: "spacer" }),
      h("button", { class: "btn big", onclick: () => go("predict") }, "预测 CQ"),
      h("button", { class: "btn primary big", onclick: () => prepare("custom") }, "▶ 开始压缩")),
    h("div", { class: "card" }, h("div", { class: "row" }, h("span", { class: "muted", text: "当前" }),
      h("span", { class: "summary", text: s.summary }))),
    cards,
    h("div", { class: "row" }, h("div", { class: "spacer" }),
      h("button", { class: "btn", onclick: async () => {
        if (!confirm("把定制里的所有设置恢复成默认值？")) return;
        const r = await call("reset"); if (r) { vp.data = r; show("custom"); toast("已恢复默认", "success"); } } }, "恢复默认")));
}

// ------------------------------------------------------------------ prediction (find the CQ, compress nothing)
function renderPredict() {
  const g = vp.data.schema.groups.find(x => x.key === "predict");
  setMain(
    h("div", { class: "row" },
      h("div", {}, h("h1", { text: g.label }), h("p", { class: "sub", text: g.help })),
      h("div", { class: "spacer" }),
      h("button", { class: "btn primary big", onclick: () => prepare("predict") }, "▶ 开始预测")),
    h("div", { class: "card" }, h("h2", { text: "文件夹" }), h("div", { class: "folders" }, folderRow("input"))),
    h("div", { class: "card" }, h("h2", { text: "选项" }), g.options.filter(o => o.visible).map(optionRow)));
}

// ------------------------------------------------------------------ preview
async function prepare(kind) {
  if (!await takePending()) return;
  const visit = ++vp.visit;
  setMain(h("div", { class: "loading" }, h("div", { class: "spinner" }), h("div", { text: "正在读取视频信息……" })));
  const pv = await call("prepare", kind);
  vp.backTo = ["custom", "predict"].includes(kind) ? kind : "home";
  if (visit !== vp.visit) return;          // the user went to another page meanwhile
  if (!pv) { show(vp.backTo); return; }
  show("preview", pv);
}

function table(heads, rows) {
  return h("table", {}, h("thead", {}, h("tr", {}, heads.map(x => h("th", { text: x })))),
    h("tbody", {}, rows.map(r => h("tr", {}, r.map(c => h("td", { text: c }))))));
}

function renderPreview(pv) {
  const kv = (k, v) => [h("div", { class: "k", text: k }), h("div", { text: v })];
  const n = pv.to_encode, verb = pv.predict ? "预测" : "压缩";
  setMain(
    h("div", { class: "row" },
      h("div", {}, h("h1", { text: "预览" }), h("p", { class: "sub", text: `还没有开始${verb}。` })),
      h("div", { class: "spacer" }),
      h("button", { class: "btn", onclick: () => show(vp.backTo) }, "返回"),
      n ? h("button", { class: "btn primary big", onclick: () => startRun(pv) }, `▶ 开始${verb}（${n} 个文件）`) : null),
    h("div", { class: "card" }, h("div", { class: "kv" },
      pv.origin ? kv("设置", pv.origin) : null,
      kv("输入", pv.in_dir), kv("输出", pv.out_dir),
      kv("编码", `${pv.encoder}　${pv.quality}${pv.aq ? "　AQ 开" : ""}${pv.test ? "　" + pv.test : ""}`),
      pv.predict ? null : kv("处理", pv.handling),
      kv("视频", (pv.predict ? `共 ${pv.total} 个` : `共 ${pv.total} 个：要压 ${n} 个，跳过 ${pv.skipped_count} 个`) + (pv.failed_count ? `，无法读取 ${pv.failed_count} 个` : "")))),
    pv.messages.map(m => h("div", { class: `notice ${m.level === "error" ? "error" : m.level === "warning" ? "warning" : "info"}`, text: m.text })),
    n ? h("div", { class: "card" }, table(pv.heads, pv.rows)) : h("div", { class: "notice info", text: `没有需要${verb}的文件。` }),
    pv.skipped.length ? h("div", { class: "card" }, h("h2", { text: `跳过（之前已完成）${pv.skipped.length} 个` }),
      h("div", { class: "muted", text: pv.skipped.slice(0, 50).join("、") + (pv.skipped.length > 50 ? " ……" : "") })) : null,
    pv.failed.map(f => h("div", { class: "notice error", text: `无法读取：${f.rel}（${f.reason}）` })),
    h("div", { class: "card" }, h("div", { class: "muted", text: "等效命令（在 app 文件夹里）" }),
      h("div", { class: "mono", text: pv.command })));
}

// ------------------------------------------------------------------ run
async function startRun(pv) {
  if (vp.run && !vp.run.done) return;      // a double click
  vp.run = { pv, total: pv.to_encode, index: 0, fraction: 0, results: [], log: [], done: null, stopping: false };
  const r = await call("start");
  if (!r) { vp.run = null; return; }
  show("run");
}

function renderRun() {
  const R = vp.run;
  if (!R) return show("home");
  const logEl = h("div", { class: "log", id: "run-log" });
  for (const l of R.log) logEl.append(h("div", { class: l.cls, text: l.text }));
  const head = R.done ? doneCard(R.done) : h("div", { class: "card" },
    h("div", { class: "row" },
      h("div", {}, h("div", { class: "muted", id: "run-count", text: runCountText() }),
        h("div", { style: "font-size:16px;font-weight:600", id: "run-file", text: R.file ? `${R.file.source} → ${R.file.output}` : "准备中……" })),
      h("div", { class: "spacer" }),
      h("button", { class: "btn danger", id: "run-stop", disabled: R.stopping, onclick: stopRun }, R.stopping ? "正在停止……" : "■ 停止")),
    h("div", { style: "margin:14px 0 6px", class: "muted", id: "run-desc", text: R.file ? R.file.description : "" }),
    h("div", { class: "bar", style: "margin:8px 0" }, h("div", { id: "run-bar" })),
    h("div", { class: "row muted" }, h("span", { id: "run-speed", text: "" }), h("div", { class: "spacer" }), h("span", { id: "run-eta", text: "" })),
    h("div", { class: "muted", style: "margin-top:12px", text: "全部" }),
    h("div", { class: "bar total", style: "margin:6px 0" }, h("div", { id: "run-total" })));
  setMain(h("h1", { text: R.done ? "完成" : R.pv.predict ? "正在预测" : "正在压缩" }),
    h("p", { class: "sub", text: R.done ? "" : R.pv.predict
      ? "可以随时停止：正在预测的文件不写记录，临时文件会删除；已经预测完的保留。" : "可以随时停止：未完成的文件会删除，下次从这里继续（包括自动寻找 CQ 的试编码阶段）。" }),
    head,
    R.done && R.done.rows && R.done.rows.length
      ? h("div", { class: "card", style: "overflow-x:auto" }, h("h2", { text: "预测汇总" }), table(R.done.heads, R.done.rows))
      : R.results.length ? h("div", { class: "card" }, h("h2", { text: "各文件结果" }), resultsTable(R.results, R.pv.predict)) : null,
    h("div", { class: "card" }, h("h2", { text: "日志" }), logEl));
  logEl.scrollTop = logEl.scrollHeight;
  updateBars();
}

function runCountText() {
  const R = vp.run;
  return R.file ? `第 ${R.file.index} / ${R.file.total} 个` : `共 ${R.total} 个`;
}

function updateBars() {
  const R = vp.run;
  const bar = document.getElementById("run-bar"), tot = document.getElementById("run-total");
  if (bar) bar.style.width = `${(R.fraction * 100).toFixed(1)}%`;
  if (tot && R.total) tot.style.width = `${(((R.file ? R.file.index - 1 : 0) + R.fraction) / R.total * 100).toFixed(1)}%`;
}

function runFile(d) {
  const R = vp.run; if (!R) return;
  R.file = d; R.fraction = 0;
  runLog(`[${d.index}/${d.total}] ${d.source}  →  ${d.output}`, "file");
  if (vp.page !== "run") return;
  const set = (id, t) => { const e = document.getElementById(id); if (e) e.textContent = t; };
  set("run-file", `${d.source} → ${d.output}`); set("run-desc", d.description); set("run-count", runCountText());
  set("run-speed", ""); set("run-eta", "");
  updateBars();
}

function runProgress(d) {
  const R = vp.run; if (!R) return;
  R.fraction = d.fraction;
  if (vp.page !== "run") return;
  const sp = document.getElementById("run-speed"), eta = document.getElementById("run-eta");
  if (sp) sp.textContent = `${(d.fraction * 100).toFixed(1)}%　${d.speed || ""}${d.fps ? "　" + Math.round(d.fps) + " fps" : ""}`;
  if (eta) eta.textContent = d.eta !== null && d.eta !== undefined ? `这个文件还剩 ${fmtTime(d.eta)}` : "";
  updateBars();
}

function runLog(text, level) {
  const R = vp.run; if (!R) return;
  const line = { text, cls: level === "file" ? "file" : level };
  R.log.push(line);
  if (R.log.length > 3000) R.log.splice(0, R.log.length - 3000);
  const el = document.getElementById("run-log");
  if (el && vp.page === "run") {
    const stick = el.scrollTop + el.clientHeight >= el.scrollHeight - 30;
    el.append(h("div", { class: line.cls, text }));
    if (stick) el.scrollTop = el.scrollHeight;
  }
}

function runFinished(d) {
  const R = vp.run; if (!R) return;
  R.results.push(d); R.fraction = 1;
  if (vp.page === "run") renderRun();
}

function runDone(d) {
  const R = vp.run; if (!R) return;
  R.done = d; R.fraction = 1;
  if (d.results && d.results.length) R.results = d.results;
  renderNav();
  if (vp.page === "run") renderRun();
  toast(d.error ? `出错：${d.error}` : d.cancelled ? "已停止" : d.predict ? "预测完成" : "压缩完成", d.error ? "error" : d.cancelled ? "warning" : "success");
}

async function stopRun() {
  const R = vp.run; if (!R || R.stopping) return;
  R.stopping = true;
  const b = document.getElementById("run-stop");
  if (b) { b.disabled = true; b.textContent = "正在停止……"; }
  await call("stop");
}

function statusClass(s) {
  return s === "成功" ? "ok" : s === "失败" || s === "成品检查失败" ? "err" : s === "跳过" ? "" : "warn";
}

function resultsTable(results, predict) {
  return h("table", {},
    h("thead", {}, h("tr", {}, [predict ? "文件" : "输出文件", "状态", "原大小", predict ? "估算大小" : "输出", "压缩率", "质量", "耗时"].map(x => h("th", { text: x })))),
    h("tbody", {}, results.map(r => h("tr", { title: (r.notes || []).join("\n") },
      h("td", { text: r.output || r.source }),
      h("td", {}, h("span", { class: `status ${statusClass(r.status)}`, text: r.status })),
      h("td", { text: r.in }), h("td", { text: r.out }), h("td", { text: r.ratio }),
      h("td", { text: r.quality ? `${vp.data.schema.q_word} ${r.quality}（${r.q_note}）` : r.q_note }),
      h("td", { text: r.seconds ? fmtTime(r.seconds) : "" })))));
}

function doneCard(d) {
  if (!d.counts) {
    return h("div", { class: `notice ${d.error ? "error" : "warning"}`, text: d.error ? `出错：${d.error}` : d.predict ? "已停止。" : "已停止。未完成的文件已删除，下次从这里继续。" });
  }
  const c = d.counts;
  if (d.predict) {
    return h("div", {},
      d.cancelled ? h("div", { class: "notice warning", text: "已中途停止：没预测完的文件不写记录，临时文件已删除。" }) : null,
      h("div", { class: "notice info", text: `预测 ${c.ok} 个，跳过 ${c.skipped} 个，失败 ${c.failed} 个。没有生成任何压缩文件，原文件没有被修改。` }),
      d.report ? h("p", { class: "muted", text: `汇总表：${d.report}` }) : null,
      h("div", { class: "row", style: "margin-bottom:16px" },
        d.output_dir ? h("button", { class: "btn primary", onclick: () => call("open_folder", d.output_dir) }, "打开汇总表文件夹") : null,
        h("button", { class: "btn", onclick: () => show("home") }, "回到开始")));
  }
  const box = (label, big, small) => h("div", { class: "card", style: "margin:0" },
    h("div", { class: "muted", text: label }), h("div", { class: "big-num", text: big }), h("div", { class: "muted", text: small }));
  return h("div", {},
    d.cancelled ? h("div", { class: "notice warning", text: "已中途停止：未完成的文件已删除，下次从这里继续。" }) : null,
    d.error ? h("div", { class: "notice error", text: `出错：${d.error}` }) : null,
    c.check ? h("div", { class: "notice error", text: `有 ${c.check} 个文件没通过成品检查，没有用压缩版。原因见下面的日志。` }) : null,
    h("div", { class: "stats-grid", style: "margin-bottom:16px" },
      box("文件", `${c.ok} 成功`, `比原文件大 ${c.larger}，跳过 ${c.skipped}，失败 ${c.failed}` + (c.check ? `，成品检查失败 ${c.check}` : "")),
      box("本次节省", d.this_run.saved, `${d.this_run.in} → ${d.this_run.out}` + (d.this_run.pct ? `（${d.this_run.pct}）` : "")),
      box("输出文件夹累计", `${d.all.files} 个`, `${d.all.in} → ${d.all.out}` + (d.all.pct ? `（节省 ${d.all.pct}）` : ""))),
    h("div", { class: "row", style: "margin-bottom:16px" },
      h("button", { class: "btn primary", onclick: () => call("open_folder", d.output_dir) }, "打开输出文件夹"),
      h("button", { class: "btn", onclick: () => show("home") }, "回到开始"),
      h("div", { class: "spacer" }),
      h("span", { class: "muted", text: d.test ? "测试运行（只压了前一段，不算完成）" : "原文件没有被修改" })));
}

// ------------------------------------------------------------------ statistics and history
async function renderStats() {
  setMain(h("div", { class: "loading" }, h("div", { class: "spinner" })));
  const t = await call("stats"); if (!t || vp.page !== "stats") return;
  setMain(h("h1", { text: "素材统计" }), h("p", { class: "sub", text: t.title }),
    h("div", { class: "card" }, t.rows.length ? table(t.heads, t.rows) : h("div", { class: "muted", text: t.empty })),
    t.rows.length ? h("div", { class: "card" },
      h("h2", { text: t.suggestions.length ? t.suggestions_title : "建议" }),
      t.suggestions.length ? t.suggestions.map(s => h("div", { text: s })) : h("div", { class: "muted", text: t.no_suggestions })) : null);
}

async function renderHistory() {
  setMain(h("div", { class: "loading" }, h("div", { class: "spinner" })));
  const t = await call("history", vp.historyKind || "all"); if (!t || vp.page !== "history") return;
  const pick = h("select", { onchange: e => { vp.historyKind = e.target.value; show("history"); } },
    t.kinds.map(k => h("option", { value: k.key, selected: k.key === t.kind }, k.label)));
  setMain(h("h1", { text: "处理记录" }), h("p", { class: "sub", text: `${t.title}。完整记录：${t.csv}` }),
    h("div", { class: "row", style: "margin-bottom:12px" }, h("span", { class: "muted", text: "记录类型" }), pick),
    h("div", { class: "card" }, t.rows.length ? table(t.heads, t.rows) : h("div", { class: "muted", text: t.empty })));
}

// ------------------------------------------------------------------ drag and drop (the path itself is read by Python)
function dropKey(e) {
  const el = e.target && e.target.closest ? e.target.closest("[data-drop]") : null;
  return el ? el.getAttribute("data-drop") : "input";
}
let dragDepth = 0;
window.addEventListener("dragenter", e => { e.preventDefault(); dragDepth++; document.body.classList.add("dragging"); }, true);
window.addEventListener("dragleave", e => { if (--dragDepth <= 0) { dragDepth = 0; document.body.classList.remove("dragging"); } }, true);
window.addEventListener("dragover", e => {
  e.preventDefault();
  const running = vp.run && !vp.run.done;
  vp.dropTarget = running ? null : dropKey(e);
  document.querySelectorAll(".folder").forEach(f => f.classList.toggle("over", f.getAttribute("data-drop") === vp.dropTarget && f.contains(e.target)));
  document.getElementById("drop-hint-target").textContent = vp.dropTarget === "output" ? "输出文件夹" : "输入文件夹";
}, true);
window.addEventListener("drop", e => {
  e.preventDefault(); dragDepth = 0;
  document.body.classList.remove("dragging");
  document.querySelectorAll(".folder.over").forEach(f => f.classList.remove("over"));
}, true);

// ------------------------------------------------------------------ start-up
window.addEventListener("pywebviewready", async () => {
  const r = await window.pywebview.api.init();
  if (r.error) {
    setMain(h("h1", { text: "无法启动" }), h("div", { class: "notice error", text: r.error }),
      h("p", { class: "muted", text: "检查 FFmpeg 是否已安装，或 app/settings.local.json 里的 tools.ffmpeg_dir。" }));
    return;
  }
  vp.data = r.view;
  vp.notices = r.notices || [];
  document.getElementById("version").textContent = r.version;
  show("home");
});
