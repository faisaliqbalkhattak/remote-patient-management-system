"""
Local Wi-Fi Gateway Server & Real-Time Clinician Dashboard for LFNS.

Receives live HTTP POST telemetry packets from the ESP32-S3 (AD8232 ECG + MAX30102),
executes Latency-Aware Fog Node Selection (LFNS) across F1..F4, logs historical
records asynchronously to Cloud storage, and serves a live Web Dashboard.

Usage:
  py gateway_server.py                     # Ready for real ESP32-S3 over Wi-Fi
  py gateway_server.py --simulate-esp32    # Also injects mock ESP32 packets for dry-run testing
"""

from __future__ import annotations

import argparse
import json
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List

ROOT_DIR = Path(__file__).resolve().parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from core.fog_runtime import LiveFogClusterRuntime
from core.mock_sensors import MockAD8232ECG, MockMAX30102

DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>LFNS Clinician Telemetry Gateway</title>
<style>
  :root {
    --bg: #ffffff;
    --panel: #ffffff;
    --border: #d1d5db;
    --border-subtle: #e5e7eb;
    --text: #111827;
    --muted: #4b5563;
    --dim: #6b7280;
    --accent-green: #15803d;
    --accent-blue: #1d4ed8;
    --accent-amber: #b45309;
    --accent-red: #dc2626;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
    background: var(--bg);
    color: var(--text);
    padding: 18px 22px;
    font-size: 15px;
    line-height: 1.5;
  }
  .header {
    display: flex;
    justify-content: space-between;
    align-items: center;
    flex-wrap: wrap;
    gap: 10px;
    padding-bottom: 14px;
    border-bottom: 2px solid #111827;
    margin-bottom: 16px;
  }
  .header h1 {
    font-size: 1.28rem;
    font-weight: 700;
    letter-spacing: 0.02em;
    text-transform: uppercase;
    color: var(--text);
  }
  .sub {
    color: var(--muted);
    font-size: 0.86rem;
    margin-top: 3px;
  }
  .status-badge {
    font-size: 0.82rem;
    font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    padding: 6px 12px;
    border: 1px solid var(--border);
    background: #f9fafb;
    color: var(--text);
    font-weight: 600;
  }
  .status-badge.live {
    border-color: var(--accent-green);
    color: var(--accent-green);
    background: #f0fdf4;
  }

  .controls {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    align-items: center;
    margin-bottom: 14px;
    padding: 10px 12px;
    background: #f9fafb;
    border: 1px solid var(--border);
  }
  .controls-label {
    font-size: 0.82rem;
    text-transform: uppercase;
    letter-spacing: 0.05em;
    font-weight: 700;
    color: var(--text);
    margin-right: 4px;
  }
  button {
    background: #ffffff;
    color: #111827;
    border: 1px solid #9ca3af;
    padding: 6px 12px;
    font-size: 0.82rem;
    font-family: inherit;
    font-weight: 600;
    cursor: pointer;
    transition: background 0.12s, border-color 0.12s;
  }
  button:hover {
    background: #f3f4f6;
    border-color: #111827;
  }
  button.active-sc {
    background: #111827;
    color: #ffffff;
    border-color: #111827;
    font-weight: 700;
  }
  button.action-btn {
    border-style: dashed;
    border-color: #4b5563;
    margin-left: 4px;
  }

  .df-form {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    align-items: center;
  }
  .df-form label {
    font-size: 0.8rem;
    color: var(--muted);
    font-weight: 600;
  }
  .df-form input {
    background: #ffffff;
    color: var(--text);
    border: 1px solid #9ca3af;
    padding: 5px 10px;
    font-size: 0.82rem;
    font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    outline: none;
  }
  .df-form input:focus {
    border-color: #111827;
  }
  #dfHost { width: 185px; }
  #dfPort { width: 90px; }
  code {
    background: #f3f4f6;
    border: 1px solid var(--border-subtle);
    padding: 1px 5px;
    font-size: 0.78rem;
    color: var(--accent-blue);
  }

  .grid-top {
    display: grid;
    grid-template-columns: 1.55fr 1fr;
    gap: 14px;
    margin-bottom: 14px;
  }
  @media (max-width: 960px) { .grid-top { grid-template-columns: 1fr; } }

  .card {
    background: var(--panel);
    border: 1px solid var(--border);
    padding: 14px 16px;
  }
  .card-hdr {
    display: flex;
    justify-content: space-between;
    align-items: center;
    font-size: 0.82rem;
    text-transform: uppercase;
    letter-spacing: 0.05em;
    font-weight: 700;
    color: var(--text);
    padding-bottom: 8px;
    margin-bottom: 12px;
    border-bottom: 1px solid var(--border-subtle);
  }
  .card-hdr span:last-child {
    font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    font-weight: 600;
    color: var(--muted);
  }

  .vitals-row {
    display: grid;
    grid-template-columns: repeat(4, 1fr);
    gap: 10px;
    margin-bottom: 12px;
  }
  @media (max-width: 640px) { .vitals-row { grid-template-columns: repeat(2, 1fr); } }

  .vital-item {
    border: 1px solid var(--border-subtle);
    background: #f9fafb;
    padding: 10px;
  }
  .vital-item .v-label {
    font-size: 0.74rem;
    text-transform: uppercase;
    letter-spacing: 0.05em;
    font-weight: 700;
    color: var(--muted);
  }
  .vital-item .v-val {
    font-size: 1.65rem;
    font-weight: 700;
    font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    margin-top: 3px;
    color: var(--text);
    letter-spacing: -0.02em;
  }
  .vital-item .v-sub {
    font-size: 0.76rem;
    color: var(--dim);
    margin-top: 3px;
    font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  }

  /* Subtle Distinct Accent Colors */
  .c-green { color: var(--accent-green) !important; }
  .c-blue  { color: var(--accent-blue) !important; }
  .c-amber { color: var(--accent-amber) !important; }
  .c-red   { color: var(--accent-red) !important; }

  .ecg-wrap {
    position: relative;
  }
  canvas {
    width: 100%;
    height: 190px;
    background: #ffffff;
    border: 1px solid var(--border);
    display: block;
  }
  .ecg-time-footer {
    display: flex;
    justify-content: space-between;
    align-items: center;
    font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    font-size: 0.75rem;
    color: var(--muted);
    margin-top: 5px;
    padding: 0 2px;
  }

  .kpi-row {
    display: grid;
    grid-template-columns: repeat(2, 1fr);
    gap: 10px;
  }

  .nodes-grid {
    display: grid;
    grid-template-columns: repeat(4, 1fr);
    gap: 10px;
    margin-bottom: 14px;
  }
  @media (max-width: 850px) { .nodes-grid { grid-template-columns: repeat(2, 1fr); } }

  .node-box {
    background: var(--panel);
    border: 1px solid var(--border);
    padding: 12px;
    font-size: 0.82rem;
  }
  .node-box.down {
    border-color: #9ca3af;
    background: #f3f4f6;
    color: var(--muted);
  }
  .node-top {
    display: flex;
    justify-content: space-between;
    font-weight: 700;
    margin-bottom: 8px;
    padding-bottom: 6px;
    border-bottom: 1px solid var(--border-subtle);
    text-transform: uppercase;
    font-size: 0.78rem;
    letter-spacing: 0.04em;
    color: var(--text);
  }
  .node-line {
    display: flex;
    justify-content: space-between;
    margin-top: 4px;
    font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    font-size: 0.78rem;
  }
  .node-line span:first-child { color: var(--muted); }
  .node-line span:last-child { font-weight: 600; color: var(--text); }

  .table-wrap {
    overflow-x: auto;
  }
  table {
    width: 100%;
    border-collapse: collapse;
    font-size: 0.81rem;
    font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    background: #ffffff;
    color: var(--text);
  }
  th, td {
    text-align: left;
    padding: 7px 10px;
    border-bottom: 1px solid var(--border-subtle);
  }
  th {
    color: var(--text);
    font-weight: 700;
    font-size: 0.76rem;
    text-transform: uppercase;
    letter-spacing: 0.05em;
    background: #f3f4f6;
    border-bottom: 2px solid var(--border);
  }
  tbody tr:hover {
    background: #f9fafb;
  }
  .mono-bold {
    font-weight: 700;
    color: var(--accent-blue);
  }
  .cache-tag {
    font-size: 0.68rem;
    padding: 1px 4px;
    border: 1px solid var(--border);
    color: var(--muted);
    margin-left: 4px;
  }
