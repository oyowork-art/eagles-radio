// Eagles Radio for ChromeOS Flex（ブラウザで動く版）
// 設定は localStorage にだけ保存する。URL などはどこにも送らない。
"use strict";
const HLS_JS = "https://cdn.jsdelivr.net/npm/hls.js@1.7.4/dist/hls.min.js";
const KEY = "eagles-radio";
const DEFAULT = {
  stations: [{ id: "rakuten", name: "Rakuten.FM TOHOKU", url: "" }],
  current: "rakuten",
  auto: false,
  speaker: "",
};
const ICON_PLAY = '<svg viewBox="0 0 24 24" fill="currentColor"><path d="M8 5v14l11-7z"/></svg>';
const ICON_STOP = '<svg viewBox="0 0 24 24" fill="currentColor"><rect x="6" y="6" width="12" height="12" rx="2"/></svg>';

const $ = (id) => document.getElementById(id);
const audio = $("audio");
let cfg = load();
let want = false;      // 流したい状態か（止めたのが人かどうか）
let hls = null;
let retryTimer = null;
let spkPresent = null; // 選んだスピーカーが今つながっているか

function load() {
  try { return Object.assign({}, DEFAULT, JSON.parse(localStorage.getItem(KEY)) || {}); }
  catch { return structuredClone(DEFAULT); }
}
function save() { localStorage.setItem(KEY, JSON.stringify(cfg)); }
function cur() { return cfg.stations.find((s) => s.id === cfg.current) || cfg.stations[0]; }
function validUrl(u) { return /^https?:\/\/\S+$/.test(u || ""); }
function toast(msg) { const t = $("toast"); t.textContent = msg; t.classList.add("show"); clearTimeout(t._h); t._h = setTimeout(() => t.classList.remove("show"), 2600); }
function esc(s) { return String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c])); }

// ---- 再生 ----
function loadHlsJs() {
  if (window.Hls) return Promise.resolve();
  return new Promise((ok, ng) => { const s = document.createElement("script"); s.src = HLS_JS; s.onload = ok; s.onerror = ng; document.head.appendChild(s); });
}
function teardown() {
  clearTimeout(retryTimer);
  if (hls) { hls.destroy(); hls = null; }
  audio.pause(); audio.removeAttribute("src"); audio.load();
}
async function start() {
  const st = cur();
  teardown();
  if (!st || !validUrl(st.url)) { want = false; render(); return; }
  want = true; setStatus("つないでいます…");
  try {
    const isHls = /\.m3u8(\?|$)/i.test(st.url);
    if (isHls && !audio.canPlayType("application/vnd.apple.mpegurl")) {
      await loadHlsJs();
      hls = new Hls({ liveSyncDurationCount: 3, maxBufferLength: 30 });
      hls.on(Hls.Events.ERROR, (_, d) => { if (d.fatal) retry(); });
      hls.loadSource(st.url); hls.attachMedia(audio);
    } else {
      audio.src = st.url;
    }
    await audio.play();
  } catch (e) {
    if (e && e.name === "NotAllowedError") { want = false; setStatus("▶ を押してください"); toast("最初の1回は ▶ を押してください"); }
    else retry();
  }
  render();
}
function stop() { want = false; teardown(); render(); }
function toggle() { (want ? stop : start)(); }
function retry() {
  if (!want) return;
  setStatus("つなぎ直しています…");
  clearTimeout(retryTimer);
  retryTimer = setTimeout(() => { if (want) start(); }, 5000);
}
audio.addEventListener("playing", () => { setStatus("再生中"); render(); });
audio.addEventListener("waiting", () => setStatus("読み込み中…"));
audio.addEventListener("error", () => { if (!hls) retry(); });
audio.addEventListener("ended", retry);
// 「stalled」は流れていても出るので使わない。20秒進まなければつなぎ直す
let lastT = 0, still = 0;
setInterval(() => {
  if (!want) { still = 0; return; }
  if (audio.currentTime === lastT) { if (++still >= 4) { still = 0; retry(); } } else still = 0;
  lastT = audio.currentTime;
}, 5000);

