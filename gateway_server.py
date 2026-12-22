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
<title>LFNS Remote Health Tracking — Live ESP32-S3 & Fog Gateway</title>
<style>
  :root {
    --bg: #0f172a; --panel: #1e293b; --border: #334155;
    --text: #f1f5f9; --muted: #94a3b8;
    --green: #22c55e; --amber: #f59e0b; --red: #ef4444; --cyan: #38bdf8; --purple: #a855f7;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif; background: var(--bg); color: var(--text); padding: 18px; }
  .header { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 12px; margin-bottom: 16px; border-bottom: 1px solid var(--border); padding-bottom: 12px; }
  .header h1 { font-size: 1.25rem; font-weight: 700; }
  .sub { color: var(--muted); font-size: 0.85rem; margin-top: 2px; }
  .badge { padding: 6px 12px; border-radius: 999px; font-size: 0.8rem; font-weight: 600; display: inline-flex; align-items: center; gap: 6px; }
  .badge.ok { background: rgba(34,197,94,0.16); color: #4ade80; border: 1px solid rgba(34,197,94,0.4); }
  .badge.wait { background: rgba(245,158,11,0.16); color: #fbbf24; border: 1px solid rgba(245,158,11,0.4); }
  .grid-top { display: grid; grid-template-columns: 1.3fr 1fr; gap: 14px; margin-bottom: 14px; }
  @media (max-width: 980px) { .grid-top { grid-template-columns: 1fr; } }
  .card { background: var(--panel); border: 1px solid var(--border); border-radius: 10px; padding: 14px; }
  .card-title { font-size: 0.82rem; text-transform: uppercase; letter-spacing: 0.05em; color: var(--muted); margin-bottom: 10px; display: flex; justify-content: space-between; }
  .vitals-grid { display: grid; grid-template-columns: repeat(4, 1fr); gap: 10px; margin-bottom: 10px; }
  @media (max-width: 650px) { .vitals-grid { grid-template-columns: repeat(2, 1fr); } }
  .vital-box { background: rgba(15,23,42,0.65); border: 1px solid var(--border); border-radius: 8px; padding: 10px; }
  .vital-label { font-size: 0.75rem; color: var(--muted); }
  .vital-val { font-size: 1.45rem; font-weight: 700; margin-top: 3px; }
  .vital-sub { font-size: 0.73rem; color: var(--muted); margin-top: 3px; }
  canvas { width: 100%; height: 115px; background: #090e1a; border: 1px solid var(--border); border-radius: 8px; display: block; }
  .kpi-grid { display: grid; grid-template-columns: repeat(2, 1fr); gap: 10px; }
  .controls { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 14px; align-items: center; }
  button { background: #2563eb; color: white; border: none; padding: 7px 12px; border-radius: 6px; font-size: 0.8rem; font-weight: 600; cursor: pointer; transition: opacity 0.15s; }
  button:hover { opacity: 0.9; }
  button.sec { background: #334155; }
  button.warn { background: #d97706; }
  button.danger { background: #dc2626; }
  button.active-sc { outline: 2px solid #38bdf8; background: #0284c7; }
  .nodes-grid { display: grid; grid-template-columns: repeat(4, 1fr); gap: 12px; margin-bottom: 14px; }
  @media (max-width: 900px) { .nodes-grid { grid-template-columns: repeat(2, 1fr); } }
  .node-card { background: var(--panel); border: 1px solid var(--border); border-radius: 10px; padding: 12px; }
  .node-card.down { opacity: 0.55; border-color: var(--red); }
  .node-hdr { display: flex; justify-content: space-between; font-weight: 700; font-size: 0.92rem; margin-bottom: 6px; }
  .node-row { display: flex; justify-content: space-between; font-size: 0.8rem; color: var(--muted); margin-top: 3px; }
  .node-row span:last-child { color: var(--text); font-weight: 600; }
  table { width: 100%; border-collapse: collapse; font-size: 0.8rem; }
  th, td { text-align: left; padding: 7px 8px; border-bottom: 1px solid var(--border); }
  th { color: var(--muted); font-weight: 600; font-size: 0.74rem; text-transform: uppercase; }
  .pill { padding: 2px 7px; border-radius: 4px; font-weight: 600; font-size: 0.73rem; background: rgba(56,189,248,0.16); color: #38bdf8; }
  .pos { color: #4ade80; font-weight: 700; }
  .df-form { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  .df-form label { font-size: 0.78rem; color: var(--muted); font-weight: 600; }
  .df-form input { background: #0f172a; color: var(--text); border: 1px solid var(--border); border-radius: 6px; padding: 7px 10px; font-size: 0.8rem; outline: none; }
  .df-form input:focus { border-color: var(--cyan); }
  #dfHost { width: 190px; } #dfPort { width: 92px; }
  code { background: #0f172a; padding: 1px 5px; border-radius: 4px; font-size: 0.75rem; color: var(--cyan); }
</style>
</head>
<body>
  <div class="header">
    <div>
      <h1>Latency-Aware Fog Node Selection (LFNS) — Live Gateway & Clinician Dashboard</h1>
      <div class="sub">Edge: Single ESP32-S3 (AD8232 ECG on GPIO4/5/6 + MAX30102 SpO2/Pulse on GPIO8/9/10)</div>
    </div>
    <div id="espBadge" class="badge wait">Waiting for ESP32-S3...</div>
  </div>

  <div class="controls">
    <span style="font-size:0.8rem;color:var(--muted);font-weight:600;">Fog Scenario:</span>
    <button id="sc_normal" class="sec" onclick="setScenario('normal')">1. Normal LAN</button>
    <button id="sc_worked_example" class="sec" onclick="setScenario('worked_example')">2. Worked Example (62.07%)</button>
    <button id="sc_f1_busy" class="sec" onclick="setScenario('f1_busy')">3. F1 Busy Ward</button>
    <button id="sc_f1_slow_wifi" class="sec" onclick="setScenario('f1_slow_wifi')">4. F1 Slow Wi-Fi</button>
    <button id="sc_f1_disconnected" class="warn" onclick="setScenario('f1_disconnected')">5. Disconnect F1</button>
    <button id="sc_all_down" class="danger" onclick="setScenario('all_down')">6. All Fog Down (Test ESP32 Buffer)</button>
    <button onclick="injectBurst()">+ Ward Traffic Burst</button>
    <button class="sec" onclick="sendMockPacket()">+ Send 1 Test Packet</button>
  </div>

  <div class="card" style="margin-bottom: 14px;">
    <div class="card-title">
      <span>Doctor Frontend Link (Direct ESP32 Telemetry)</span>
      <span id="dfStatus" style="color:var(--muted);font-weight:600;text-transform:none;letter-spacing:0;">Disabled</span>
    </div>
    <div class="df-form">
      <label for="dfHost">Doctor Frontend IP</label>
      <input id="dfHost" type="text" placeholder="192.168.1.50" autocomplete="off" spellcheck="false">
      <label for="dfPort">Port</label>
      <input id="dfPort" type="number" min="1" max="65535" placeholder="3000">
      <button onclick="saveDoctorFrontend()">Save &amp; Push to ESP32</button>
      <button class="sec" onclick="disableDoctorFrontend()">Disable</button>
      <span id="dfMsg" class="sub" style="margin-top:0;"></span>
    </div>
    <div class="sub" style="margin-top:8px;">The ESP32 reads this address from each gateway ACK and posts every packet to both the gateway and <code>http://&lt;IP&gt;:&lt;PORT&gt;/api/v1/telemetry/request</code> on the doctor frontend.</div>
  </div>

  <div class="grid-top">
    <div class="card">
      <div class="card-title">
        <span>Live Patient Vitals (ESP32-S3 Hardware Stream)</span>
        <span id="clinicalBanner" style="color:var(--cyan);font-weight:600;">--</span>
      </div>
      <div class="vitals-grid">
        <div class="vital-box">
          <div class="vital-label">AD8232 ECG Rate</div>
          <div class="vital-val" id="vEcgBpm" style="color:var(--green);">-- BPM</div>
          <div class="vital-sub" id="vEcgSub">RR: -- ms</div>
        </div>
        <div class="vital-box">
          <div class="vital-label">MAX30102 SpO2</div>
          <div class="vital-val" id="vSpo2" style="color:var(--cyan);">-- %</div>
          <div class="vital-sub" id="vSpo2Sub">Optical Sensor</div>
        </div>
        <div class="vital-box">
          <div class="vital-label">MAX30102 Pulse</div>
          <div class="vital-val" id="vPulseBpm" style="color:var(--purple);">-- BPM</div>
          <div class="vital-sub" id="vPiSub">PI: -- %</div>
        </div>
        <div class="vital-box">
          <div class="vital-label">Sensor Contact</div>
          <div class="vital-val" id="vContact" style="font-size:1.0rem;margin-top:8px;">--</div>
          <div class="vital-sub" id="vBufSub">ESP32 Buffer: 0</div>
        </div>
      </div>
      <canvas id="ecgCanvas" width="680" height="115"></canvas>
    </div>

    <div class="card">
      <div class="card-title">
        <span>LFNS Performance vs. Baselines</span>
        <span id="cloudCount">Cloud Synced: 0</span>
      </div>
      <div class="kpi-grid">
        <div class="vital-box">
          <div class="vital-label">Mean LFNS Response</div>
          <div class="vital-val" id="kLfns" style="color:var(--green);">0.0 ms</div>
          <div class="vital-sub" id="kE2e">Mean E2E: 0.0 ms</div>
        </div>
        <div class="vital-box">
          <div class="vital-label">Nearest-Node Baseline</div>
          <div class="vital-val" id="kNear" style="color:var(--amber);">0.0 ms</div>
          <div class="vital-sub" id="kRr">Round-Robin: 0.0 ms</div>
        </div>
        <div class="vital-box">
          <div class="vital-label">Latency Reduction</div>
          <div class="vital-val" id="kRed" style="color:var(--cyan);">0.0 %</div>
          <div class="vital-sub">vs. Nearest-Node</div>
        </div>
        <div class="vital-box">
          <div class="vital-label">Requests Processed</div>
          <div class="vital-val" id="kTotal">0</div>
          <div class="vital-sub" id="kFail">Failed/Held: 0</div>
        </div>
      </div>
    </div>
  </div>

  <div class="nodes-grid" id="nodesGrid"></div>

  <div class="card">
    <div class="card-title"><span>Live Gateway LFNS Dispatch & Latency Trace</span></div>
    <div style="overflow-x:auto;">
      <table>
        <thead>
          <tr>
            <th>Req ID</th>
            <th>Task Stream</th>
            <th>Selected Fog</th>
            <th>T_dev</th>
            <th>T_net</th>
            <th>T_queue</th>
            <th>T_proc</th>
            <th>LFNS Resp</th>
            <th>Nearest Resp</th>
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
let waveHistory = new Array(192).fill(2048);

function drawWaveform(newWindow) {
  if (Array.isArray(newWindow) && newWindow.length > 0) {
    waveHistory = waveHistory.concat(newWindow).slice(-192);
  }
  ctx.fillStyle = '#090e1a';
  ctx.fillRect(0, 0, canvas.width, canvas.height);

  ctx.strokeStyle = '#1e293b';
  ctx.lineWidth = 1;
  for (let y = 25; y < canvas.height; y += 25) {
    ctx.beginPath(); ctx.moveTo(0, y); ctx.lineTo(canvas.width, y); ctx.stroke();
  }

  let minV = Math.min(...waveHistory), maxV = Math.max(...waveHistory);
  if (maxV - minV < 120) { minV = 1900; maxV = 2200; }

  ctx.strokeStyle = '#22c55e';
  ctx.lineWidth = 2;
  ctx.beginPath();
  for (let i = 0; i < waveHistory.length; i++) {
    const x = (i / (waveHistory.length - 1)) * canvas.width;
    const norm = (waveHistory[i] - minV) / (maxV - minV);
    const y = canvas.height - 12 - norm * (canvas.height - 24);
    if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
  }
  ctx.stroke();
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
    dfMsgEl.style.color = 'var(--amber)';
    return;
  }
  if (!Number.isInteger(port) || port < 1 || port > 65535) {
    dfMsgEl.textContent = 'Enter a port from 1 to 65535.';
    dfMsgEl.style.color = 'var(--amber)';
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
      dfMsgEl.style.color = 'var(--amber)';
      return;
    }
    dfDirty = false;
    dfMsgEl.textContent = `Link active. ESP32 will push to ${data.endpoint} on its next packet.`;
    dfMsgEl.style.color = '#4ade80';
    refreshState();
  } catch (e) {
    dfMsgEl.textContent = 'Could not reach the gateway.';
    dfMsgEl.style.color = 'var(--amber)';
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
      dfMsgEl.style.color = 'var(--amber)';
      return;
    }
    dfDirty = false;
    dfMsgEl.textContent = 'Link disabled. ESP32 will post to the gateway only.';
    dfMsgEl.style.color = 'var(--muted)';
    refreshState();
  } catch (e) {
    dfMsgEl.textContent = 'Could not reach the gateway.';
    dfMsgEl.style.color = 'var(--amber)';
  }
}

async function refreshState() {
  try {
    const res = await fetch('/api/v1/state');
    const st = await res.json();

    const df = st.doctor_frontend || {};
    const dfStatusEl = document.getElementById('dfStatus');
    if (df.enabled) {
      dfStatusEl.textContent = `ESP32 -> ${df.endpoint}`;
      dfStatusEl.style.color = '#4ade80';
    } else {
      dfStatusEl.textContent = 'Disabled';
      dfStatusEl.style.color = 'var(--muted)';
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
      badge.className = 'badge ok';
      badge.textContent = `ESP32-S3 LIVE (${st.esp32.device_id} • ${st.esp32.last_seen_seconds_ago}s ago)`;
    } else {
      badge.className = 'badge wait';
      badge.textContent = st.esp32.last_seen_seconds_ago !== null
        ? `ESP32-S3 Idle (${st.esp32.last_seen_seconds_ago}s ago)`
        : 'Waiting for ESP32-S3 Wi-Fi POST...';
    }

    const m = st.esp32.measurements || {};
    const an = st.esp32.latest_analysis || {};
    document.getElementById('vEcgBpm').textContent = m.leads_off_detected ? 'LEADS OFF' : `${(m.instant_bpm || 0).toFixed(1)} BPM`;
    document.getElementById('vEcgSub').textContent = `RR: ${(m.ecg_rr_interval_ms || 0).toFixed(0)} ms | ADC: ${m.ecg_raw_adc ?? '--'}`;
    document.getElementById('vSpo2').textContent = m.finger_detected ? `${(m.spo2_percent || 0).toFixed(1)} %` : 'NO FINGER';
    document.getElementById('vSpo2Sub').textContent = an.spo2_status || (m.max30102_online ? 'MAX30102 Ready' : 'I2C Check');
    document.getElementById('vPulseBpm').textContent = m.finger_detected ? `${(m.pulse_bpm || 0).toFixed(1)} BPM` : '-- BPM';
    document.getElementById('vPiSub').textContent = `PI: ${(m.perfusion_index || 0).toFixed(2)}% | IR: ${m.ir_raw ?? '--'}`;
    document.getElementById('vContact').textContent = `${m.leads_off_detected ? 'ECG: Off' : 'ECG: OK'} / ${m.finger_detected ? 'PPG: OK' : 'PPG: Off'}`;
    document.getElementById('vBufSub').textContent = `ESP32 Ring Buffer: ${st.esp32.buffered_count || 0}`;
    document.getElementById('clinicalBanner').textContent = an.rhythm_classification ? `${an.rhythm_classification} (SQI ${an.signal_quality_index})` : 'Ready';

    drawWaveform(m.ecg_sample_window);

    const k = st.metrics;
    document.getElementById('kLfns').textContent = `${k.mean_lfns_resp_ms.toFixed(1)} ms`;
    document.getElementById('kE2e').textContent = `Mean E2E: ${k.mean_e2e_ms.toFixed(1)} ms`;
    document.getElementById('kNear').textContent = `${k.mean_nearest_resp_ms.toFixed(1)} ms`;
    document.getElementById('kRr').textContent = `Round-Robin: ${k.mean_rr_resp_ms.toFixed(1)} ms`;
    document.getElementById('kRed').textContent = `${k.overall_reduction_vs_nearest_pct.toFixed(1)} %`;
    document.getElementById('kTotal').textContent = `${k.completed_requests}`;
    document.getElementById('kFail').textContent = `Unavailable/Buffered: ${k.failed_requests}`;
    document.getElementById('cloudCount').textContent = `Cloud Synced: ${k.cloud_synced_count}`;

    document.getElementById('nodesGrid').innerHTML = st.nodes.map(n => `
      <div class="node-card ${n.status !== 'CONNECTED' ? 'down' : ''}">
        <div class="node-hdr">
          <span>${n.node_id}: ${n.name}</span>
          <span style="color:${n.status === 'CONNECTED' ? '#4ade80' : '#ef4444'}">${n.status}</span>
        </div>
        <div class="node-row"><span>Network RTT</span><span>${n.rtt_ms} ms</span></div>
        <div class="node-row"><span>Queue Backlog</span><span>${n.queue_ms} ms</span></div>
        <div class="node-row"><span>ECG Proc Time</span><span>${n.proc_ecg_ms} ms</span></div>
        <div class="node-row"><span>Est. Response</span><span>${n.est_resp_ms !== null ? n.est_resp_ms + ' ms' : 'OFFLINE'}</span></div>
        <div class="node-row"><span>Tasks Handled</span><span>${n.dispatched_count}</span></div>
      </div>
    `).join('');

    document.getElementById('reqTableBody').innerHTML = st.recent_requests.map(r => {
      const lb = r.latency_breakdown_ms;
      const ar = r.analysis_results;
      return `<tr>
        <td>${r.request_id}</td>
        <td>${r.task_type}</td>
        <td><span class="pill">${r.processed_by_node} (${r.processed_by_name})</span></td>
        <td>${lb.t_device} ms</td>
        <td>${lb.t_network} ms</td>
        <td>${lb.t_queue} ms</td>
        <td>${lb.t_processing} ms</td>
        <td><b>${lb.t_total_response} ms</b></td>
        <td>${lb.nearest_response_ms} ms (${r.nearest_baseline_node})</td>
        <td class="pos">${lb.reduction_vs_nearest_pct >= 0 ? '-' : '+'}${Math.abs(lb.reduction_vs_nearest_pct).toFixed(1)}%</td>
        <td>${ar.rhythm_classification} | SpO2: ${ar.spo2_percent}%</td>
      </tr>`;
    }).join('');
  } catch (e) {}
}

drawWaveform([]);
refreshState();
setInterval(refreshState, 500);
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
    ecg = ecg_sim.generate_window(48)
    ppg = ppg_sim.read()
    # Scale 10-bit mock samples (0..1023) to 12-bit ESP32-S3 ADC scale (0..4095)
    wave_12bit = [min(4095, s * 4) for s in ecg["samples"]]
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
                print(
                    f"[ESP32 -> LFNS] {resp['request_id']:<10} | {payload.get('task_type','ECG'):<18} "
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


def run_demo_traffic_loop(runtime: LiveFogClusterRuntime, interval_s: float = 0.75) -> None:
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