</style>
</head>
<body>

  <div class="header">
    <div>
      <h1>LFNS Clinical Telemetry Gateway</h1>
      <div class="sub">Edge Hardware: ESP32-S3 | Sensors: AD8232 ECG (GPIO4/5/6), MAX30102 Optical PPG (GPIO8/9/10)</div>
    </div>
    <div id="espBadge" class="status-badge">WAITING FOR ESP32-S3...</div>
  </div>

  <div class="controls">
    <span class="controls-label">Fog Scenario:</span>
    <button id="sc_normal" onclick="setScenario('normal')">1. Normal LAN</button>
    <button id="sc_worked_example" onclick="setScenario('worked_example')">2. Worked Ex. (62%)</button>
    <button id="sc_f1_busy" onclick="setScenario('f1_busy')">3. F1 Busy Ward</button>
    <button id="sc_f1_slow_wifi" onclick="setScenario('f1_slow_wifi')">4. F1 Slow Wi-Fi</button>
    <button id="sc_f1_disconnected" onclick="setScenario('f1_disconnected')">5. Disconnect F1</button>
    <button id="sc_all_down" onclick="setScenario('all_down')">6. All Fog Down</button>
    <button class="action-btn" onclick="injectBurst()">+ Burst Traffic</button>
    <button class="action-btn" onclick="sendMockPacket()">+ 1 Test Packet</button>
  </div>

  <div class="card" style="margin-bottom: 14px;">
    <div class="card-hdr">
      <span>Doctor Frontend Link (Direct ESP32 Telemetry Mirror)</span>
      <span id="dfStatus">DISABLED</span>
    </div>
    <div class="df-form">
      <label for="dfHost">Doctor Frontend IP:</label>
      <input id="dfHost" type="text" placeholder="192.168.1.50" autocomplete="off" spellcheck="false">
      <label for="dfPort">Port:</label>
      <input id="dfPort" type="number" min="1" max="65535" placeholder="3000">
      <button onclick="saveDoctorFrontend()">Save &amp; Push to ESP32</button>
      <button onclick="disableDoctorFrontend()">Disable</button>
      <span id="dfMsg" class="sub" style="margin-top:0;"></span>
    </div>
    <div class="sub" style="margin-top:6px;">ESP32 reads this address from each gateway ACK and mirrors telemetry to <code>http://&lt;IP&gt;:&lt;PORT&gt;/api/v1/telemetry/request</code>.</div>
  </div>

  <div class="grid-top">
    <div class="card">
      <div class="card-hdr">
        <span>Live Patient Telemetry &amp; Continuous ECG Strip</span>
        <span id="clinicalBanner">STANDBY</span>
      </div>
      <div class="vitals-row">
        <div class="vital-item">
          <div class="v-label">AD8232 ECG</div>
          <div class="v-val" id="vEcgBpm">--</div>
          <div class="v-sub" id="vEcgSub">RR: -- ms</div>
        </div>
        <div class="vital-item">
          <div class="v-label">MAX30102 SpO2</div>
          <div class="v-val" id="vSpo2">--</div>
          <div class="v-sub" id="vSpo2Sub">SENSOR READY</div>
        </div>
        <div class="vital-item">
          <div class="v-label">Pulse Rate</div>
          <div class="v-val" id="vPulseBpm">--</div>
          <div class="v-sub" id="vPiSub">PI: -- %</div>
        </div>
        <div class="vital-item">
          <div class="v-label">Electrode Contact</div>
          <div class="v-val" id="vContact" style="font-size:1.05rem;margin-top:6px;">--</div>
          <div class="v-sub" id="vBufSub">BUFFER: 0</div>
        </div>
      </div>
      <div class="ecg-wrap">
        <canvas id="ecgCanvas" width="800" height="190"></canvas>
        <div class="ecg-time-footer">
          <span>Sweep: 4.0s Continuous Window (125 Hz Filtered)</span>
          <span id="ecgClockLabel">Updated: --:--:--</span>
        </div>
      </div>
    </div>

    <div class="card">
      <div class="card-hdr">
        <span>LFNS Latency Benchmarks vs. Baselines</span>
        <span id="cloudCount">SYNCED: 0</span>
      </div>
      <div class="kpi-row">
        <div class="vital-item">
          <div class="v-label">Mean LFNS Response</div>
          <div class="v-val c-blue" id="kLfns">0.0 ms</div>
          <div class="v-sub" id="kE2e">E2E: 0.0 ms</div>
        </div>
        <div class="vital-item">
          <div class="v-label">Nearest-Node Baseline</div>
          <div class="v-val c-amber" id="kNear">0.0 ms</div>
          <div class="v-sub" id="kRr">RR: 0.0 ms</div>
        </div>
        <div class="vital-item">
          <div class="v-label">Latency Reduction</div>
          <div class="v-val c-green" id="kRed">0.0 %</div>
          <div class="v-sub">vs Nearest-Node</div>
        </div>
        <div class="vital-item">
          <div class="v-label">Requests &amp; Node Lease Cache</div>
          <div class="v-val" id="kTotal">0</div>
          <div class="v-sub" id="kFail">CACHE HITS: 0 | HELD: 0</div>
        </div>
      </div>
    </div>
  </div>

  <div class="nodes-grid" id="nodesGrid"></div>

  <div class="card">
    <div class="card-hdr">
      <span>Gateway Dispatch &amp; Latency Log</span>
      <span>REAL-TIME DISPATCH TRACE</span>
    </div>
    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th>Req ID</th>
            <th>Task</th>
            <th>Selected Fog</th>
            <th>T_dev</th>
            <th>T_net</th>
            <th>T_queue</th>
            <th>T_proc</th>
            <th>LFNS</th>
            <th>Nearest</th>
            <th>Reduction</th>
            <th>Clinical Output</th>
          </tr>
        </thead>
        <tbody id="reqTableBody"></tbody>
      </table>
    </div>
  </div>