function select(id) { cfg.current = id; save(); if (want) start(); else render(); }
function step(d) {
  const i = cfg.stations.findIndex((s) => s.id === cfg.current);
  const n = cfg.stations.length; select(cfg.stations[(i + d + n) % n].id);
}

// ---- スピーカーのボタン（メディアキー） ----
if ("mediaSession" in navigator) {
  const ms = navigator.mediaSession;
  ms.setActionHandler("play", () => start());
  ms.setActionHandler("pause", () => stop());
  ms.setActionHandler("stop", () => stop());
  ms.setActionHandler("nexttrack", () => step(1));
  ms.setActionHandler("previoustrack", () => step(-1));
}

// ---- 電源を入れたら流す（つながっているスピーカーの名前で見分ける） ----
async function outputs() {
  const list = await navigator.mediaDevices.enumerateDevices();
  return list.filter((d) => d.kind === "audiooutput" && d.deviceId !== "default" && d.deviceId !== "communications" && d.label);
}
async function hasLabels() {
  const list = await navigator.mediaDevices.enumerateDevices();
  return list.some((d) => d.label);
}
async function askPermission() {
  try {
    const s = await navigator.mediaDevices.getUserMedia({ audio: true });
    s.getTracks().forEach((t) => t.stop());
  } catch { toast("許可がないので、スピーカーの名前が読めません"); }
  await refreshSpeakers();
}
async function refreshSpeakers() {
  if (!cfg.auto) return renderAuto();
  if (!(await hasLabels())) { $("permRow").hidden = false; $("spkRow").hidden = true; $("spkNow").textContent = ""; return; }
  $("permRow").hidden = true; $("spkRow").hidden = false;
  const outs = await outputs();
  const names = [...new Set(outs.map((d) => d.label))];
  if (cfg.speaker && !names.includes(cfg.speaker)) names.push(cfg.speaker);
  $("spk").innerHTML = '<option value="">スピーカーをえらぶ（電源を入れた状態で）</option>' +
    names.map((n) => `<option ${n === cfg.speaker ? "selected" : ""}>${esc(n)}</option>`).join("");
  const now = !!cfg.speaker && outs.some((d) => d.label === cfg.speaker);
  $("spkNow").textContent = cfg.speaker ? (now ? "● つながっています" : "○ つながっていません（電源を入れると流れます）") : "";
  return now;
}
async function onDeviceChange() {
  if (!cfg.auto || !cfg.speaker) return refreshSpeakers();
  const now = await refreshSpeakers();
  if (spkPresent === false && now) { toast("スピーカーがつながりました"); setTimeout(() => { if (spkPresent && !want) start(); }, 3000); }  // つながってすぐは音が切れやすいので少し待つ
  if (spkPresent === true && !now && want) { stop(); toast("スピーカーが切れたので止めました"); }
  spkPresent = now;
}
navigator.mediaDevices && navigator.mediaDevices.addEventListener("devicechange", onDeviceChange);
function renderAuto() { $("auto").checked = cfg.auto; $("autoBox").hidden = !cfg.auto; }

