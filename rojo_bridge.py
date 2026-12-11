"""B.A.D. Studio bridge.

One async worker renders at a time so an 8GB GPU is never asked to run two
ComfyUI jobs together. When Ollama is up, the storyboard is expanded through
/api/generate; if it is disabled or unreachable the raw prompt is used.
ComfyUI receives an API workflow on POST /prompt and the bridge polls
GET /history/{prompt_id} until the still is ready. The iPad HUD can also
enhance copy, pick an Ollama model, choose a format preset, browse outputs,
cancel a queued job, and ask ComfyUI to free VRAM.

Environment:
  BAD_BIND_HOST       default 127.0.0.1 (the launcher sets the Tailscale IPv4)
  BAD_PORT            default 8787
  BAD_OUTPUT_DIR      default C:\\Users\\ikste\\ComfyUI\\output on Windows,
                      otherwise ./bad_output
  BAD_HUD_TOKEN       when set, /api and /outputs require X-BAD-Token or Bearer
  OLLAMA_URL          default http://127.0.0.1:11434
  OLLAMA_MODEL        default llama3.2; "disabled"/"off" skips expansion
  OLLAMA_ENABLED      set to 0/off/disabled to skip expansion
  COMFYUI_URL         default http://127.0.0.1:8188
  COMFY_CHECKPOINT    default v1-5-pruned-emaonly.safetensors
  COMFY_WIDTH/HEIGHT  default 768x432, capped at 1280, snapped to multiples of 8
  COMFY_STEPS         default 20, capped at 40
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import random
import re
import secrets
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from typing import Any, Literal

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from PIL import Image
from pydantic import BaseModel, Field

logger = logging.getLogger("bad.studio")

SAFE_OUTPUT_NAME = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}\.(?:png|jpe?g|webp|gif|mp4|webm)$",
    re.IGNORECASE,
)
MEDIA_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
}
_OFF_VALUES = {"0", "false", "no", "off", "disabled", "none"}
_WINDOWS_OUTPUT = Path(r"C:\Users\ikste\ComfyUI\output")
_MODEL_NAME = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
PRESETS: dict[str, dict[str, Any]] = {
    "widescreen": {"label": "Widescreen Ad", "width": 1280, "height": 720},
    "square": {"label": "Square Social", "width": 1024, "height": 1024},
    "vertical": {"label": "Vertical Reel", "width": 768, "height": 1280},
    "logo": {"label": "Logo Concept", "width": 1024, "height": 1024},
}
ENHANCE_MODES = ("image_prompt", "ad_hook", "tagline", "script_beats")
ASSETS_DIR = Path(__file__).resolve().parent / "assets"
WEB_MANIFEST = {
    "name": "B.A.D. Studio HUD",
    "short_name": "B.A.D. HUD",
    "start_url": "/",
    "display": "standalone",
    "background_color": "#070B14",
    "theme_color": "#070B14",
    "icons": [
        {
            "src": "/apple-touch-icon.png",
            "sizes": "180x180",
            "type": "image/png",
            "purpose": "any",
        },
        {
            "src": "/assets/bad-studio-emblem.png",
            "sizes": "1024x1024",
            "type": "image/png",
            "purpose": "any",
        },
    ],
}

HUD_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#070B14">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="B.A.D. HUD">
<link rel="apple-touch-icon" sizes="180x180" href="/apple-touch-icon.png">
<link rel="icon" type="image/png" href="/assets/bad-studio-emblem.png">
<link rel="manifest" href="/manifest.json">
<title>B.A.D. Studio HUD</title>
<style>
  :root {
    --bg: #070B14;
    --panel: #0F172A;
    --cyan: #38BDF8;
    --crimson: #EF4444;
    --ink: #F8FAFC;
  }
  * { box-sizing: border-box; }
  html, body { margin: 0; padding: 0; background: var(--bg); color: var(--ink); }
  body {
    min-height: 100vh;
    min-height: 100dvh;
    font-family: "Segoe UI", "Helvetica Neue", Arial, sans-serif;
    background-image:
      linear-gradient(rgba(56, 189, 248, 0.06) 1px, transparent 1px),
      linear-gradient(90deg, rgba(56, 189, 248, 0.06) 1px, transparent 1px);
    background-size: 28px 28px;
    display: flex;
    flex-direction: column;
  }
  button, input, select, textarea { font: inherit; color: var(--ink); touch-action: manipulation; }
  .top {
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 16px;
    padding: 18px 18px 14px;
    border-bottom: 2px solid #38BDF8;
    background: #070B14;
  }
  .brand { display: flex; align-items: center; gap: 14px; min-width: 0; }
  .emblem {
    width: 72px;
    height: 72px;
    object-fit: contain;
    flex: 0 0 auto;
    background: #070B14;
    border: 1px solid #38BDF8;
  }
  .kicker {
    color: #EF4444;
    letter-spacing: 0.22em;
    font-size: 12px;
    font-weight: 800;
  }
  h1 {
    margin: 4px 0 0;
    color: #38BDF8;
    font-size: 30px;
    letter-spacing: 0.16em;
    font-weight: 800;
  }
  .sub { margin: 6px 0 0; color: #38BDF8; font-size: 13px; letter-spacing: 0.08em; }
  .vitals { display: flex; flex-wrap: wrap; gap: 8px; justify-content: flex-end; }
  .toolbar { display: flex; flex-direction: column; align-items: flex-end; gap: 8px; max-width: 460px; }
  a.install {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    min-height: 44px;
    padding: 8px 14px;
    background: #0F172A;
    color: #38BDF8;
    border: 1px solid #38BDF8;
    text-decoration: none;
    font-size: 13px;
    font-weight: 800;
    letter-spacing: 0.1em;
  }
  .install-hint {
    margin: 0;
    color: #38BDF8;
    font-size: 13px;
    font-weight: 500;
    letter-spacing: 0;
    line-height: 1.35;
    text-align: right;
  }
  .badge {
    display: inline-flex;
    align-items: center;
    min-height: 40px;
    padding: 8px 12px;
    border: 1px solid #38BDF8;
    color: #38BDF8;
    background: #070B14;
    letter-spacing: 0.08em;
    font-size: 12px;
    font-weight: 800;
  }
  .badge.is-down { border-color: #EF4444; color: #EF4444; }
  .badge.is-off { border-style: dashed; }
  .stage {
    flex: 1;
    display: grid;
    grid-template-columns: minmax(0, 1.15fr) minmax(320px, 0.85fr);
    gap: 16px;
    padding: 16px;
    min-height: 0;
  }
  .panel {
    background: #0F172A;
    border: 1px solid #38BDF8;
    padding: 16px;
    display: flex;
    flex-direction: column;
    gap: 12px;
    min-width: 0;
    min-height: 0;
  }
  h2 {
    margin: 0;
    color: #EF4444;
    font-size: 13px;
    letter-spacing: 0.18em;
    font-weight: 800;
  }
  label {
    display: flex;
    flex-direction: column;
    gap: 6px;
    color: #38BDF8;
    font-size: 12px;
    letter-spacing: 0.14em;
    font-weight: 800;
  }
  input, select, textarea {
    width: 100%;
    background: #070B14;
    border: 1px solid #38BDF8;
    border-radius: 0;
    padding: 14px;
    font-size: 16px;
    letter-spacing: 0;
    font-weight: 500;
  }
  textarea { min-height: 200px; resize: vertical; line-height: 1.45; flex: 1; }
  button {
    background: #EF4444;
    color: #F8FAFC;
    border: 0;
    border-radius: 0;
    min-height: 56px;
    font-size: 18px;
    font-weight: 800;
    letter-spacing: 0.14em;
    cursor: pointer;
  }
  button:disabled { opacity: 0.55; cursor: progress; }
  button:focus-visible, input:focus-visible, select:focus-visible, textarea:focus-visible {
    outline: 2px solid #38BDF8;
    outline-offset: 2px;
  }
  .status {
    margin: 0;
    color: #38BDF8;
    font-size: 34px;
    line-height: 1;
    letter-spacing: 0.14em;
    font-weight: 800;
  }
  .status.is-fail { color: #EF4444; }
  .meta, .note, .error { margin: 0; }
  .meta, .note { color: #38BDF8; font-size: 14px; }
  .error { color: #EF4444; min-height: 1.2em; font-size: 15px; }
  pre {
    margin: 0;
    white-space: pre-wrap;
    word-break: break-word;
    font-family: Consolas, "Cascadia Mono", "SFMono-Regular", ui-monospace, monospace;
    font-size: 14px;
    line-height: 1.45;
    max-height: 160px;
    overflow: auto;
    background: #070B14;
    border: 1px solid #38BDF8;
    padding: 12px;
  }
  .frame {
    background: #070B14;
    border: 1px solid #38BDF8;
    min-height: 220px;
    display: flex;
    align-items: center;
    justify-content: center;
    overflow: hidden;
  }
  .frame img { width: 100%; height: auto; max-height: 420px; object-fit: contain; display: block; }
  .log {
    font-family: Consolas, "Cascadia Mono", ui-monospace, monospace;
    font-size: 13px;
    color: #38BDF8;
    max-height: 120px;
    overflow: auto;
    border-top: 1px solid #38BDF8;
    padding-top: 8px;
  }
  .log div { padding: 2px 0; }
  .span-2 { grid-column: 1 / -1; }
  .presets, .controls { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
  .preset, .ghost {
    background: #070B14;
    color: #38BDF8;
    border: 1px solid #38BDF8;
    min-height: 52px;
    font-size: 13px;
    letter-spacing: 0.08em;
    font-weight: 800;
  }
  .preset.is-on { background: #EF4444; color: #F8FAFC; border-color: #EF4444; }
  .check { flex-direction: row; align-items: center; gap: 10px; min-height: 44px; }
  .check input { width: 22px; height: 22px; }
  .row { display: flex; gap: 8px; }
  .row button { flex: 1; }
  .gallery {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(148px, 1fr));
    gap: 10px;
  }
  .shot {
    background: #070B14;
    border: 1px solid #38BDF8;
    display: flex;
    flex-direction: column;
    min-height: 168px;
  }
  .shot img { width: 100%; height: 120px; object-fit: cover; background: #070B14; }
  .shot .shot-name { color: #38BDF8; font-size: 12px; padding: 6px 8px 0; }
  .shot .row { padding: 8px; }
  .shot .ghost, .shot .mini {
    min-height: 40px;
    font-size: 12px;
    letter-spacing: 0.06em;
  }
  .mini { background: #EF4444; color: #F8FAFC; border: 0; min-height: 40px; }
  .lightbox[hidden] { display: none; }
  .lightbox {
    position: fixed;
    inset: 0;
    z-index: 8;
    background: #070B14;
    display: flex;
    flex-direction: column;
    gap: 12px;
    padding: 16px;
  }
  .lightbox img { flex: 1; width: 100%; object-fit: contain; background: #0F172A; border: 1px solid #38BDF8; }
  @media (max-width: 860px) {
    .stage { grid-template-columns: 1fr; }
    .top { flex-direction: column; align-items: stretch; }
    .emblem { width: 56px; height: 56px; }
    .vitals { justify-content: flex-start; }
    .toolbar { align-items: stretch; max-width: none; }
    .install-hint { text-align: left; }
    .span-2 { grid-column: auto; }
    h1 { font-size: 24px; }
  }
</style>
</head>
<body>
<header class="top">
  <div class="brand">
    <img class="emblem" src="/assets/bad-studio-emblem.png" width="72" height="72" alt="B.A.D. Studio emblem">
    <div>
      <div class="kicker">BUILD A DREAM</div>
      <h1>B.A.D. STUDIO</h1>
      <p class="sub">CAPTAIN ROJO | Q-BRANCH RENDER LINK | RTX 5060 8GB</p>
    </div>
  </div>
  <div class="toolbar">
    <div class="vitals" aria-label="Service health">
      <span id="comfy-badge" class="badge">COMFYUI CHECKING</span>
      <span id="ollama-badge" class="badge">OLLAMA CHECKING</span>
      <span id="vram" class="badge">VRAM --</span>
      <span id="queue" class="badge">QUEUE 0</span>
    </div>
    <a class="install" href="/install-ipad-profile">INSTALL ON IPAD</a>
    <p class="install-hint">Tap Allow, then open Settings &#8594; Profile Downloaded &#8594; Install &#8212; or use Safari Share &#8594; Add to Home Screen.</p>
  </div>
</header>
<main class="stage">
  <section class="panel" aria-label="Storyboard controls">
    <h2>STORYBOARD</h2>
    <label>HUD TOKEN
      <input id="token" type="password" autocomplete="off" autocapitalize="off" autocorrect="off" spellcheck="false" placeholder="Stored on this iPad only">
    </label>
    <p id="token-state" class="note">NO TOKEN</p>
    <label>BEATS
      <textarea id="storyboard" spellcheck="false">1. Hook (0-3s): Captain Rojo crimson visor ignition in a dark navy studio
2. Body (3-15s): Real streetwear models in the Build a Dream lineup
3. CTA (15-20s): Captain Rojo emblem lockup and voiceover</textarea>
    </label>
    <label>DURATION
      <select id="duration">
        <option>20s Master</option>
        <option>10s Reel</option>
      </select>
    </label>
    <h2>FORMAT</h2>
    <div id="presets" class="presets">
      <button type="button" class="preset is-on" data-preset="widescreen">WIDESCREEN AD 1280x720</button>
      <button type="button" class="preset" data-preset="square">SQUARE SOCIAL 1024x1024</button>
      <button type="button" class="preset" data-preset="vertical">VERTICAL REEL 768x1280</button>
      <button type="button" class="preset" data-preset="logo">LOGO CONCEPT 1024x1024</button>
    </div>
    <div class="controls">
      <label>LOCAL MODEL
        <select id="model"></select>
      </label>
      <label>STEPS
        <input id="steps" type="number" min="1" max="30" value="20">
      </label>
      <label>CFG
        <input id="cfg" type="number" min="1" max="10" step="0.5" value="7">
      </label>
      <label>SEED
        <input id="seed" type="number" min="0" max="2147483647" value="0">
      </label>
    </div>
    <label class="check"><input id="seed-lock" type="checkbox"> LOCK SEED</label>
    <label>NEGATIVE PROMPT
      <textarea id="negative" spellcheck="false" style="min-height:72px;flex:0">blurry, deformed, watermark, extra fingers, lowres</textarea>
    </label>
    <div class="row">
      <button id="render" type="button">STAGE &amp; RENDER</button>
      <button id="free-vram" class="ghost" type="button">FREE VRAM</button>
    </div>
  </section>
  <section class="panel" aria-live="polite" aria-label="Live job">
    <h2>LIVE JOB</h2>
    <p id="status" class="status">STANDBY</p>
    <p id="job-id" class="meta"></p>
    <p id="format-line" class="meta"></p>
    <p id="note" class="note"></p>
    <p id="error" class="error"></p>
    <button id="cancel" class="ghost" type="button" disabled>CANCEL QUEUED JOB</button>
    <h2>PROMPT</h2>
    <pre id="prompt"></pre>
    <div id="frame" class="frame"></div>
    <div id="log" class="log"></div>
  </section>
  <section class="panel span-2" aria-label="Prompt enhancer">
    <h2>PROMPT AND AD COPY</h2>
    <div class="controls">
      <label>MODE
        <select id="enhance-mode">
          <option value="image_prompt">IMAGE PROMPT</option>
          <option value="ad_hook">AD HOOK</option>
          <option value="tagline">TAGLINE</option>
          <option value="script_beats">SCRIPT BEATS</option>
        </select>
      </label>
      <label>IDEA
        <textarea id="enhance-text" spellcheck="false" style="min-height:88px;flex:0">Captain Rojo walks a night set in a crimson visor.</textarea>
      </label>
    </div>
    <div class="row">
      <button id="enhance" type="button">ENHANCE</button>
      <button id="send-render" class="ghost" type="button">SEND TO RENDER</button>
    </div>
    <p id="enhance-note" class="note"></p>
    <pre id="enhance-result"></pre>
  </section>
  <section class="panel span-2" aria-label="Output gallery">
    <h2>OUTPUT GALLERY</h2>
    <div id="gallery" class="gallery"></div>
  </section>
</main>
<div id="lightbox" class="lightbox" hidden>
  <p id="lightbox-name" class="meta"></p>
  <img id="lightbox-img" alt="Selected still">
  <div class="row">
    <button id="lightbox-download" type="button">DOWNLOAD</button>
    <button id="lightbox-close" class="ghost" type="button">CLOSE</button>
  </div>
</div>
<script>
(function () {
  var stillUrl = "";
  var pollGeneration = 0;
  var tokenInput = document.getElementById("token");
  var renderButton = document.getElementById("render");

  function setText(id, value) {
    var node = document.getElementById(id);
    if (node) {
      node.textContent = value == null ? "" : String(value);
    }
  }

  function pushLog(line) {
    var row = document.createElement("div");
    row.textContent = line;
    var log = document.getElementById("log");
    log.insertBefore(row, log.firstChild);
    while (log.childNodes.length > 8) {
      log.removeChild(log.lastChild);
    }
  }

  function readToken() {
    try {
      return (localStorage.getItem("bad.hud.token") || "").trim();
    } catch (err) {
      return "";
    }
  }

  function saveToken() {
    var value = tokenInput.value.trim();
    try {
      localStorage.setItem("bad.hud.token", value);
    } catch (err) {
      setText("token-state", "TOKEN COULD NOT BE STORED");
      return;
    }
    setText("token-state", value ? "TOKEN STORED ON THIS IPAD" : "NO TOKEN");
  }

  function authHeaders(extra) {
    var headers = {};
    var source = extra || {};
    Object.keys(source).forEach(function (key) {
      headers[key] = source[key];
    });
    var token = readToken();
    if (token) {
      headers["X-BAD-Token"] = token;
    }
    return headers;
  }

  function detailText(data, fallback) {
    if (!data) return fallback;
    if (typeof data.detail === "string" && data.detail) return data.detail;
    if (typeof data.error === "string" && data.error) return data.error;
    return fallback;
  }

  function api(path, options) {
    var opts = options || {};
    return fetch(path, {
      method: opts.method || "GET",
      headers: authHeaders(opts.headers || {}),
      body: opts.body || null
    }).then(function (res) {
      return res.json().catch(function () { return null; }).then(function (data) {
        if (res.status === 401) {
          var denied = new Error(detailText(data, "HUD token rejected"));
          denied.status = 401;
          throw denied;
        }
        if (!res.ok) {
          var failed = new Error(detailText(data, "Request failed (" + res.status + ")"));
          failed.status = res.status;
          throw failed;
        }
        return data;
      });
    });
  }

  function delay(ms) {
    return new Promise(function (resolve) { setTimeout(resolve, ms); });
  }

  function setBadge(id, label, probe) {
    var node = document.getElementById(id);
    if (!node) return;
    node.classList.remove("is-down", "is-off");
    if (probe && probe.enabled === false) {
      node.classList.add("is-off");
      node.textContent = label + " STANDBY";
      return;
    }
    if (probe && probe.ok) {
      node.textContent = label + " ONLINE";
      return;
    }
    node.classList.add("is-down");
    node.textContent = label + " OFFLINE";
  }

  function paintHealth(health) {
    setBadge("comfy-badge", "COMFYUI", health.comfyui || {});
    setBadge("ollama-badge", "OLLAMA", health.ollama || {});
    var depth = typeof health.queue_depth === "number" ? health.queue_depth : 0;
    var active = health.active_job ? (" | " + health.active_job) : "";
    setText("queue", "QUEUE " + depth + active);
    var gpu = health.comfyui && health.comfyui.gpu;
    if (gpu && gpu.vram_total_mb) {
      setText("vram", "VRAM " + gpu.vram_used_mb + "/" + gpu.vram_total_mb + " MB");
    } else {
      setText("vram", "VRAM --");
    }
  }

  function paintJob(job) {
    var status = (job.status || "unknown").toUpperCase();
    setText("status", status);
    setText("job-id", job.job_id || "");
    setText("prompt", job.prompt || "");
    setText("note", job.expansion_note || "");
    setText("error", job.error || "");
    var formatLine = "";
    if (job.width && job.height) {
      formatLine = (job.preset || "custom").toUpperCase() + " " + job.width + "x" + job.height;
      if (job.seed != null) formatLine += " | SEED " + job.seed;
      if (job.steps) formatLine += " | " + job.steps + " STEPS";
    }
    setText("format-line", formatLine);
    var statusNode = document.getElementById("status");
    if (statusNode) {
      var stopped = job.status === "failed" || job.status === "cancelled";
      statusNode.classList.toggle("is-fail", stopped);
      statusNode.classList.toggle("is-ok", job.status === "complete");
    }
    var cancelButton = document.getElementById("cancel");
    if (cancelButton) cancelButton.disabled = job.status !== "queued";
  }

  function showStill(filename) {
    return fetch("/outputs/" + encodeURIComponent(filename), {
      headers: authHeaders()
    }).then(function (res) {
      if (!res.ok) {
        setText("error", "Rendered still could not be loaded (" + res.status + ")");
        return null;
      }
      return res.blob();
    }).then(function (blob) {
      if (!blob) return;
      if (stillUrl) URL.revokeObjectURL(stillUrl);
      stillUrl = URL.createObjectURL(blob);
      var img = document.createElement("img");
      img.alt = "Latest B.A.D. Studio still";
      img.src = stillUrl;
      document.getElementById("frame").replaceChildren(img);
    });
  }

  function watchJob(jobId) {
    var generation = ++pollGeneration;
    var seen = "";
    function tick() {
      if (generation !== pollGeneration) return Promise.resolve();
      return api("/api/jobs/" + encodeURIComponent(jobId)).then(function (job) {
        paintJob(job);
        if (job.status && job.status !== seen) {
          seen = job.status;
          pushLog((job.job_id || jobId) + " " + job.status);
        }
        if (job.status === "complete" && job.filename) {
          return showStill(job.filename).then(refreshGallery);
        }
        if (job.status === "failed" || job.status === "complete" || job.status === "cancelled") {
          return null;
        }
        return delay(1000).then(tick);
      }).catch(function (err) {
        setText("status", "FAILED");
        document.getElementById("status").classList.add("is-fail");
        setText("error", err.message || "Job poll failed");
      });
    }
    return tick();
  }

  function watchHealth() {
    function tick() {
      return api("/api/health").then(function (health) {
        paintHealth(health);
        return refreshGallery();
      }).catch(function (err) {
        setBadge("comfy-badge", "COMFYUI", { ok: false });
        setBadge("ollama-badge", "OLLAMA", { ok: false });
        if (err.status === 401) setText("queue", "TOKEN REQUIRED");
      }).then(function () {
        return delay(2500).then(tick);
      });
    }
    return tick();
  }

  function selectedPreset() {
    var current = document.querySelector(".preset.is-on");
    return current ? current.getAttribute("data-preset") : "widescreen";
  }

  function selectedModel() {
    var node = document.getElementById("model");
    return node && node.value ? node.value : "";
  }

  function renderPayload() {
    var seedLock = document.getElementById("seed-lock").checked;
    return {
      storyboard: document.getElementById("storyboard").value,
      duration: document.getElementById("duration").value,
      preset: selectedPreset(),
      negative: document.getElementById("negative").value,
      steps: Number(document.getElementById("steps").value),
      cfg: Number(document.getElementById("cfg").value),
      seed: seedLock ? Number(document.getElementById("seed").value) : null,
      model: selectedModel()
    };
  }

  function stageRender() {
    setText("error", "");
    setText("status", "QUEUED");
    document.getElementById("status").classList.remove("is-fail");
    renderButton.disabled = true;
    return api("/api/render-ad", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(renderPayload())
    }).then(function (created) {
      renderButton.disabled = false;
      setText("job-id", created.job_id || "");
      setText("status", (created.status || "queued").toUpperCase());
      pushLog("Queued " + (created.job_id || "job"));
      if (created.job_id) watchJob(created.job_id);
    }).catch(function (err) {
      renderButton.disabled = false;
      setText("status", "FAILED");
      document.getElementById("status").classList.add("is-fail");
      setText("error", err.message || "Could not queue the render");
    });
  }

  function loadModels() {
    return api("/api/models").then(function (data) {
      var select = document.getElementById("model");
      var previous = select.value;
      select.replaceChildren();
      var models = data.models || [];
      if (!models.length) {
        var empty = document.createElement("option");
        empty.value = data.default || "";
        empty.textContent = data.ok ? (data.default || "DEFAULT") : "OLLAMA OFFLINE";
        select.appendChild(empty);
        return;
      }
      models.forEach(function (name) {
        var option = document.createElement("option");
        option.value = name;
        option.textContent = name;
        select.appendChild(option);
      });
      if (previous) select.value = previous;
      else if (data.default) select.value = data.default;
    }).catch(function () {
      var select = document.getElementById("model");
      select.replaceChildren();
      var empty = document.createElement("option");
      empty.value = "";
      empty.textContent = "MODELS UNAVAILABLE";
      select.appendChild(empty);
    });
  }

  function enhanceCopy() {
    var button = document.getElementById("enhance");
    button.disabled = true;
    return api("/api/enhance-prompt", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        text: document.getElementById("enhance-text").value,
        mode: document.getElementById("enhance-mode").value,
        model: selectedModel()
      })
    }).then(function (data) {
      setText("enhance-result", data.text || "");
      setText("enhance-note", data.note || "");
    }).catch(function (err) {
      setText("enhance-note", err.message || "Enhancer failed");
    }).then(function () {
      button.disabled = false;
    });
  }

  function sendToRender() {
    var text = document.getElementById("enhance-result").textContent || "";
    if (!text.trim()) {
      setText("enhance-note", "Enhance a line first.");
      return;
    }
    document.getElementById("storyboard").value = text;
    setText("enhance-note", "Copied into the storyboard.");
    document.getElementById("storyboard").focus();
  }

  function cancelJob() {
    var jobId = (document.getElementById("job-id").textContent || "").trim();
    if (!jobId) return Promise.resolve();
    return api("/api/jobs/" + encodeURIComponent(jobId) + "/cancel", { method: "POST" }).then(function (job) {
      paintJob(job);
      pushLog(jobId + " cancelled");
    }).catch(function (err) {
      setText("error", err.message || "Could not cancel");
    });
  }

  function freeVram() {
    var button = document.getElementById("free-vram");
    button.disabled = true;
    return api("/api/comfy/free-vram", { method: "POST" }).then(function () {
      pushLog("VRAM released");
      setText("note", "ComfyUI released VRAM.");
    }).catch(function (err) {
      setText("error", err.message || "VRAM flush failed");
    }).then(function () {
      button.disabled = false;
    });
  }

  function fetchStill(filename) {
    return fetch("/outputs/" + encodeURIComponent(filename), { headers: authHeaders() }).then(function (res) {
      if (!res.ok) throw new Error("Still unavailable (" + res.status + ")");
      return res.blob();
    });
  }

  var galleryKey = "";
  var galleryUrls = [];

  function refreshGallery() {
    return api("/api/outputs").then(function (data) {
      var outputs = data.outputs || [];
      var key = outputs.map(function (item) { return item.filename; }).join("|");
      if (key === galleryKey) return null;
      galleryKey = key;
      galleryUrls.forEach(function (url) { URL.revokeObjectURL(url); });
      galleryUrls = [];
      var gallery = document.getElementById("gallery");
      gallery.replaceChildren();
      if (!outputs.length) {
        var empty = document.createElement("p");
        empty.className = "note";
        empty.textContent = "No stills in the output folder yet.";
        gallery.appendChild(empty);
        return null;
      }
      return Promise.all(outputs.map(function (item) {
        return fetchStill(item.filename).then(function (blob) {
          return { item: item, blob: blob };
        }).catch(function () {
          return { item: item, blob: null };
        });
      })).then(function (rows) {
        rows.forEach(function (row) {
          gallery.appendChild(renderShot(row.item, row.blob));
        });
      });
    }).catch(function () {
      return null;
    });
  }

  function renderShot(item, blob) {
    var shot = document.createElement("div");
    shot.className = "shot";
    var name = document.createElement("div");
    name.className = "shot-name";
    name.textContent = item.filename;
    shot.appendChild(name);
    if (blob) {
      var url = URL.createObjectURL(blob);
      galleryUrls.push(url);
      var img = document.createElement("img");
      img.alt = item.filename;
      img.src = url;
      shot.appendChild(img);
    }
    var actions = document.createElement("div");
    actions.className = "row";
    var open = document.createElement("button");
    open.type = "button";
    open.className = "ghost";
    open.textContent = "VIEW";
    open.addEventListener("click", function () { openLightbox(item.filename); });
    var remove = document.createElement("button");
    remove.type = "button";
    remove.className = "mini";
    remove.textContent = "DELETE";
    remove.addEventListener("click", function () { deleteOutput(item.filename); });
    actions.appendChild(open);
    actions.appendChild(remove);
    shot.appendChild(actions);
    return shot;
  }

  var lightboxUrl = "";

  function openLightbox(filename) {
    var box = document.getElementById("lightbox");
    setText("lightbox-name", filename);
    box.hidden = false;
    return fetchStill(filename).then(function (blob) {
      if (lightboxUrl) URL.revokeObjectURL(lightboxUrl);
      lightboxUrl = URL.createObjectURL(blob);
      document.getElementById("lightbox-img").src = lightboxUrl;
      box.setAttribute("data-filename", filename);
    }).catch(function (err) {
      setText("lightbox-name", err.message || "Preview failed");
    });
  }

  function closeLightbox() {
    document.getElementById("lightbox").hidden = true;
  }

  function downloadLightbox() {
    var filename = document.getElementById("lightbox").getAttribute("data-filename") || "still.png";
    if (!lightboxUrl) return;
    var link = document.createElement("a");
    link.href = lightboxUrl;
    link.download = filename;
    link.click();
  }

  function deleteOutput(filename) {
    if (!window.confirm("Delete " + filename + "?")) return Promise.resolve();
    return api("/api/outputs/" + encodeURIComponent(filename), { method: "DELETE" }).then(function () {
      galleryKey = "";
      if (document.getElementById("lightbox").getAttribute("data-filename") === filename) closeLightbox();
      return refreshGallery();
    }).catch(function (err) {
      setText("error", err.message || "Delete failed");
    });
  }

  tokenInput.value = readToken();
  saveToken();
  tokenInput.addEventListener("change", saveToken);
  tokenInput.addEventListener("blur", saveToken);
  renderButton.addEventListener("click", stageRender);
  document.getElementById("presets").addEventListener("click", function (event) {
    var button = event.target.closest("button");
    if (!button) return;
    Array.prototype.forEach.call(document.querySelectorAll(".preset"), function (node) {
      node.classList.toggle("is-on", node === button);
    });
  });
  document.getElementById("enhance").addEventListener("click", enhanceCopy);
  document.getElementById("send-render").addEventListener("click", sendToRender);
  document.getElementById("cancel").addEventListener("click", cancelJob);
  document.getElementById("free-vram").addEventListener("click", freeVram);
  document.getElementById("lightbox-close").addEventListener("click", closeLightbox);
  document.getElementById("lightbox-download").addEventListener("click", downloadLightbox);
  loadModels();
  refreshGallery();
  watchHealth();
})();
</script>
</body>
</html>
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _env_flag(name: str, default: str) -> str:
    return os.environ.get(name, default).strip().lower()


def bind_host() -> str:
    host = os.environ.get("BAD_BIND_HOST", "127.0.0.1").strip()
    return host or "127.0.0.1"


def bridge_port() -> int:
    raw = os.environ.get("BAD_PORT", "8787").strip()
    try:
        port = int(raw)
    except ValueError:
        port = 8787
    return min(65535, max(1, port))


def output_dir() -> Path:
    raw = os.environ.get("BAD_OUTPUT_DIR", "").strip()
    if raw:
        return Path(raw)
    if os.name == "nt":
        return _WINDOWS_OUTPUT
    return Path(__file__).resolve().parent / "bad_output"


def ensure_output_dir() -> Path:
    path = output_dir()
    path.mkdir(parents=True, exist_ok=True)
    return path


def comfy_url() -> str:
    return os.environ.get("COMFYUI_URL", "http://127.0.0.1:8188").strip().rstrip("/")


def ollama_url() -> str:
    return os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434").strip().rstrip("/")


def ollama_model() -> str:
    return os.environ.get("OLLAMA_MODEL", "llama3.2").strip() or "llama3.2"


def ollama_enabled() -> bool:
    if _env_flag("OLLAMA_ENABLED", "1") in _OFF_VALUES:
        return False
    if ollama_model().lower() in _OFF_VALUES:
        return False
    return True


def _bounded_int(name: str, default: int, low: int, high: int) -> int:
    raw = os.environ.get(name, "").strip()
    try:
        value = int(raw) if raw else default
    except ValueError:
        value = default
    return max(low, min(high, value))


def _bounded_float(name: str, default: float, low: float, high: float) -> float:
    raw = os.environ.get(name, "").strip()
    try:
        value = float(raw) if raw else default
    except ValueError:
        value = default
    return max(low, min(high, value))


def clamp_dimension(value: int) -> int:
    value = max(64, min(1280, int(value)))
    snapped = value - (value % 8)
    return snapped if snapped >= 64 else 64


def dimension(name: str, default: int) -> int:
    return clamp_dimension(_bounded_int(name, default, 64, 1280))


def clamp_steps(value: int | None) -> int:
    if value is None:
        return _bounded_int("COMFY_STEPS", 20, 1, 30)
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = 20
    return max(1, min(30, number))


def clamp_cfg(value: float | None) -> float:
    if value is None:
        return _bounded_float("COMFY_CFG", 7.0, 1.0, 10.0)
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = 7.0
    return max(1.0, min(10.0, number))


def clean_model(value: str) -> str:
    text = (value or "").strip()
    if text and _MODEL_NAME.fullmatch(text):
        return text
    return ""


def poll_interval() -> float:
    raw = os.environ.get("COMFY_POLL_INTERVAL", "1.0").strip()
    try:
        value = float(raw)
    except ValueError:
        value = 1.0
    return max(0.01, value)


def poll_timeout() -> float:
    raw = os.environ.get("COMFY_POLL_TIMEOUT", "600").strip()
    try:
        value = float(raw)
    except ValueError:
        value = 600.0
    return max(0.05, value)


def probe_timeout() -> float:
    raw = os.environ.get("BAD_PROBE_TIMEOUT", "2.0").strip()
    try:
        value = float(raw)
    except ValueError:
        value = 2.0
    return max(0.2, value)


def build_raw_prompt(storyboard: str, duration: str) -> str:
    clean = " ".join(storyboard.split())
    return (
        "Real human streetwear models and Captain Rojo, crimson visor, "
        "dark navy studio, cinematic commercial still, high detail, "
        f"{duration}. Storyboard: {clean}"
    )


def negative_prompt() -> str:
    custom = os.environ.get("COMFY_NEGATIVE", "").strip()
    if custom:
        return custom
    return (
        "cartoon, anime, illustration, blackletter, gothic type, trading card, "
        "collectible card, watermark, logo clutter, blurry, deformed, extra fingers, "
        "lowres, text, subtitles"
    )


def build_workflow(
    prompt: str,
    job_id: str,
    seed: int,
    *,
    width: int | None = None,
    height: int | None = None,
    steps: int | None = None,
    cfg: float | None = None,
    negative: str | None = None,
) -> dict[str, Any]:
    """ComfyUI API-format txt2img graph. One latent, capped for 8GB VRAM."""
    used_negative = negative.strip() if isinstance(negative, str) and negative.strip() else negative_prompt()
    return {
        "4": {
            "class_type": "CheckpointLoaderSimple",
            "inputs": {
                "ckpt_name": os.environ.get(
                    "COMFY_CHECKPOINT", "v1-5-pruned-emaonly.safetensors"
                ).strip()
                or "v1-5-pruned-emaonly.safetensors"
            },
        },
        "5": {
            "class_type": "EmptyLatentImage",
            "inputs": {
                "width": clamp_dimension(width) if width is not None else dimension("COMFY_WIDTH", 768),
                "height": clamp_dimension(height) if height is not None else dimension("COMFY_HEIGHT", 432),
                "batch_size": 1,
            },
        },
        "6": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": prompt, "clip": ["4", 1]},
        },
        "7": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": used_negative, "clip": ["4", 1]},
        },
        "3": {
            "class_type": "KSampler",
            "inputs": {
                "seed": seed,
                "steps": clamp_steps(steps),
                "cfg": clamp_cfg(cfg),
                "sampler_name": os.environ.get("COMFY_SAMPLER", "euler").strip() or "euler",
                "scheduler": os.environ.get("COMFY_SCHEDULER", "normal").strip() or "normal",
                "denoise": 1.0,
                "model": ["4", 0],
                "positive": ["6", 0],
                "negative": ["7", 0],
                "latent_image": ["5", 0],
            },
        },
        "8": {
            "class_type": "VAEDecode",
            "inputs": {"samples": ["3", 0], "vae": ["4", 2]},
        },
        "9": {
            "class_type": "SaveImage",
            "inputs": {"filename_prefix": job_id, "images": ["8", 0]},
        },
    }


def tokens_match(supplied: str, expected: str) -> bool:
    supplied_hash = hashlib.sha256(supplied.encode("utf-8")).digest()
    expected_hash = hashlib.sha256(expected.encode("utf-8")).digest()
    return secrets.compare_digest(supplied_hash, expected_hash)


def require_hud_token(request: Request) -> None:
    expected = os.environ.get("BAD_HUD_TOKEN", "").strip()
    if not expected:
        return
    supplied: list[str] = []
    header = request.headers.get("x-bad-token", "").strip()
    if header:
        supplied.append(header)
    authorization = request.headers.get("authorization", "")
    scheme, _, rest = authorization.partition(" ")
    if scheme.lower() == "bearer" and rest.strip():
        supplied.append(rest.strip())
    if not supplied or not any(tokens_match(item, expected) for item in supplied):
        raise HTTPException(
            status_code=401,
            detail="Invalid or missing HUD token",
            headers={"WWW-Authenticate": "Bearer"},
        )


def resolve_output_file(filename: str) -> Path:
    if (
        not isinstance(filename, str)
        or not filename
        or filename != Path(filename).name
        or ".." in filename
        or "/" in filename
        or "\\" in filename
        or "\x00" in filename
        or not SAFE_OUTPUT_NAME.fullmatch(filename)
    ):
        raise HTTPException(status_code=400, detail="Invalid filename")
    root = output_dir().resolve()
    candidate = (root / filename).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid filename") from exc
    if not candidate.is_file():
        raise HTTPException(status_code=404, detail="Output not found")
    return candidate


def list_output_records(limit: int) -> list[dict[str, Any]]:
    root = output_dir()
    if not root.is_dir():
        return []
    records: list[dict[str, Any]] = []
    resolved_root = root.resolve()
    for path in root.iterdir():
        name = path.name
        if not SAFE_OUTPUT_NAME.fullmatch(name):
            continue
        try:
            resolved = path.resolve()
            resolved.relative_to(resolved_root)
        except (OSError, ValueError):
            continue
        if not resolved.is_file():
            continue
        stat = resolved.stat()
        records.append(
            {
                "filename": name,
                "url": f"/outputs/{name}",
                "bytes": stat.st_size,
                "modified": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(
                    timespec="seconds"
                ),
            }
        )
    records.sort(key=lambda item: (item["modified"], item["filename"]), reverse=True)
    return records[:limit]


@dataclass
class Job:
    job_id: str
    status: str
    storyboard: str
    duration: str
    seq: int
    prompt: str = ""
    expanded: bool = False
    expansion_note: str = ""
    error: str = ""
    filename: str = ""
    url: str = ""
    comfy_prompt_id: str = ""
    seed: int | None = None
    preset: str = "widescreen"
    width: int = 1280
    height: int = 720
    steps: int = 20
    cfg: float = 7.0
    negative: str = ""
    model: str = ""
    created_at: str = ""
    updated_at: str = ""

    def touch(self, status: str | None = None) -> None:
        if status:
            self.status = status
            logger.info("Job %s -> %s", self.job_id, status)
        self.updated_at = now_iso()

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "status": self.status,
            "storyboard": self.storyboard,
            "duration": self.duration,
            "prompt": self.prompt,
            "expanded": self.expanded,
            "expansion_note": self.expansion_note,
            "error": self.error,
            "filename": self.filename,
            "url": self.url,
            "comfy_prompt_id": self.comfy_prompt_id,
            "seed": self.seed,
            "preset": self.preset,
            "width": self.width,
            "height": self.height,
            "steps": self.steps,
            "cfg": self.cfg,
            "negative": self.negative,
            "model": self.model,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


class RenderEngine:
    """Single consumer of an asyncio queue. One ComfyUI render occupies the GPU."""

    def __init__(self) -> None:
        self.queue: asyncio.Queue[str] = asyncio.Queue()
        self.jobs: dict[str, Job] = {}
        self.active_job_id: str | None = None
        self.transport: httpx.AsyncBaseTransport | None = None
        self.client_id = str(uuid.uuid4())
        self._seq = 0
        self._worker_task: asyncio.Task[None] | None = None

    def reset(self) -> None:
        self.jobs.clear()
        self.active_job_id = None
        self.transport = None

    def make_client(self, timeout: float) -> httpx.AsyncClient:
        kwargs: dict[str, Any] = {
            "timeout": httpx.Timeout(timeout),
            "trust_env": False,
            "follow_redirects": False,
        }
        if self.transport is not None:
            kwargs["transport"] = self.transport
        return httpx.AsyncClient(**kwargs)

    def enqueue(self, body: RenderRequest) -> Job:
        self._seq += 1
        stamp = now_iso()
        preset_name = body.preset if body.preset in PRESETS else "widescreen"
        spec = PRESETS[preset_name]
        job = Job(
            job_id=f"BAD_{uuid.uuid4().hex[:8]}",
            status="queued",
            storyboard=body.storyboard,
            duration=body.duration,
            seq=self._seq,
            seed=body.seed,
            preset=preset_name,
            width=clamp_dimension(int(spec["width"])),
            height=clamp_dimension(int(spec["height"])),
            steps=clamp_steps(body.steps),
            cfg=clamp_cfg(body.cfg),
            negative=body.negative.strip(),
            model=clean_model(body.model),
            created_at=stamp,
            updated_at=stamp,
        )
        self.jobs[job.job_id] = job
        self._trim()
        logger.info("Job %s -> queued", job.job_id)
        return job

    def _trim(self) -> None:
        if len(self.jobs) <= 200:
            return
        finished = [
            job for job in self.jobs.values() if job.status in {"complete", "failed", "cancelled"}
        ]
        finished.sort(key=lambda job: job.seq)
        while len(self.jobs) > 200 and finished:
            old = finished.pop(0)
            if old.job_id != self.active_job_id:
                self.jobs.pop(old.job_id, None)

    def recent(self, limit: int) -> list[dict[str, Any]]:
        ordered = sorted(self.jobs.values(), key=lambda job: job.seq, reverse=True)
        return [job.to_dict() for job in ordered[:limit]]

    async def start(self) -> None:
        if self._worker_task and not self._worker_task.done():
            return
        # Bind a fresh queue to the running loop. TestClient builds a new loop
        # per test, and asyncio.Queue cannot be reused across loops.
        self.queue = asyncio.Queue()
        self._worker_task = asyncio.create_task(self._worker(), name="bad-vram-worker")

    async def stop(self) -> None:
        task = self._worker_task
        self._worker_task = None
        if not task:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    async def _worker(self) -> None:
        while True:
            job_id = await self.queue.get()
            self.active_job_id = job_id
            try:
                if job_id in self.jobs:
                    await self._process(job_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._mark_failed(job_id, exc)
            finally:
                if self.active_job_id == job_id:
                    self.active_job_id = None
                self.queue.task_done()

    def _mark_failed(self, job_id: str, exc: BaseException) -> None:
        job = self.jobs.get(job_id)
        if not job or job.status == "complete":
            return
        message = str(exc).strip() or exc.__class__.__name__
        job.error = message[:2000]
        job.touch("failed")
        logger.warning("Job %s failed: %s", job_id, job.error)

    async def _process(self, job_id: str) -> None:
        job = self.jobs.get(job_id)
        if not job or job.status == "cancelled":
            return
        raw = build_raw_prompt(job.storyboard, job.duration)
        job.prompt = raw
        job.touch()
        if job.status == "cancelled":
            return
        if ollama_enabled():
            job.touch("expanding")
            expanded = await expand_prompt(job.storyboard, job.duration, raw, job.model)
            if job.status == "cancelled":
                return
            if expanded:
                job.prompt = expanded
                job.expanded = True
                job.expansion_note = "Prompt expanded locally with Ollama."
            else:
                job.expanded = False
                job.prompt = raw
                job.expansion_note = "Ollama unreachable; using the raw prompt."
        else:
            job.expanded = False
            job.expansion_note = "Prompt expansion disabled."
        if job.status == "cancelled":
            return
        job.touch("rendering")
        await render_with_comfy(job)
        if job.status == "cancelled":
            return
        job.error = ""
        job.touch("complete")


engine = RenderEngine()


def hud_html() -> str:
    return HUD_HTML


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        ensure_output_dir()
    except OSError:
        logger.warning("Could not create output directory %s", output_dir())
    await engine.start()
    try:
        yield
    finally:
        await engine.stop()


app = FastAPI(title="B.A.D. Studio", lifespan=lifespan)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Frame-Options"] = "DENY"
    if request.url.path.startswith("/api/") or request.url.path.startswith("/outputs/"):
        response.headers["Cache-Control"] = "no-store"
    return response


class RenderRequest(BaseModel):
    storyboard: str = Field(min_length=1, max_length=8000)
    duration: str = Field(default="20s Master", max_length=64)
    preset: Literal["widescreen", "square", "vertical", "logo"] = "widescreen"
    negative: str = Field(default="", max_length=2000)
    steps: int = Field(default=20, ge=1, le=100)
    cfg: float = Field(default=7.0, ge=1.0, le=20.0)
    seed: int | None = Field(default=None, ge=0, le=2**31 - 1)
    model: str = Field(default="", max_length=128)


class EnhanceRequest(BaseModel):
    text: str = Field(min_length=1, max_length=8000)
    mode: Literal["image_prompt", "ad_hook", "tagline", "script_beats"]
    model: str = Field(default="", max_length=128)


@app.get("/")
async def home():
    return HTMLResponse(
        hud_html(),
        headers={
            "Content-Security-Policy": (
                "default-src 'none'; "
                "img-src 'self' blob:; "
                "style-src 'unsafe-inline'; "
                "script-src 'unsafe-inline'; "
                "connect-src 'self'; "
                "base-uri 'none'; "
                "form-action 'none'; "
                "frame-ancestors 'none'"
            ),
            "Cache-Control": "no-store",
        },
    )


def _packaged_asset(filename: str) -> Path:
    """Return one file shipped in assets/. Names are fixed by the caller."""
    root = ASSETS_DIR.resolve()
    candidate = (root / filename).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="Asset not found") from exc
    if not candidate.is_file():
        raise HTTPException(status_code=404, detail="Asset not found")
    return candidate


@app.get("/assets/bad-studio-emblem.png")
async def studio_emblem():
    return FileResponse(_packaged_asset("bad-studio-emblem.png"), media_type="image/png")


@app.get("/apple-touch-icon.png")
async def apple_touch_icon():
    return FileResponse(_packaged_asset("apple-touch-icon.png"), media_type="image/png")


@app.get("/manifest.json")
async def web_manifest():
    return JSONResponse(WEB_MANIFEST, media_type="application/manifest+json")


def build_ipad_profile(base_url: str) -> str:
    """Apple Web Clip profile so the iPad can install the HUD from Safari."""
    hud_url = base_url.strip().rstrip("/")
    safe_url = (
        hud_url.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )
    icon_b64 = base64.b64encode(_packaged_asset("apple-touch-icon.png").read_bytes()).decode("ascii")
    wrapped = "\n".join(icon_b64[index : index + 68] for index in range(0, len(icon_b64), 68))
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
        '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
        '<plist version="1.0">\n'
        "<dict>\n"
        "  <key>PayloadContent</key>\n"
        "  <array>\n"
        "    <dict>\n"
        "      <key>FullScreen</key>\n"
        "      <true/>\n"
        "      <key>Icon</key>\n"
        "      <data>\n"
        f"{wrapped}\n"
        "      </data>\n"
        "      <key>IsRemovable</key>\n"
        "      <true/>\n"
        "      <key>Label</key>\n"
        "      <string>B.A.D. Studio</string>\n"
        "      <key>PayloadDescription</key>\n"
        "      <string>Adds the B.A.D. Studio HUD to the iPad Home Screen.</string>\n"
        "      <key>PayloadDisplayName</key>\n"
        "      <string>B.A.D. Studio</string>\n"
        "      <key>PayloadIdentifier</key>\n"
        "      <string>com.badstudio.hud.webclip</string>\n"
        "      <key>PayloadType</key>\n"
        "      <string>com.apple.webClip.managed</string>\n"
        "      <key>PayloadUUID</key>\n"
        "      <string>8C2A1F44-6B1E-4A7D-9C31-0B5E2A7D4F10</string>\n"
        "      <key>PayloadVersion</key>\n"
        "      <integer>1</integer>\n"
        "      <key>Precomposed</key>\n"
        "      <true/>\n"
        "      <key>URL</key>\n"
        f"      <string>{safe_url}</string>\n"
        "    </dict>\n"
        "  </array>\n"
        "  <key>PayloadDisplayName</key>\n"
        "  <string>B.A.D. Studio HUD</string>\n"
        "  <key>PayloadIdentifier</key>\n"
        "  <string>com.badstudio.hud</string>\n"
        "  <key>PayloadRemovalDisallowed</key>\n"
        "  <false/>\n"
        "  <key>PayloadType</key>\n"
        "  <string>Configuration</string>\n"
        "  <key>PayloadUUID</key>\n"
        "  <string>5F0E9C22-1A44-4D88-B6A1-3C7D90E2B451</string>\n"
        "  <key>PayloadVersion</key>\n"
        "  <integer>1</integer>\n"
        "</dict>\n"
        "</plist>\n"
    )


@app.get("/install-ipad-profile")
async def install_ipad_profile(request: Request):
    profile = build_ipad_profile(str(request.base_url))
    return Response(
        content=profile,
        media_type="application/x-apple-aspen-config",
        headers={
            "Content-Disposition": 'attachment; filename="BAD-Studio-HUD.mobileconfig"',
            "Cache-Control": "no-store",
        },
    )


@app.get("/api/health")
async def health(request: Request):
    require_hud_token(request)
    comfy, ollama = await asyncio.gather(
        probe_comfy(),
        probe_ollama(),
    )
    return {
        "status": "ok" if comfy.get("ok") else "degraded",
        "queue_depth": engine.queue.qsize(),
        "active_job": engine.active_job_id,
        "vram_slots": 1,
        "comfyui": comfy,
        "ollama": ollama,
        "output_dir": str(output_dir()),
        "bind_host": bind_host(),
    }


@app.get("/api/jobs")
async def list_jobs(request: Request, limit: int = 20):
    require_hud_token(request)
    limit = max(1, min(50, limit))
    return {"jobs": engine.recent(limit)}


@app.get("/api/jobs/{job_id}")
async def get_job(job_id: str, request: Request):
    require_hud_token(request)
    job = engine.jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return job.to_dict()


@app.get("/api/models")
async def list_models(request: Request):
    require_hud_token(request)
    result = await probe(f"{ollama_url()}/api/tags")
    payload = result.pop("payload", None)
    names = ollama_model_names(payload) if result.get("ok") else []
    return {
        "ok": bool(result.get("ok")),
        "enabled": ollama_enabled(),
        "default": ollama_model(),
        "models": names,
        "detail": result.get("detail") or "",
    }


@app.post("/api/enhance-prompt")
async def enhance_prompt(body: EnhanceRequest, request: Request):
    require_hud_token(request)
    model = clean_model(body.model) or ollama_model()
    text, error = await call_ollama(enhance_instruction(body.mode, body.text), model)
    if text:
        return {
            "mode": body.mode,
            "model": model,
            "text": text,
            "source": "ollama",
            "note": "Enhanced locally with Ollama.",
        }
    return {
        "mode": body.mode,
        "model": model,
        "text": body.text.strip(),
        "source": "raw",
        "note": error or "Ollama unreachable; using the original text.",
    }


@app.get("/api/outputs")
async def list_outputs(request: Request, limit: int = 24):
    require_hud_token(request)
    limit = max(1, min(60, limit))
    return {"outputs": list_output_records(limit)}


@app.delete("/api/outputs/{filename}")
async def delete_output(filename: str, request: Request):
    require_hud_token(request)
    path = resolve_output_file(filename)
    path.unlink()
    return {"deleted": filename}


@app.post("/api/jobs/{job_id}/cancel")
async def cancel_job(job_id: str, request: Request):
    require_hud_token(request)
    job = engine.jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.status != "queued":
        raise HTTPException(
            status_code=409,
            detail=f"Job is {job.status} and cannot be cancelled",
        )
    job.error = "Cancelled from the HUD"
    job.touch("cancelled")
    return job.to_dict()


@app.post("/api/comfy/free-vram")
async def comfy_free_vram(request: Request):
    require_hud_token(request)
    return await free_comfy_vram()


@app.post("/api/render-ad")
async def render_ad(body: RenderRequest, request: Request):
    require_hud_token(request)
    job = engine.enqueue(body)
    await engine.queue.put(job.job_id)
    return JSONResponse(
        status_code=202,
        content={
            "job_id": job.job_id,
            "status": job.status,
            "queue_depth": engine.queue.qsize(),
        },
    )


@app.get("/outputs/{filename}")
async def serve_output(filename: str, request: Request):
    require_hud_token(request)
    path = resolve_output_file(filename)
    media = MEDIA_TYPES.get(path.suffix.lower(), "application/octet-stream")
    return FileResponse(
        path,
        media_type=media,
        content_disposition_type="inline",
        headers={"Cache-Control": "no-store"},
    )


async def probe(url: str) -> dict[str, Any]:
    started = time.perf_counter()
    payload: Any = None
    try:
        async with engine.make_client(probe_timeout()) as client:
            response = await client.get(url)
        ok = 200 <= response.status_code < 300
        detail = "reachable" if ok else f"HTTP {response.status_code}"
        if ok:
            try:
                payload = response.json()
            except ValueError:
                payload = None
    except Exception as exc:
        ok = False
        detail = (str(exc).strip() or exc.__class__.__name__)[:180]
    return {
        "ok": ok,
        "detail": detail,
        "latency_ms": int((time.perf_counter() - started) * 1000),
        "payload": payload,
    }


def extract_gpu(payload: Any) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None
    devices = payload.get("devices")
    if not isinstance(devices, list) or not devices or not isinstance(devices[0], dict):
        return None
    device = devices[0]
    total = device.get("vram_total")
    free = device.get("vram_free")
    if not isinstance(total, (int, float)) or not isinstance(free, (int, float)):
        return None
    total_mb = int(total) // (1024 * 1024)
    free_mb = int(free) // (1024 * 1024)
    name = device.get("name") or device.get("type") or "gpu"
    return {
        "name": str(name),
        "vram_total_mb": total_mb,
        "vram_free_mb": free_mb,
        "vram_used_mb": max(0, total_mb - free_mb),
    }


def ollama_model_names(payload: Any) -> list[str]:
    if not isinstance(payload, dict):
        return []
    names: list[str] = []
    for item in payload.get("models") or []:
        if isinstance(item, str) and item.strip():
            names.append(item.strip())
        elif isinstance(item, dict):
            name = item.get("name") or item.get("model")
            if isinstance(name, str) and name.strip():
                names.append(name.strip())
    return names


async def probe_comfy() -> dict[str, Any]:
    result = await probe(f"{comfy_url()}/system_stats")
    payload = result.pop("payload", None)
    gpu = extract_gpu(payload)
    if gpu:
        result["gpu"] = gpu
    result["url"] = comfy_url()
    return result


async def probe_ollama() -> dict[str, Any]:
    if not ollama_enabled():
        return {
            "ok": False,
            "enabled": False,
            "detail": "disabled",
            "latency_ms": 0,
            "url": ollama_url(),
        }
    result = await probe(f"{ollama_url()}/api/tags")
    result.pop("payload", None)
    result["enabled"] = True
    result["url"] = ollama_url()
    return result


def enhance_instruction(mode: str, text: str) -> str:
    briefs = {
        "image_prompt": (
            "Turn the idea below into one vivid live-action image prompt for a "
            "streetwear commercial still. Captain Rojo is a human creative director "
            "in a crimson visor and a dark navy studio. Real human models only. "
            "No cartoons and no blackletter type. One paragraph, no markdown."
        ),
        "ad_hook": (
            "Write a spoken one or two sentence hook for a streetwear commercial. "
            "Voice is Captain Rojo: direct, sharp, and confident. No hashtags and no markdown."
        ),
        "tagline": (
            "Write one short tagline, eight words or fewer, for Build a Dream streetwear. "
            "No markdown and no quotation marks."
        ),
        "script_beats": (
            "Turn the idea into three short storyboard beats labeled Hook, Body, and CTA. "
            "Live action, real human models, Captain Rojo in a crimson visor. Plain text."
        ),
    }
    return briefs[mode] + "\n\nIdea:\n" + text.strip()


async def call_ollama(prompt: str, model: str) -> tuple[str | None, str]:
    timeout = _bounded_float("OLLAMA_TIMEOUT", 30.0, 1.0, 120.0)
    try:
        async with engine.make_client(timeout) as client:
            response = await client.post(
                f"{ollama_url()}/api/generate",
                json={
                    "model": model,
                    "prompt": prompt,
                    "stream": False,
                    "options": {"temperature": 0.4, "num_predict": 400},
                },
            )
        if response.status_code >= 400:
            return None, f"Ollama HTTP {response.status_code}"
        payload = response.json()
        text = ""
        if isinstance(payload, dict):
            text = str(payload.get("response") or "").strip()
        if not text:
            return None, "Ollama returned an empty response"
        return text[:2000].rstrip(), ""
    except (httpx.HTTPError, OSError, ValueError) as exc:
        logger.warning("Ollama request failed", exc_info=True)
        message = str(exc).strip() or exc.__class__.__name__
        return None, message[:180]


async def expand_prompt(storyboard: str, duration: str, raw: str, model: str = "") -> str | None:
    if not ollama_enabled():
        return None
    instruction = (
        "Rewrite the storyboard as one vivid live-action image prompt for a "
        "streetwear commercial still. Captain Rojo is a human creative director "
        "wearing a crimson visor in a dark navy studio. Real human models only. "
        "No cartoons, no trading cards, no collectible cards, no blackletter type. "
        "One paragraph, no markdown. "
        f"Duration: {duration}. Storyboard: {storyboard.strip()}"
    )
    chosen = clean_model(model) or ollama_model()
    text, _error = await call_ollama(instruction, chosen)
    return text


async def free_comfy_vram() -> dict[str, Any]:
    try:
        async with engine.make_client(max(probe_timeout(), 2.0)) as client:
            response = await client.post(
                f"{comfy_url()}/free",
                json={"unload_models": True, "free_memory": True},
            )
        if response.status_code >= 400:
            raise RuntimeError(f"HTTP {response.status_code}")
    except (httpx.HTTPError, OSError, RuntimeError) as exc:
        message = str(exc).strip() or exc.__class__.__name__
        raise HTTPException(
            status_code=502,
            detail=f"ComfyUI did not release VRAM: {message[:180]}",
        ) from exc
    return {"ok": True, "detail": "ComfyUI released VRAM"}


def parse_prompt_response(response: httpx.Response) -> str:
    preview = response.text[:800]
    if response.status_code >= 400:
        raise RuntimeError(
            f"ComfyUI rejected the workflow (HTTP {response.status_code}): {preview}"
        )
    try:
        body = response.json()
    except ValueError as exc:
        raise RuntimeError(f"ComfyUI returned a non-JSON prompt response: {preview}") from exc
    if not isinstance(body, dict):
        raise RuntimeError("ComfyUI prompt response was not an object")
    error = body.get("error")
    if error:
        if isinstance(error, dict):
            message = error.get("message") or error.get("type") or "unknown prompt error"
            details = error.get("details") or ""
            extra = f" ({details})" if details else ""
            raise RuntimeError(f"ComfyUI prompt error: {message}{extra}")
        raise RuntimeError(f"ComfyUI prompt error: {error}")
    node_errors = body.get("node_errors") or {}
    if node_errors:
        raise RuntimeError(f"ComfyUI node errors: {json.dumps(node_errors)[:500]}")
    prompt_id = body.get("prompt_id")
    if not isinstance(prompt_id, str) or not prompt_id.strip():
        raise RuntimeError("ComfyUI did not return a prompt_id")
    return prompt_id.strip()


def history_entry(payload: Any, prompt_id: str) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None
    wrapped = payload.get(prompt_id)
    if isinstance(wrapped, dict):
        return wrapped
    if "outputs" in payload or "status" in payload:
        return payload
    return None


def first_image(entry: dict[str, Any]) -> dict[str, Any] | None:
    outputs = entry.get("outputs") or {}
    if not isinstance(outputs, dict):
        return None
    for node in outputs.values():
        if isinstance(node, dict):
            images = node.get("images") or []
            if images and isinstance(images[0], dict):
                return images[0]
    return None


def image_location(image: dict[str, Any]) -> tuple[str, str, str]:
    filename = image.get("filename")
    if not isinstance(filename, str) or not filename.strip():
        raise RuntimeError("ComfyUI output is missing a filename")
    filename = filename.strip()
    if any(token in filename for token in ("/", "\\", "..")) or "\x00" in filename:
        raise RuntimeError("ComfyUI returned an unsafe output filename")
    subfolder = image.get("subfolder") or ""
    if not isinstance(subfolder, str):
        raise RuntimeError("ComfyUI returned an unsafe output subfolder")
    subfolder = subfolder.replace("\\", "/").strip("/")
    if subfolder and any(part in {"", ".", ".."} for part in subfolder.split("/")):
        raise RuntimeError("ComfyUI returned an unsafe output subfolder")
    image_type = image.get("type") or "output"
    if image_type not in {"output", "temp", "input"}:
        image_type = "output"
    return filename, subfolder, image_type


async def wait_for_history(client: httpx.AsyncClient, prompt_id: str) -> dict[str, Any]:
    timeout = poll_timeout()
    deadline = time.monotonic() + timeout
    url = f"{comfy_url()}/history/{prompt_id}"
    last_error = ""
    while time.monotonic() < deadline:
        response = await client.get(url)
        if response.status_code >= 400:
            last_error = f"ComfyUI history HTTP {response.status_code}"
        else:
            try:
                payload = response.json()
            except ValueError:
                last_error = "ComfyUI history was not JSON"
            else:
                entry = history_entry(payload, prompt_id)
                if entry is not None:
                    status = entry.get("status") or {}
                    if not isinstance(status, dict):
                        status = {}
                    status_str = str(status.get("status_str") or "")
                    if status_str == "error":
                        messages = status.get("messages") or []
                        raise RuntimeError(f"ComfyUI render failed: {messages}")
                    if status.get("completed") or status_str == "success":
                        return entry
        await asyncio.sleep(poll_interval())
    if last_error:
        raise TimeoutError(f"{last_error}; timed out after {timeout:.0f}s")
    raise TimeoutError(
        f"ComfyUI render timed out after {timeout:.0f}s waiting for history {prompt_id}"
    )


def save_png(job_id: str, content: bytes) -> str:
    if not content:
        raise RuntimeError("ComfyUI returned an empty image")
    filename = f"{job_id}.png"
    try:
        with Image.open(BytesIO(content)) as img:
            img.load()
            frame = img.convert("RGB")
            dest = ensure_output_dir() / filename
            frame.save(dest, format="PNG")
    except Exception as exc:
        raise RuntimeError(f"ComfyUI output was not a readable image: {exc}") from exc
    return filename


async def render_with_comfy(job: Job) -> None:
    if job.seed is None:
        job.seed = random.SystemRandom().randint(0, 2**31 - 1)
    workflow = build_workflow(
        job.prompt,
        job.job_id,
        job.seed,
        width=job.width,
        height=job.height,
        steps=job.steps,
        cfg=job.cfg,
        negative=job.negative,
    )
    timeout = _bounded_float("COMFY_HTTP_TIMEOUT", 60.0, 1.0, 300.0)
    async with engine.make_client(timeout) as client:
        submitted = await client.post(
            f"{comfy_url()}/prompt",
            json={"prompt": workflow, "client_id": engine.client_id},
        )
        prompt_id = parse_prompt_response(submitted)
        job.comfy_prompt_id = prompt_id
        entry = await wait_for_history(client, prompt_id)
        image_meta = first_image(entry)
        if not image_meta:
            raise RuntimeError("ComfyUI finished without an output image")
        filename, subfolder, image_type = image_location(image_meta)
        downloaded = await client.get(
            f"{comfy_url()}/view",
            params={"filename": filename, "subfolder": subfolder, "type": image_type},
        )
        if downloaded.status_code >= 400:
            raise RuntimeError(
                f"ComfyUI image download failed (HTTP {downloaded.status_code})"
            )
        job.filename = save_png(job.job_id, downloaded.content)
        job.url = f"/outputs/{job.filename}"


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host=bind_host(), port=bridge_port())