<script>
const canvas = document.getElementById('ecgCanvas');
const ctx = canvas.getContext('2d');

// Continuous 60 FPS ECG Strip Engine:
// 4.0 seconds display @ 125 Hz = 500 samples visible on screen.
const DISPLAY_SAMPLES = 500;
const DISPLAY_SECONDS = 4.0;
let displayWave = new Array(DISPLAY_SAMPLES).fill(2048);
let pendingQueue = [];
let lastIngestedReqId = null;
let lastFrameTime = performance.now();
let sampleAccumulator = 0.0;

// Smooth EMA vertical scale trackers (prevents abrupt vertical jumping)
let smoothMinV = 1900.0;
let smoothMaxV = 2200.0;

function enqueuePacketWaveform(reqId, sampleWindow) {
  if (!reqId || reqId === lastIngestedReqId) {
    return; // Deduplicate: never append the same packet twice!
  }
  lastIngestedReqId = reqId;
  if (!Array.isArray(sampleWindow) || sampleWindow.length === 0) {
    return;
  }
  for (let i = 0; i < sampleWindow.length; i++) {
    pendingQueue.push(Number(sampleWindow[i]) || 2048);
  }
  // Cap backlog if browser tab was backgrounded so trace catches up cleanly
  if (pendingQueue.length > 250) {
    pendingQueue = pendingQueue.slice(-125);
  }
  const now = new Date();
  document.getElementById('ecgClockLabel').textContent =
    'Live Time: ' + now.toLocaleTimeString([], {hour12: false}) + '.' + String(Math.floor(now.getMilliseconds() / 100));
}