// ---- 画面 ----
function setStatus(s) { $("status").textContent = s; }
function render() {
  const st = cur();
  const playing = want && !audio.paused;
  $("stName").textContent = st ? st.name : "-";
  $("play").innerHTML = want ? ICON_STOP : ICON_PLAY;
  $("hero").classList.toggle("playing", playing);
  $("pill").textContent = want ? "LIVE" : "停止中"; $("pill").classList.toggle("live", want);
  if (!want && !/押して/.test($("status").textContent)) setStatus("停止中");
  $("needurl").hidden = !(st && !validUrl(st.url));
  if ("mediaSession" in navigator) {
    navigator.mediaSession.metadata = new MediaMetadata({ title: st ? st.name : "", artist: "Eagles Radio", artwork: [{ src: "icon-512.png", sizes: "512x512", type: "image/png" }] });
    navigator.mediaSession.playbackState = want ? "playing" : "paused";
  }
  renderList(); renderAuto();
}
function renderList() {
  $("stList").innerHTML = cfg.stations.map((s) => `
    <div class="item" data-id="${s.id}">
      <div class="t">${esc(s.name)}${s.id === cfg.current ? "　<small style=\"color:var(--accent)\">● えらんでいる局</small>" : ""}</div>
      <div class="s">${validUrl(s.url) ? "URL 入力済み" : "URL がまだ"}</div>
      <div class="acts"><button class="btn" data-a="edit">編集</button><button class="btn" data-a="del">削除</button></div>
      <form hidden><input type="text" name="name" placeholder="局の名前" value="${esc(s.name)}" required>
        <input type="url" name="url" placeholder="https://…/playlist.m3u8 など" value="${esc(s.url)}">
        <div class="acts" style="margin-top:0"><button class="btn pri">保存</button><button class="btn" type="button" data-a="cancel">やめる</button></div></form>
    </div>`).join("");
}
$("stList").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-a]"); if (!b) return;
  const item = b.closest(".item"), id = item.dataset.id, form = item.querySelector("form");
  if (b.dataset.a === "edit") { form.hidden = false; item.querySelector(".acts").hidden = true; form.url.focus(); }
  if (b.dataset.a === "cancel") renderList();
  if (b.dataset.a === "del") {
    if (cfg.stations.length === 1) return toast("最後の1局は消せません");
    if (!confirm("この局を消しますか？")) return;
    cfg.stations = cfg.stations.filter((s) => s.id !== id);
    if (cfg.current === id) { cfg.current = cfg.stations[0].id; if (want) stop(); }
    save(); render();
  }
});
$("stList").addEventListener("submit", (e) => {
  e.preventDefault();
  const f = e.target, id = f.closest(".item").dataset.id, s = cfg.stations.find((x) => x.id === id);
  const url = f.url.value.trim();
  if (url && !validUrl(url)) return toast("http:// か https:// で始まる URL を入れてください");
  const changed = s.url !== url;
  s.name = f.name.value.trim() || s.name; s.url = url; save();
  toast("保存しました");
  if (changed && id === cfg.current && want) start(); else render();
});
$("addBtn").onclick = () => {
  const id = "st" + Date.now().toString(36);
  cfg.stations.push({ id, name: "新しい局", url: "" }); save(); render();
  const item = document.querySelector(`.item[data-id="${id}"]`);
  item.querySelector('[data-a="edit"]').click(); item.scrollIntoView({ behavior: "smooth", block: "center" });
};
$("needurl").onclick = () => { const item = document.querySelector(`.item[data-id="${cfg.current}"]`); item.scrollIntoView({ behavior: "smooth", block: "center" }); item.querySelector('[data-a="edit"]').click(); };

function openHalf(open) { $("half").classList.toggle("open", open); $("scrim").classList.toggle("open", open); }
$("pickBtn").onclick = () => {
  $("opts").innerHTML = cfg.stations.map((s) => `<button class="opt ${s.id === cfg.current ? "on" : ""}" data-id="${s.id}"><span class="ck"></span><span>${esc(s.name)}</span></button>`).join("");
  openHalf(true);
};
$("opts").onclick = (e) => { const b = e.target.closest(".opt"); if (b) { openHalf(false); select(b.dataset.id); } };
$("scrim").onclick = $("closeHalf").onclick = () => openHalf(false);
$("play").onclick = toggle;
$("prev").onclick = () => step(-1);
$("next").onclick = () => step(1);
$("auto").onchange = async (e) => { cfg.auto = e.target.checked; save(); renderAuto(); spkPresent = await refreshSpeakers(); };
$("perm").onclick = askPermission;
$("spk").onchange = async (e) => { cfg.speaker = e.target.value; save(); spkPresent = await refreshSpeakers(); };

// ---- 起動 ----
if ("serviceWorker" in navigator) navigator.serviceWorker.register("sw.js");
render();
(async () => {
  if (!cfg.auto) return;
  spkPresent = await refreshSpeakers();
  if (spkPresent) start(); // 起動したときにもうつながっていれば流す（ブラウザが止めたら ▶ の案内を出す）
})();
