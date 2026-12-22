"""Telegram Mini App stem player for previewing separated audio tracks."""

from __future__ import annotations

import asyncio
import html
import json
import re
import time
from pathlib import Path

from aiohttp import web

KEY_RE = re.compile(r"^[0-9a-f]{32}$")

STEM_GROUPS: dict[str, tuple[tuple[str, str, str], ...]] = {
    "main": (
        ("vocals", "Вокал", "vocal"),
        ("instrumental", "Инструментал", "inst"),
    ),
    "vocal-detail": (
        ("lead", "Основной вокал", "vocal"),
        ("backing", "Бэк-вокал", "backing"),
    ),
    "inst-detail": (
        ("drums", "Ударные", "drums"),
        ("bass", "Бас", "bass"),
        ("guitar", "Гитара", "guitar"),
        ("piano", "Пианино", "piano"),
        ("other", "Прочее", "other"),
    ),
}


def resolve_stem_group(data_dir: Path, key: str, group: str) -> tuple[dict, Path, list[dict]] | None:
    if not KEY_RE.fullmatch(key) or group not in STEM_GROUPS:
        return None
    root = data_dir / "modal-tests"
    card_path = root / f"{key}.json"
    if not card_path.is_file():
        return None
    try:
        card = json.loads(card_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if time.time() >= float(card.get("expires_at") or 0):
        return None
    stem_dir = root / key if group == "main" else root / key / group
    stems = []
    for name, label, icon in STEM_GROUPS[group]:
        path = stem_dir / f"{name}.mp3"
        if not path.is_file():
            return None
        stems.append({
            "id": name,
            "label": label,
            "icon": icon,
            "url": f"/stems/{key}/{group}/{name}.mp3",
        })
    return card, stem_dir, stems


def render_stem_player_html(card: dict, stems: list[dict]) -> str:
    title = str(card.get("title") or "Дорожки").strip()
    artist = str(card.get("artist") or "").strip()
    subtitle = f"{artist} — {title}" if artist else title
    payload = json.dumps({"title": subtitle, "stems": stems}, ensure_ascii=False).replace("</", "<\\/")
    return f"""<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no">
<title>{html.escape(subtitle)} · Stem Player</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
  :root {{
    --bg: #d9dce0;
    --card: #ffffff;
    --row: #f6f7f9;
    --control: #e8eaee;
    --text: #1c1f24;
    --muted: #98a0aa;
    --accent: #facc15;
    --accent-dark: #c99d00;
    --wave-idle: #cfd5dd;
    --dark-btn: #23272e;
  }}
  * {{ box-sizing: border-box; -webkit-tap-highlight-color: transparent; user-select: none; }}
  html, body {{ margin: 0; padding: 0; background: var(--bg); color: var(--text); font-family: -apple-system, BlinkMacSystemFont, "SF Pro Display", "Segoe UI", Roboto, sans-serif; }}
  .wrap {{ max-width: 480px; margin: 0 auto; padding: 14px 12px 24px; }}
  .topbar {{ margin-bottom: 12px; padding: 0 2px; }}
  .track-title {{ margin: 0; font-size: 20px; font-weight: 600; letter-spacing: -0.02em; line-height: 1.2; color: var(--text); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }}
  .panel {{
    background: var(--card); border-radius: 18px; padding: 14px 12px 12px;
    box-shadow: 0 6px 24px rgba(0,0,0,0.08);
  }}
  .transport {{ display: flex; align-items: center; gap: 12px; margin-bottom: 12px; padding: 0 2px; }}
  .play-btn {{
    width: 44px; height: 44px; border: 0; border-radius: 12px; background: transparent;
    color: var(--text); display: inline-flex; align-items: center; justify-content: center;
    cursor: pointer; padding: 0; flex-shrink: 0;
  }}
  .play-btn:disabled {{ opacity: 0.4; cursor: default; }}
  .play-btn svg {{ width: 34px; height: 34px; fill: currentColor; }}
  .time-wrap {{ display: flex; align-items: baseline; gap: 8px; font-variant-numeric: tabular-nums; }}
  .time-now {{ font-size: 34px; font-weight: 500; letter-spacing: -0.03em; line-height: 1; }}
  .time-total {{ font-size: 15px; color: var(--muted); }}
  .status-bar {{ font-size: 13px; color: #5b636e; margin: 0 2px 10px; min-height: 18px; }}
  .stems {{ position: relative; display: flex; flex-direction: column; gap: 10px; }}
  .stem {{
    background: var(--row); border-radius: 14px; padding: 10px;
    transition: opacity 0.15s ease;
  }}
  .stem-head {{ display: flex; align-items: center; justify-content: space-between; margin-bottom: 8px; }}
  .stem-title {{
    display: flex; align-items: center; gap: 8px; font-size: 18px; font-weight: 500;
    color: var(--text); transition: color 0.15s ease;
  }}
  .stem.muted .stem-title {{ color: var(--muted); }}
  .stem-title svg {{ width: 20px; height: 20px; fill: currentColor; flex-shrink: 0; }}
  .mute-btn {{
    width: 66px; height: 34px; border: 0; border-radius: 8px; background: var(--control);
    color: var(--text); display: inline-flex; align-items: center; justify-content: center; cursor: pointer;
  }}
  .stem.muted .mute-btn {{ background: var(--dark-btn); color: #fff; }}
  .mute-btn svg {{ width: 18px; height: 18px; fill: currentColor; }}
  .stem-body {{ display: grid; grid-template-columns: 44px 1fr 66px; gap: 8px; align-items: stretch; height: 124px; }}
  .pan-box {{
    position: relative; background: var(--control); border-radius: 8px; overflow: hidden;
    touch-action: none; cursor: ns-resize;
  }}
  .pan-label {{
    position: absolute; left: 0; right: 0; text-align: center; font-size: 11px;
    color: #5b636e; pointer-events: none; z-index: 2;
  }}
  .pan-label.top {{ top: 5px; }}
  .pan-label.bottom {{ bottom: 5px; }}
  .pan-thumb {{
    position: absolute; left: 0; right: 0; height: 22px; transform: translateY(-50%);
    background: var(--accent); color: #8c6e00; font-size: 12px; font-weight: 600;
    display: flex; align-items: center; justify-content: center; z-index: 1; pointer-events: none;
  }}
  .stem.muted .pan-thumb {{ background: #d2d6dc; color: #8c939e; }}
  .wave-box {{ position: relative; border-radius: 8px; overflow: hidden; touch-action: none; cursor: pointer; }}
  .wave-box canvas {{ width: 100%; height: 100%; display: block; }}
  .vol-box {{
    position: relative; background: var(--control); border-radius: 8px; overflow: hidden;
    touch-action: none; cursor: ns-resize;
  }}
  .vol-fill {{
    position: absolute; left: 0; right: 0; bottom: 0; background: var(--accent);
    pointer-events: none;
  }}
  .stem.muted .vol-fill {{ background: #d2d6dc; }}
  .vol-val {{
    position: absolute; left: 0; right: 0; bottom: 6px; text-align: center;
    font-size: 20px; font-weight: 500; font-variant-numeric: tabular-nums;
    color: var(--accent-dark); pointer-events: none;
  }}
  .stem.muted .vol-val {{ color: #9ea5af; }}
  .loader {{
    min-height: 360px; display: flex; flex-direction: column; align-items: center;
    justify-content: center; gap: 18px; text-align: center; padding: 24px;
  }}
  .loader[hidden], #playerContent[hidden], .spinner[hidden] {{ display: none; }}
  .spinner {{
    width: 56px; height: 56px; border-radius: 50%;
    border: 4px solid transparent; border-top-color: #111; border-right-color: #111; border-bottom-color: #111;
    animation: spin 0.9s linear infinite;
  }}
  .loader-text {{ font-size: 16px; color: #5b636e; }}
  @keyframes spin {{ to {{ transform: rotate(360deg); }} }}
</style>
</head>
<body>
<div class="wrap">
  <div class="topbar">
    <div class="track-title" id="trackSub">{html.escape(subtitle)}</div>
  </div>

  <div class="panel">
    <div class="loader" id="loader">
      <div class="spinner" id="spinner"></div>
      <div class="loader-text" id="loaderText">Загрузка треков…</div>
    </div>
    <div id="playerContent" hidden>
      <div class="transport">
        <button class="play-btn" id="playBtn" type="button" disabled aria-label="Воспроизвести или пауза">
          <svg id="playIcon" viewBox="0 0 24 24"><path d="M7 5v14l11-7z"/></svg>
        </button>
        <div class="time-wrap">
          <span class="time-now" id="timeNow">00:00</span>
          <span class="time-total" id="timeTotal">/ 00:00</span>
        </div>
      </div>
      <div class="stems" id="stems"></div>
    </div>
  </div>
</div>

<script>
const CONFIG = {payload};
const tg = window.Telegram && window.Telegram.WebApp;
if (tg) {{
  tg.ready();
  tg.expand();
}}

const ICONS = {{
  vocal: '<svg viewBox="0 0 24 24"><path d="M12 14a3 3 0 0 0 3-3V6a3 3 0 0 0-6 0v5a3 3 0 0 0 3 3zm5-3a1 1 0 1 0-2 0 3 3 0 0 1-6 0 1 1 0 1 0-2 0 5 5 0 0 0 4 4.9V19H9a1 1 0 1 0 0 2h6a1 1 0 1 0 0-2h-2v-3.1A5 5 0 0 0 17 11z"/></svg>',
  backing: '<svg viewBox="0 0 24 24"><path d="M16 11c1.66 0 3-1.34 3-3S17.66 5 16 5s-3 1.34-3 3 1.34 3 3 3zm-8 0c1.66 0 3-1.34 3-3S9.66 5 8 5 5 6.34 5 8s1.34 3 3 3zm0 2c-2.33 0-7 1.17-7 3.5V19h14v-2.5C15 14.17 10.33 13 8 13zm8 0c-.29 0-.62.02-.97.05 1.16.84 1.97 1.97 1.97 3.45V19h6v-2.5c0-2.33-4.67-3.5-7-3.5z"/></svg>',
  inst: '<svg viewBox="0 0 24 24"><path d="M12 3v10.55A4 4 0 1 0 14 17V7h4V3h-6z"/></svg>',
  drums: '<svg viewBox="0 0 24 24"><path d="M12 5C6.5 5 2 6.8 2 9v6c0 2.2 4.5 4 10 4s10-1.8 10-4V9c0-2.2-4.5-4-10-4zm0 2c4.4 0 8 1.1 8 2s-3.6 2-8 2-8-1.1-8-2 3.6-2 8-2z"/></svg>',
  bass: '<svg viewBox="0 0 24 24"><path d="M12 3v10.55A4 4 0 1 0 14 17V7h4V3h-6z"/></svg>',
  guitar: '<svg viewBox="0 0 24 24"><path d="M19.5 3.5l1 1-4.8 4.8a4.5 4.5 0 0 1-1.2 5.2l-1.2 1.2a5 5 0 1 1-7.1-7.1l1.2-1.2a4.5 4.5 0 0 1 5.2-1.2L17.4 1.4l2.1 2.1z"/></svg>',
  piano: '<svg viewBox="0 0 24 24"><path d="M19 3H5a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2V5a2 2 0 0 0-2-2zm-5 11.5h.25V19h-4.5v-4.5H10a1 1 0 0 0 1-1V5h2v8.5a1 1 0 0 0 1 1zM5 5h2v8.5a1 1 0 0 0 1 1h.25V19H5V5zm14 14h-3.25v-4.5H16a1 1 0 0 0 1-1V5h2v14z"/></svg>',
  other: '<svg viewBox="0 0 24 24"><path d="M12 2l2.4 7.2L22 12l-7.6 2.8L12 22l-2.4-7.2L2 12l7.6-2.8z"/></svg>',
}};
const MUTE_ICON = '<svg viewBox="0 0 24 24"><path d="M16.5 12A4.5 4.5 0 0 0 14 7.97v2.21l2.45 2.45c.03-.2.05-.41.05-.63zm2.5 0c0 .94-.2 1.82-.54 2.64l1.51 1.51A8.8 8.8 0 0 0 21 12c0-4.28-2.99-7.86-7-8.77v2.06c2.89.86 5 3.54 5 6.71zM4.27 3L3 4.27 7.73 9H3v6h4l5 5v-6.73l4.25 4.25c-.67.52-1.42.93-2.25 1.18v2.06a8.99 8.99 0 0 0 3.69-1.81L19.73 21 21 19.73l-9-9L4.27 3zM12 4L9.91 6.09 12 8.18V4z"/></svg>';
const PLAY_PATH = '<path d="M7 5v14l11-7z"/>';
const PAUSE_PATH = '<path d="M6 5h4v14H6zm8 0h4v14h-4z"/>';

const playBtn = document.getElementById("playBtn");
const playIcon = document.getElementById("playIcon");
const timeNowEl = document.getElementById("timeNow");
const timeTotalEl = document.getElementById("timeTotal");
const loaderEl = document.getElementById("loader");
const spinnerEl = document.getElementById("spinner");
const loaderText = document.getElementById("loaderText");
const playerContent = document.getElementById("playerContent");
const stemsEl = document.getElementById("stems");

const AudioCtx = window.AudioContext || window.webkitAudioContext;
let ctx = null;
let duration = 0;
let playing = false;
let offset = 0;
let startTime = 0;
let rafId = 0;

const tracks = CONFIG.stems.map((meta) => ({{
  ...meta,
  buffer: null,
  peaks: [],
  volume: 100,
  pan: 0,
  muted: false,
  source: null,
  gain: null,
  panner: null,
  el: null,
  canvas: null,
  volFill: null,
  volVal: null,
  panThumb: null,
}}));

function fmtTime(sec) {{
  const s = Math.max(0, Math.floor(sec || 0));
  return String(Math.floor(s / 60)).padStart(2, "0") + ":" + String(s % 60).padStart(2, "0");
}}

function currentPos() {{
  if (!playing || !ctx) return offset;
  return Math.min(duration, offset + (ctx.currentTime - startTime));
}}

function computePeaks(buffer, bars = 72) {{
  const ch = buffer.getChannelData(0);
  const step = Math.max(1, Math.floor(ch.length / bars));
  const peaks = [];
  let maxPeak = 0.001;
  for (let i = 0; i < bars; i++) {{
    let peak = 0;
    const start = i * step;
    const end = Math.min(ch.length, start + step);
    const stride = Math.max(1, Math.floor((end - start) / 120));
    for (let j = start; j < end; j += stride) {{
      const v = Math.abs(ch[j]);
      if (v > peak) peak = v;
    }}
    peaks.push(peak);
    if (peak > maxPeak) maxPeak = peak;
  }}
  return peaks.map((p) => Math.max(0.06, p / maxPeak));
}}

function applyTrackAudio(track) {{
  if (track.gain && ctx) {{
    track.gain.gain.setTargetAtTime(track.muted ? 0 : track.volume / 100, ctx.currentTime, 0.015);
  }}
  if (track.panner && ctx) {{
    track.panner.pan.setTargetAtTime(track.pan, ctx.currentTime, 0.015);
  }}
}}

function updateTrackUI(track) {{
  track.el.classList.toggle("muted", track.muted);
  track.volFill.style.height = track.volume + "%";
  track.volVal.textContent = String(track.volume);
  const panPct = ((track.pan + 1) / 2) * 76 + 12;
  track.panThumb.style.top = panPct + "%";
  const panNum = Math.round(track.pan * 100);
  track.panThumb.textContent = panNum === 0 ? "0" : (panNum < 0 ? "L" + Math.abs(panNum) : "R" + panNum);
}}

function drawWaveforms() {{
  const pos = currentPos();
  const ratio = duration > 0 ? pos / duration : 0;
  timeNowEl.textContent = fmtTime(pos);
  for (const track of tracks) {{
    const canvas = track.canvas;
    const rect = canvas.getBoundingClientRect();
    const dpr = window.devicePixelRatio || 1;
    const w = Math.max(1, Math.floor(rect.width * dpr));
    const h = Math.max(1, Math.floor(rect.height * dpr));
    if (canvas.width !== w || canvas.height !== h) {{
      canvas.width = w;
      canvas.height = h;
    }}
    const g = canvas.getContext("2d");
    g.clearRect(0, 0, w, h);
    const peaks = track.peaks;
    if (peaks.length) {{
      const barW = w / peaks.length;
      const playX = ratio * w;
      for (let i = 0; i < peaks.length; i++) {{
        const x = i * barW;
        const bh = Math.max(2 * dpr, peaks[i] * (h - 14 * dpr));
        const y = (h - bh) / 2;
        const played = x + barW * 0.5 <= playX;
        g.fillStyle = played ? (track.muted ? "#c2c7cf" : "#facc15") : "#cfd5dd";
        g.fillRect(x, y, Math.max(1, barW - dpr), bh);
      }}
      g.fillStyle = "#facc15";
      const px = Math.min(w - 2 * dpr, Math.max(0, playX - dpr));
      g.fillRect(px, 0, 2 * dpr, h);
    }}
  }}
}}

function stopSources() {{
  for (const track of tracks) {{
    if (track.source) {{
      try {{ track.source.stop(); }} catch (_) {{}}
      track.source.disconnect();
      track.source = null;
    }}
  }}
}}

function startPlayback(fromSec) {{
  if (!ctx) return;
  stopSources();
  offset = Math.max(0, Math.min(duration, fromSec));
  if (offset >= duration - 0.05) offset = 0;
  startTime = ctx.currentTime;
  for (const track of tracks) {{
    if (!track.buffer) continue;
    const src = ctx.createBufferSource();
    src.buffer = track.buffer;
    const gain = ctx.createGain();
    gain.gain.value = track.muted ? 0 : track.volume / 100;
    let panner = null;
    if (typeof ctx.createStereoPanner === "function") {{
      panner = ctx.createStereoPanner();
      panner.pan.value = track.pan;
      src.connect(panner);
      panner.connect(gain);
    }} else {{
      src.connect(gain);
    }}
    gain.connect(ctx.destination);
    src.start(startTime, offset);
    track.source = src;
    track.gain = gain;
    track.panner = panner;
  }}
  playing = true;
  playIcon.innerHTML = PAUSE_PATH;
  tick();
}}

function pausePlayback() {{
  if (!playing) return;
  offset = currentPos();
  stopSources();
  playing = false;
  playIcon.innerHTML = PLAY_PATH;
  cancelAnimationFrame(rafId);
  drawWaveforms();
}}

function seekTo(sec) {{
  const target = Math.max(0, Math.min(duration, sec));
  if (playing) {{
    startPlayback(target);
  }} else {{
    offset = target;
    drawWaveforms();
  }}
}}

function tick() {{
  if (!playing) return;
  const pos = currentPos();
  drawWaveforms();
  if (pos >= duration - 0.02) {{
    pausePlayback();
    offset = 0;
    drawWaveforms();
    return;
  }}
  rafId = requestAnimationFrame(tick);
}}

function bindVerticalDrag(el, onRatio) {{
  let active = false;
  const handle = (e) => {{
    const rect = el.getBoundingClientRect();
    const y = Math.max(0, Math.min(rect.height, e.clientY - rect.top));
    onRatio(y / rect.height);
  }};
  el.addEventListener("pointerdown", (e) => {{
    active = true;
    el.setPointerCapture(e.pointerId);
    handle(e);
  }});
  el.addEventListener("pointermove", (e) => {{
    if (active) handle(e);
  }});
  el.addEventListener("pointerup", () => {{ active = false; }});
  el.addEventListener("pointercancel", () => {{ active = false; }});
}}

for (const track of tracks) {{
  const row = document.createElement("div");
  row.className = "stem";
  row.innerHTML = `
    <div class="stem-head">
      <div class="stem-title">${{ICONS[track.icon] || ICONS.inst}}<span>${{track.label}}</span></div>
      <button class="mute-btn" type="button" aria-label="Отключить дорожку">${{MUTE_ICON}}</button>
    </div>
    <div class="stem-body">
      <div class="pan-box">
        <div class="pan-label top">L</div>
        <div class="pan-thumb">0</div>
        <div class="pan-label bottom">R</div>
      </div>
      <div class="wave-box"><canvas></canvas></div>
      <div class="vol-box">
        <div class="vol-fill"></div>
        <div class="vol-val">100</div>
      </div>
    </div>`;
  stemsEl.appendChild(row);
  track.el = row;
  track.canvas = row.querySelector("canvas");
  track.volFill = row.querySelector(".vol-fill");
  track.volVal = row.querySelector(".vol-val");
  track.panThumb = row.querySelector(".pan-thumb");

  row.querySelector(".mute-btn").addEventListener("click", () => {{
    track.muted = !track.muted;
    updateTrackUI(track);
    applyTrackAudio(track);
    drawWaveforms();
  }});

  const volBox = row.querySelector(".vol-box");
  bindVerticalDrag(volBox, (r) => {{
    track.volume = Math.round((1 - r) * 100);
    if (track.volume > 0 && track.muted) track.muted = false;
    updateTrackUI(track);
    applyTrackAudio(track);
    drawWaveforms();
  }});

  const panBox = row.querySelector(".pan-box");
  bindVerticalDrag(panBox, (r) => {{
    const raw = (r - 0.5) * 2;
    track.pan = Math.abs(raw) < 0.08 ? 0 : Math.max(-1, Math.min(1, raw));
    updateTrackUI(track);
    applyTrackAudio(track);
  }});
  panBox.addEventListener("dblclick", () => {{
    track.pan = 0;
    updateTrackUI(track);
    applyTrackAudio(track);
  }});

  const waveBox = row.querySelector(".wave-box");
  let scrubbing = false;
  const scrub = (e) => {{
    if (!duration) return;
    const rect = waveBox.getBoundingClientRect();
    const x = Math.max(0, Math.min(rect.width, e.clientX - rect.left));
    seekTo((x / rect.width) * duration);
  }};
  waveBox.addEventListener("pointerdown", (e) => {{
    scrubbing = true;
    waveBox.setPointerCapture(e.pointerId);
    scrub(e);
  }});
  waveBox.addEventListener("pointermove", (e) => {{ if (scrubbing) scrub(e); }});
  waveBox.addEventListener("pointerup", () => {{ scrubbing = false; }});
  waveBox.addEventListener("pointercancel", () => {{ scrubbing = false; }});

  updateTrackUI(track);
}}

playBtn.addEventListener("click", async () => {{
  if (!ctx || !duration) return;
  if (ctx.state === "suspended") await ctx.resume();
  if (playing) pausePlayback();
  else startPlayback(offset);
}});

window.addEventListener("resize", drawWaveforms);

async function init() {{
  try {{
    ctx = new AudioCtx();
    let loaded = 0;
    await Promise.all(tracks.map(async (track) => {{
      const res = await fetch(track.url, {{ cache: "no-store" }});
      if (!res.ok) throw new Error("HTTP " + res.status);
      const arr = await res.arrayBuffer();
      track.buffer = await ctx.decodeAudioData(arr);
      track.peaks = computePeaks(track.buffer);
      duration = Math.max(duration, track.buffer.duration);
      loaded += 1;
      loaderText.textContent = `Загрузка треков… (${{loaded}} / ${{tracks.length}})`;
    }}));
    timeTotalEl.textContent = "/ " + fmtTime(duration);
    loaderEl.hidden = true;
    playerContent.hidden = false;
    playBtn.disabled = false;
    requestAnimationFrame(drawWaveforms);
  }} catch (err) {{
    spinnerEl.hidden = true;
    loaderText.textContent = "Не удалось загрузить треки. Возможно, срок хранения истёк.";
  }}
}}
init();
</script>
</body>
</html>
"""


def register_stem_routes(app: web.Application, data_dir: Path | None) -> None:
    if data_dir is None:
        return

    async def player_page(request: web.Request) -> web.Response:
        key = request.match_info["key"]
        group = request.match_info["group"]
        resolved = resolve_stem_group(data_dir, key, group)
        if not resolved:
            raise web.HTTPNotFound()
        card, _, stems = resolved
        return web.Response(
            text=render_stem_player_html(card, stems),
            content_type="text/html",
            charset="utf-8",
            headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
        )

    async def stem_audio(request: web.Request) -> web.StreamResponse:
        key = request.match_info["key"]
        group = request.match_info["group"]
        stem = request.match_info["stem"]
        resolved = resolve_stem_group(data_dir, key, group)
        if not resolved:
            raise web.HTTPNotFound()
        _, stem_dir, stems = resolved
        if stem not in {item["id"] for item in stems}:
            raise web.HTTPNotFound()
        path = stem_dir / f"{stem}.mp3"
        if not path.is_file():
            raise web.HTTPNotFound()
        size = path.stat().st_size
        headers = {
            "Content-Length": str(size),
            "Content-Type": "audio/mpeg",
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        }
        response = web.StreamResponse(status=200, headers=headers)
        await response.prepare(request)
        try:
            with path.open("rb") as handle:
                remaining = size
                while remaining:
                    chunk = await asyncio.to_thread(handle.read, min(256 * 1024, remaining))
                    if not chunk:
                        break
                    await asyncio.wait_for(response.write(chunk), timeout=30)
                    remaining -= len(chunk)
        except (ConnectionResetError, asyncio.CancelledError, asyncio.TimeoutError):
            pass
        finally:
            try:
                await response.write_eof()
            except ConnectionResetError:
                pass
        return response

    app.router.add_route("GET", "/stems/{key}/{group}", player_page)
    app.router.add_route("GET", "/stems/{key}/{group}/{stem}.mp3", stem_audio)