function renderContinuousECG(nowTs) {
  const dtSec = Math.min(0.1, Math.max(0.0, (nowTs - lastFrameTime) / 1000.0));
  lastFrameTime = nowTs;

  // Drain pendingQueue smoothly at ~125 samples/sec (adaptive slightly if queue builds up)
  if (pendingQueue.length > 0) {
    let drainRate = 125.0;
    if (pendingQueue.length > 95) drainRate = 165.0;
    else if (pendingQueue.length > 65) drainRate = 138.0;
    else if (pendingQueue.length < 20) drainRate = 112.0;

    sampleAccumulator += dtSec * drainRate;
    const pullCount = Math.min(pendingQueue.length, Math.floor(sampleAccumulator));
    if (pullCount > 0) {
      sampleAccumulator -= pullCount;
      const chunk = pendingQueue.splice(0, pullCount);
      displayWave = displayWave.concat(chunk).slice(-DISPLAY_SAMPLES);
    }
  }

  const W = canvas.width;
  const padBottom = 26; // Reserved strip at bottom for time axis ticks & labels
  const plotH = canvas.height - padBottom;

  // 1. Clean white background
  ctx.fillStyle = '#ffffff';
  ctx.fillRect(0, 0, W, canvas.height);

  // 2. Medical ECG grid (minor & major divisions)
  ctx.strokeStyle = '#f1f5f9';
  ctx.lineWidth = 1;
  for (let y = 20; y < plotH; y += 20) {
    ctx.beginPath(); ctx.moveTo(0, y); ctx.lineTo(W, y); ctx.stroke();
  }
  const minorStepX = W / 20; // 0.2s minor grid
  for (let i = 1; i < 20; i++) {
    const gx = Math.round(i * minorStepX) + 0.5;
    ctx.strokeStyle = (i % 5 === 0) ? '#e2e8f0' : '#f1f5f9';
    ctx.beginPath(); ctx.moveTo(gx, 0); ctx.lineTo(gx, plotH); ctx.stroke();
  }

  // Axis separator line
  ctx.strokeStyle = '#cbd5e1';
  ctx.lineWidth = 1;
  ctx.beginPath();
  ctx.moveTo(0, plotH);
  ctx.lineTo(W, plotH);
  ctx.stroke();

  // 3. Time Axis Ticks & Labels below ECG (-4.0s .. 0.0s Now)
  ctx.fillStyle = '#4b5563';
  ctx.font = '600 11px ui-monospace, SFMono-Regular, Menlo, Consolas, monospace';
  const majorTicks = [
    {frac: 0.00, label: '-4.0s', align: 'left'},
    {frac: 0.25, label: '-3.0s', align: 'center'},
    {frac: 0.50, label: '-2.0s', align: 'center'},
    {frac: 0.75, label: '-1.0s', align: 'center'},
    {frac: 1.00, label: '0.0s (Now)', align: 'right'}
  ];
  for (const t of majorTicks) {
    const tx = t.frac * W;
    ctx.strokeStyle = '#94a3b8';
    ctx.beginPath();
    ctx.moveTo(Math.min(W - 1, Math.max(1, tx)), plotH);
    ctx.lineTo(Math.min(W - 1, Math.max(1, tx)), plotH + 5);
    ctx.stroke();

    ctx.textAlign = t.align;
    const labelX = t.align === 'left' ? 4 : (t.align === 'right' ? W - 4 : tx);
    ctx.fillText(t.label, labelX, plotH + 18);
  }

  // 4. Smooth vertical auto-ranging (prevents sudden vertical frame jumps)
  let rawMin = Infinity, rawMax = -Infinity;
  for (let i = 0; i < displayWave.length; i++) {
    const v = displayWave[i];
    if (v < rawMin) rawMin = v;
    if (v > rawMax) rawMax = v;
  }
  if (rawMax - rawMin < 140) {
    const mid = 0.5 * (rawMax + rawMin);
    rawMin = mid - 120;
    rawMax = mid + 120;
  }
  smoothMinV = 0.88 * smoothMinV + 0.12 * rawMin;
  smoothMaxV = 0.88 * smoothMaxV + 0.12 * rawMax;
  const span = Math.max(120.0, smoothMaxV - smoothMinV);

  // 5. Continuous Catmull-Rom / Quadratic midpoint smoothed green ECG curve
  ctx.strokeStyle = '#16a34a';
  ctx.lineWidth = 2.1;
  ctx.lineJoin = 'round';
  ctx.lineCap = 'round';
  ctx.beginPath();

  const ptsX = new Array(DISPLAY_SAMPLES);
  const ptsY = new Array(DISPLAY_SAMPLES);
  for (let i = 0; i < DISPLAY_SAMPLES; i++) {
    ptsX[i] = (i / (DISPLAY_SAMPLES - 1)) * W;
    const norm = Math.max(0.0, Math.min(1.0, (displayWave[i] - smoothMinV) / span));
    ptsY[i] = (plotH - 12) - norm * (plotH - 24);
  }

  ctx.moveTo(ptsX[0], ptsY[0]);
  for (let i = 1; i < DISPLAY_SAMPLES - 1; i++) {
    const midX = 0.5 * (ptsX[i] + ptsX[i + 1]);
    const midY = 0.5 * (ptsY[i] + ptsY[i + 1]);
    ctx.quadraticCurveTo(ptsX[i], ptsY[i], midX, midY);
  }
  ctx.lineTo(ptsX[DISPLAY_SAMPLES - 1], ptsY[DISPLAY_SAMPLES - 1]);
  ctx.stroke();

  requestAnimationFrame(renderContinuousECG);
}

async function setScenario(sc) {
  await fetch('/api/v1/scenario', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({scenario: sc})
  });
  refreshState();
}

async function injectBurst() {
  await fetch('/api/v1/scenario', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({action: 'burst'})
  });
  refreshState();
}

async function sendMockPacket() {
  await fetch('/api/v1/scenario', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({action: 'mock_packet'})
  });
  refreshState();
}

const dfHostEl = document.getElementById('dfHost');
const dfPortEl = document.getElementById('dfPort');
const dfMsgEl = document.getElementById('dfMsg');
let dfDirty = false;
dfHostEl.addEventListener('input', () => { dfDirty = true; });
dfPortEl.addEventListener('input', () => { dfDirty = true; });

async function saveDoctorFrontend() {
  const host = dfHostEl.value.trim();
  const port = Number(dfPortEl.value);
  dfMsgEl.textContent = '';
  dfMsgEl.style.color = 'var(--muted)';
  if (!host) {
    dfMsgEl.textContent = 'Enter the doctor frontend IP address.';
    dfMsgEl.style.color = 'var(--accent-amber)';
    return;
  }
  if (!Number.isInteger(port) || port < 1 || port > 65535) {
    dfMsgEl.textContent = 'Enter a port from 1 to 65535.';
    dfMsgEl.style.color = 'var(--accent-amber)';
    return;
  }
  try {
    const res = await fetch('/api/v1/doctor-frontend', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({enabled: true, host, port})
    });
    const data = await res.json();
    if (!res.ok) {
      dfMsgEl.textContent = data.error || 'Could not save the address.';
      dfMsgEl.style.color = 'var(--accent-amber)';
      return;
    }
    dfDirty = false;
    dfMsgEl.textContent = `Active: mirroring to ${data.endpoint}`;
    dfMsgEl.style.color = 'var(--accent-green)';
    refreshState();
  } catch (e) {
    dfMsgEl.textContent = 'Could not reach the gateway.';
    dfMsgEl.style.color = 'var(--accent-red)';
  }
}

async function disableDoctorFrontend() {
  dfMsgEl.textContent = '';
  try {
    const res = await fetch('/api/v1/doctor-frontend', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({enabled: false})
    });
    const data = await res.json();
    if (!res.ok) {
      dfMsgEl.textContent = data.error || 'Could not disable the link.';
      dfMsgEl.style.color = 'var(--accent-amber)';
      return;
    }
    dfDirty = false;
    dfMsgEl.textContent = 'Link disabled. Posting to gateway only.';
    dfMsgEl.style.color = 'var(--muted)';
    refreshState();
  } catch (e) {
    dfMsgEl.textContent = 'Could not reach the gateway.';
    dfMsgEl.style.color = 'var(--accent-red)';
  }
}

async function refreshState() {
  try {
    const res = await fetch('/api/v1/state');
    const st = await res.json();

    const df = st.doctor_frontend || {};
    const dfStatusEl = document.getElementById('dfStatus');
    if (df.enabled) {
      dfStatusEl.textContent = `ACTIVE -> ${df.endpoint}`;
      dfStatusEl.className = 'c-green';
    } else {
      dfStatusEl.textContent = 'DISABLED';
      dfStatusEl.className = '';
    }
    if (!dfDirty) {
      if (document.activeElement !== dfHostEl) dfHostEl.value = df.host || '';
      if (document.activeElement !== dfPortEl) dfPortEl.value = df.port || 3000;
    }

    document.querySelectorAll('[id^="sc_"]').forEach(b => b.classList.remove('active-sc'));
    const activeBtn = document.getElementById('sc_' + st.active_scenario);
    if (activeBtn) activeBtn.classList.add('active-sc');

    const badge = document.getElementById('espBadge');
    if (st.esp32.online) {
      badge.className = 'status-badge live';
      badge.textContent = `ESP32-S3 ONLINE (${st.esp32.device_id} | ${st.esp32.last_seen_seconds_ago}s ago)`;
    } else {
      badge.className = 'status-badge';
      badge.textContent = st.esp32.last_seen_seconds_ago !== null
        ? `ESP32-S3 IDLE (${st.esp32.last_seen_seconds_ago}s ago)`
        : 'WAITING FOR ESP32-S3...';
    }

    const m = st.esp32.measurements || {};
    const an = st.esp32.latest_analysis || {};

    const ecgEl = document.getElementById('vEcgBpm');
    if (m.leads_off_detected) {
      ecgEl.textContent = 'LEADS OFF';
      ecgEl.className = 'v-val c-red';
    } else if ((m.instant_bpm || 0) <= 0.5) {
      ecgEl.textContent = '0 BPM';
      ecgEl.className = 'v-val c-amber';
    } else {
      ecgEl.textContent = `${(m.instant_bpm || 0).toFixed(0)} BPM`;
      ecgEl.className = 'v-val c-green';
    }
    document.getElementById('vEcgSub').textContent = `RR: ${(m.ecg_rr_interval_ms || 0).toFixed(0)}ms | ADC: ${m.ecg_raw_adc ?? '--'}`;

    const spo2El = document.getElementById('vSpo2');
    if (m.finger_detected) {
      spo2El.textContent = `${(m.spo2_percent || 0).toFixed(1)}%`;
      spo2El.className = 'v-val c-blue';
    } else {
      spo2El.textContent = 'NO FINGER';
      spo2El.className = 'v-val c-amber';
    }
    document.getElementById('vSpo2Sub').textContent = an.spo2_status || (m.max30102_online ? 'READY' : 'OFFLINE');

    document.getElementById('vPulseBpm').textContent = m.finger_detected ? `${(m.pulse_bpm || 0).toFixed(0)} BPM` : '--';
    document.getElementById('vPiSub').textContent = `PI: ${(m.perfusion_index || 0).toFixed(2)}% | IR: ${m.ir_raw ?? '--'}`;

    const contactEl = document.getElementById('vContact');
    contactEl.textContent = `${m.leads_off_detected ? 'ECG: OFF' : 'ECG: OK'} / ${m.finger_detected ? 'PPG: OK' : 'PPG: OFF'}`;
    contactEl.className = (m.leads_off_detected && !m.finger_detected) ? 'v-val c-red' : (m.leads_off_detected ? 'v-val c-amber' : 'v-val c-green');

    document.getElementById('vBufSub').textContent = `BUFFER: ${st.esp32.buffered_count || 0}`;
    document.getElementById('clinicalBanner').textContent = an.rhythm_classification ? `${an.rhythm_classification} (SQI ${an.signal_quality_index})` : 'READY';

    // Deduplicated continuous waveform ingestion
    enqueuePacketWaveform(st.esp32.latest_request_id, m.ecg_sample_window);

    const k = st.metrics;
    document.getElementById('kLfns').textContent = `${k.mean_lfns_resp_ms.toFixed(1)} ms`;
    document.getElementById('kE2e').textContent = `E2E: ${k.mean_e2e_ms.toFixed(1)} ms`;
    document.getElementById('kNear').textContent = `${k.mean_nearest_resp_ms.toFixed(1)} ms`;
    document.getElementById('kRr').textContent = `RR: ${k.mean_rr_resp_ms.toFixed(1)} ms`;
    document.getElementById('kRed').textContent = `${k.overall_reduction_vs_nearest_pct.toFixed(1)} %`;
    document.getElementById('kTotal').textContent = `${k.completed_requests}`;
    document.getElementById('kFail').textContent = `CACHE HITS: ${k.cache_hits || 0} | HELD: ${k.failed_requests}`;
    document.getElementById('cloudCount').textContent = `SYNCED: ${k.cloud_synced_count}`;

    document.getElementById('nodesGrid').innerHTML = st.nodes.map(n => `
      <div class="node-box ${n.status !== 'CONNECTED' ? 'down' : ''}">
        <div class="node-top">
          <span>${n.node_id}: ${n.name}</span>
          <span style="color:${n.status === 'CONNECTED' ? '#15803d' : '#b91c1c'}; font-weight:700;">[${n.status}]</span>
        </div>
        <div class="node-line"><span>RTT</span><span>${n.rtt_ms} ms</span></div>
        <div class="node-line"><span>Queue</span><span>${n.queue_ms} ms</span></div>
        <div class="node-line"><span>Proc</span><span>${n.proc_ecg_ms} ms</span></div>
        <div class="node-line"><span>Est Total</span><span>${n.est_resp_ms !== null ? n.est_resp_ms + ' ms' : '--'}</span></div>
        <div class="node-line"><span>Handled</span><span>${n.dispatched_count}</span></div>
      </div>
    `).join('');

    document.getElementById('reqTableBody').innerHTML = st.recent_requests.map(r => {
      const lb = r.latency_breakdown_ms;
      const ar = r.analysis_results;
      const redVal = lb.reduction_vs_nearest_pct;
      const redClass = redVal > 0 ? 'c-green' : (redVal < 0 ? 'c-red' : '');
      const redStr = (redVal >= 0 ? '+' : '') + redVal.toFixed(1) + '%';
      const cacheBadge = r.cache_hit ? '<span class="cache-tag">LEASE</span>' : '';
      return `<tr>
        <td>${r.request_id}</td>
        <td>${r.task_type}</td>
        <td style="font-weight:700; color:var(--accent-blue);">${r.processed_by_node}${cacheBadge}</td>
        <td>${lb.t_device}ms</td>
        <td>${lb.t_network}ms</td>
        <td>${lb.t_queue}ms</td>
        <td>${lb.t_processing}ms</td>
        <td class="mono-bold">${lb.t_total_response}ms</td>
        <td>${lb.nearest_response_ms}ms</td>
        <td class="${redClass}" style="font-weight:600;">${redStr}</td>
        <td>${ar.rhythm_classification} (SpO2 ${ar.spo2_percent}%)</td>
      </tr>`;
    }).join('');
  } catch (e) {}
}

requestAnimationFrame(renderContinuousECG);
refreshState();
setInterval(refreshState, 250);
</script>
</body>
</html>
"""


def get_local_lan_ips() -> List[str]:
    """Detects local IPv4 addresses so the user knows what to put in ESP32 firmware."""
    ips: List[str] = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            primary = s.getsockname()[0]
            if primary and not primary.startswith("127."):
                ips.append(primary)
    except OSError:
        pass

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except OSError:
        pass

    return ips or ["127.0.0.1"]


def build_synthetic_esp32_packet(seq: int, ecg_sim: MockAD8232ECG, ppg_sim: MockMAX30102) -> Dict[str, Any]:
    """Generates a realistic ESP32-S3 packet (AD8232 + MAX30102) for dry-run testing."""
    # Generate 125 raw samples (500 ms @ 250 Hz) and decimate by 2 -> 63 samples @ 125 Hz (exact 500 ms window)
    ecg = ecg_sim.generate_window(126)
    ppg = ppg_sim.read()
    # Scale 10-bit mock samples (0..1023) to 12-bit ESP32-S3 ADC scale (0..4095), decimated 2x
    wave_12bit = [min(4095, s * 4) for s in ecg["samples"][::2]][:63]
    task_cycle = ["ECG_ANALYSIS", "PULSE_SPO2_PROCESS", "VITALS_FUSION"][seq % 3]
    compute_units = 30.0 if task_cycle == "PULSE_SPO2_PROCESS" else (60.0 if task_cycle == "VITALS_FUSION" else 50.0)

    return {
        "request_id": f"SIM-{seq:04d}",
        "device_id": "ESP32S3-SIMULATOR",
        "patient_id": "PATIENT-8812",
        "timestamp_ms": int(time.time() * 1000) % 10000000,
        "task_type": task_cycle,
        "t_device_ms": 5.4,
        "buffered_count": 0,
        "measurements": {
            "ecg_raw_adc": wave_12bit[-1],
            "ecg_rr_interval_ms": ecg["rr_interval_ms"],
            "instant_bpm": ecg["estimated_instant_bpm"],
            "r_peak_detected": ecg["r_peak_detected"],
            "leads_off_detected": False,
            "max30102_online": True,
            "finger_detected": True,
            "ir_raw": 84500,
            "pulse_bpm": ppg["pulse_bpm"],
            "spo2_percent": ppg["spo2_percent"],
            "perfusion_index": ppg["perfusion_index"],
            "ecg_sample_window": wave_12bit,
        },
        "qos_requirements": {
            "max_acceptable_delay_ms": 200,
            "required_memory_mb": 32,
            "compute_units": compute_units,
        },
    }


class GatewayHTTPHandler(BaseHTTPRequestHandler):
    runtime: LiveFogClusterRuntime = None  # type: ignore
    mock_seq: int = 0
    ecg_sim = MockAD8232ECG()
    ppg_sim = MockMAX30102()

    def log_message(self, fmt: str, *args: Any) -> None:
        # Suppress noisy GET /api/v1/state polling logs
        return

    def _send_json(self, status_code: int, data: Dict[str, Any]) -> None:
        raw = json.dumps(data).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        if self.path == "/" or self.path.startswith("/index"):
            html_bytes = DASHBOARD_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html_bytes)))
            self.end_headers()
            self.wfile.write(html_bytes)
            return

        if self.path.startswith("/api/v1/state"):
            snap = self.runtime.get_dashboard_snapshot()
            self._send_json(200, snap)
            return

        self._send_json(404, {"error": "Not found"})

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        raw_body = self.rfile.read(length) if length > 0 else b"{}"
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except json.JSONDecodeError:
            self._send_json(400, {"error": "Invalid JSON payload"})
            return

        if self.path == "/api/v1/telemetry/request":
            code, resp = self.runtime.process_telemetry_request(payload, raw_bytes_len=len(raw_body))
            if code == 200:
                cache_tag = "CACHE-HIT" if resp.get("cache_hit") else "EVAL"
                print(
                    f"[ESP32 -> LFNS | {cache_tag:<9}] {resp['request_id']:<10} | {payload.get('task_type','ECG'):<18} "
                    f"-> {resp['node']} ({resp['node_name']:<16}) | "
                    f"LFNS={resp['t_resp_ms']:>5.1f}ms vs Nearest={resp['nearest_ms']:>5.1f}ms "
                    f"({resp['reduction_pct']:+.1f}%) | {resp['rhythm']}"
                )
            else:
                print(f"[ESP32 -> LFNS] {payload.get('request_id','REQ')} -> 503 UNAVAILABLE (ESP32 will buffer)")
            self._send_json(code, resp)
            return

        if self.path == "/api/v1/nodes/heartbeat":
            res = self.runtime.update_node_heartbeat(payload)
            self._send_json(200, res)
            return

        if self.path == "/api/v1/doctor-frontend":
            enabled_raw = payload.get("enabled", True)
            if isinstance(enabled_raw, bool):
                enabled = enabled_raw
            else:
                enabled = str(enabled_raw).strip().lower() in ("1", "true", "yes", "on")
            if enabled:
                host = payload.get("host", "")
                port = payload.get("port", 3000)
            else:
                # Keep the last saved address so it is still there when the link is re-enabled
                current = self.runtime.get_doctor_frontend_config()
                host = payload.get("host", current["host"])
                port = payload.get("port", current["port"])
            try:
                view = self.runtime.set_doctor_frontend_config(enabled, host, port)
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            if view["enabled"]:
                print(f"[DOCTOR LINK] Enabled -> ESP32 will also post packets to {view['endpoint']}")
            else:
                print("[DOCTOR LINK] Disabled -> ESP32 will post packets to the gateway only")
            self._send_json(200, {"status": "ok", **view})
            return

        if self.path == "/api/v1/scenario":
            action = payload.get("action")
            if action == "burst":
                res = self.runtime.inject_ward_burst()
                print(f"[SCENARIO] Injected competing ward traffic burst -> F1 queue = {res['f1_queue_ms']} ms")
                self._send_json(200, res)
                return
            if action == "mock_packet":
                GatewayHTTPHandler.mock_seq += 1
                pkt = build_synthetic_esp32_packet(
                    GatewayHTTPHandler.mock_seq, self.ecg_sim, self.ppg_sim
                )
                code, resp = self.runtime.process_telemetry_request(pkt)
                self._send_json(code, resp)
                return

            sc = str(payload.get("scenario", "normal"))
            try:
                res = self.runtime.apply_scenario(sc)
                print(f"[SCENARIO] Switched active fog environment to: '{sc}'")
                self._send_json(200, res)
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
            return

        self._send_json(404, {"error": "Unknown endpoint"})


def run_demo_traffic_loop(runtime: LiveFogClusterRuntime, interval_s: float = 0.50) -> None:
    ecg_sim = MockAD8232ECG()
    ppg_sim = MockMAX30102()
    seq = 0
    while True:
        time.sleep(interval_s)
        # Pause synthetic packets automatically whenever a real ESP32-S3 is transmitting!
        if runtime.latest_esp32_rx_epoch > 0:
            last_dev = (runtime.latest_esp32_packet or {}).get("device_id", "")
            if last_dev != "ESP32S3-SIMULATOR" and (time.time() - runtime.latest_esp32_rx_epoch) < 5.0:
                continue
        seq += 1
        pkt = build_synthetic_esp32_packet(seq, ecg_sim, ppg_sim)
        runtime.process_telemetry_request(pkt)


def main() -> None:
    parser = argparse.ArgumentParser(description="LFNS Local Wi-Fi Gateway & Live Dashboard")
    parser.add_argument("--host", default="0.0.0.0", help="Bind address (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=8080, help="TCP port (default: 8080)")
    parser.add_argument(
        "--simulate-esp32",
        action="store_true",
        help="Generate synthetic ESP32-S3 packets until real ESP32-S3 connects",
    )
    args = parser.parse_args()

    runtime = LiveFogClusterRuntime()
    GatewayHTTPHandler.runtime = runtime

    lan_ips = get_local_lan_ips()
    server = ThreadingHTTPServer((args.host, args.port), GatewayHTTPHandler)

    print("=" * 78)
    print(" LFNS Local Wi-Fi Gateway Server & Real-Time Clinician Dashboard")
    print("=" * 78)
    print(f" 1. Open Live Web Dashboard in Browser : http://localhost:{args.port}/")
    for ip in lan_ips:
        print(f" 2. Paste this URL in ESP32-S3 .ino    : http://{ip}:{args.port}/api/v1/telemetry/request")
    print(f" 3. Async Cloud Storage Archive File   : {runtime.cloud_log_path}")
    print("=" * 78)
    if args.simulate_esp32:
        print(" [INFO] --simulate-esp32 enabled: Streaming mock vitals (auto-pauses when real ESP32 connects)")
        threading.Thread(target=run_demo_traffic_loop, args=(runtime,), daemon=True).start()
    else:
        print(" [READY] Listening for ESP32-S3 HTTP POST packets on port", args.port, "... (Ctrl+C to stop)")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[SHUTDOWN] Stopping Gateway Server.")
        server.server_close()


if __name__ == "__main__":
    main()
