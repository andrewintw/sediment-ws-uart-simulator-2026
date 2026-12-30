"""Hardware-agnostic FastAPI controller & Web simulator.

Real-hardware mapping:
  - This file (controller.py)  -> Raspberry Pi 4 (WebSocket server + rule engine + UART dispatcher)
  - /sender web page           -> Mac Mini (upstream data source)
  - /device web page           -> Nano1 (Relay + DFPlayer) & Nano2 (MOS LED PWM)

Run:
  uvicorn controller:app --host 127.0.0.1 --port 8000 --reload
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, Field


class Payload(BaseModel):
    """上游 WebSocket 傳入的單筆感測／排程資料格式。"""

    date: str
    time: str
    led: float = Field(ge=0.0, le=1.0)  # 正規化亮度值，限制在 0.0 ~ 1.0
    co2: bool


@dataclass
class SystemState:
    """保存目前模擬的硬體狀態與 UART 指令紀錄（供 /device 即時顯示）。"""

    last_payload: dict[str, Any] | None = None
    relay_on: bool = False
    mp3_playing: bool = False
    mp3_track: int = 1
    led_duty: int = 0
    led_mode: str = "MANUAL"
    uart_log: list[str] = field(default_factory=list)

    def log(self, node: str, cmd: str) -> None:
        # 記錄送往 Node1 / Node2 的指令，並限制最多保留 100 筆避免記憶體無限成長
        ts = datetime.now().strftime("%H:%M:%S")
        self.uart_log.append(f"[{ts}] TX -> {node}: {cmd}")
        if len(self.uart_log) > 100:
            self.uart_log = self.uart_log[-100:]

    def snapshot(self) -> dict[str, Any]:
        return asdict(self)


class RuleEngine:
    """Translates normalized JSON payloads into Arduino-compatible UART commands."""

    def __init__(self, state: SystemState) -> None:
        self.state = state
        # 記錄上一次狀態，用來實作 Edge-Triggered（只有變化時才發送指令）
        self._last_pwm: int | None = None
        self._last_relay: bool | None = None
        self._last_play: bool | None = None

    def apply(self, payload: Payload) -> list[str]:
        emitted: list[str] = []
        self.state.last_payload = payload.model_dump()

        # led (0.0~1.0) 線性映射為 PWM duty (0~255)，超過 0.5 觸發 MP3 播放
        pwm = max(0, min(255, round(payload.led * 255)))
        should_play = payload.led > 0.5

        if pwm != self._last_pwm:
            cmd = str(pwm)
            self.state.led_duty = pwm
            self.state.led_mode = "MANUAL"
            self.state.log("Node2", cmd)
            emitted.append(f"Node2: {cmd}")
            self._last_pwm = pwm

        if payload.co2 != self._last_relay:
            cmd = "relay:on" if payload.co2 else "relay:off"
            self.state.relay_on = payload.co2
            self.state.log("Node1", cmd)
            emitted.append(f"Node1: {cmd}")
            self._last_relay = payload.co2

        if should_play != self._last_play:
            cmd = f"player:play {self.state.mp3_track}" if should_play else "player:stop"
            self.state.mp3_playing = should_play
            self.state.log("Node1", cmd)
            emitted.append(f"Node1: {cmd}")
            self._last_play = should_play

        return emitted


app = FastAPI(title="Yaya Yo Controller Simulator")
state = SystemState()
engine = RuleEngine(state)
monitors: set[WebSocket] = set()


async def broadcast_state() -> None:
    """將最新系統狀態推播給所有已開啟的 /device 監控頁面。"""
    if not monitors:
        return
    message = json.dumps(state.snapshot(), ensure_ascii=False)
    dead: list[WebSocket] = []
    for ws in list(monitors):
        try:
            await ws.send_text(message)
        except Exception:
            dead.append(ws)
    for ws in dead:
        monitors.discard(ws)


@app.get("/", response_class=HTMLResponse)
async def index() -> str:
    return """<!doctype html>
<html lang="zh-Hant">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Yaya Yo Simulator</title>
  <style>
    body { font-family: system-ui, sans-serif; max-width: 640px; margin: 48px auto; padding: 0 16px; background: #0f172a; color: #e2e8f0; }
    h1 { font-size: 1.5rem; }
    .cards { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; margin-top: 24px; }
    a.card { display: block; padding: 20px; border-radius: 12px; background: #1e293b; color: #f8fafc; text-decoration: none; border: 1px solid #334155; }
    a.card:hover { border-color: #38bdf8; }
    p { color: #94a3b8; font-size: 0.9rem; margin: 8px 0 0; }
  </style>
</head>
<body>
  <h1>Yaya Yo 海土檔案 — Web 模擬控制台</h1>
  <p>資料流：Sender UI → WebSocket (<code>/ws/input</code>) → Controller → Node1 / Node2</p>
  <div class="cards">
    <a class="card" href="/sender" target="_blank">
      <strong>Sender UI（資料發送端）</strong>
      <p>模擬上游 Mac Mini：設定發送間隔、LED 滑桿 (0–1)、CO2 Toggle</p>
    </a>
    <a class="card" href="/device" target="_blank">
      <strong>Device UI（裝置狀態頁）</strong>
      <p>模擬 Node1 / Node2：Relay、MP3、LED PWM 亮度與 UART 指令 Log</p>
    </a>
  </div>
</body>
</html>"""


@app.get("/api/state")
async def get_state() -> dict[str, Any]:
    return state.snapshot()


@app.websocket("/ws/input")
async def ws_input(ws: WebSocket) -> None:
    """Upstream WebSocket endpoint (Mac Mini -> Raspberry Pi 4)."""
    await ws.accept()
    try:
        while True:
            raw = await ws.receive_text()
            try:
                data = json.loads(raw)
                payload = Payload(**data)
            except Exception as exc:
                await ws.send_text(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
                continue

            emitted = engine.apply(payload)
            await broadcast_state()
            await ws.send_text(json.dumps({"ok": True, "emitted": emitted}, ensure_ascii=False))
    except WebSocketDisconnect:
        pass


@app.websocket("/ws/monitor")
async def ws_monitor(ws: WebSocket) -> None:
    """Browser monitor WebSocket endpoint for the Device UI."""
    await ws.accept()
    monitors.add(ws)
    try:
        await ws.send_text(json.dumps(state.snapshot(), ensure_ascii=False))
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        monitors.discard(ws)


SENDER_HTML = """<!doctype html>
<html lang="zh-Hant">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Sender UI</title>
  <style>
    body { font-family: system-ui, sans-serif; max-width: 560px; margin: 32px auto; padding: 0 16px; background: #0f172a; color: #e2e8f0; }
    .panel { background: #1e293b; border: 1px solid #334155; border-radius: 12px; padding: 16px; margin-bottom: 16px; }
    .row { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
    button { background: #0ea5e9; color: #fff; border: 0; border-radius: 8px; padding: 8px 14px; font-weight: 600; cursor: pointer; }
    button.secondary { background: #475569; }
    button.off { background: #475569; }
    button.on { background: #16a34a; }
    input[type="number"] { width: 80px; padding: 6px; border-radius: 6px; border: 1px solid #475569; background: #0f172a; color: #f8fafc; }
    input[type="range"] { width: 100%; margin: 12px 0; }
    pre { background: #020617; padding: 12px; border-radius: 8px; height: 420px; overflow: auto; resize: vertical; font-size: 0.85rem; margin: 0; }
    .badge { padding: 4px 10px; border-radius: 999px; font-size: 0.8rem; background: #334155; }
  </style>
</head>
<body>
  <div class="row">
    <h2>Sender UI（上游資料模擬）</h2>
    <span id="status" class="badge">連線中...</span>
  </div>

  <div class="panel">
    <div class="row">
      <label>發送間隔 (秒): <input id="interval" type="number" step="0.5" min="0.2" value="2.0" /></label>
      <div>
        <button id="autoBtn" class="secondary">開始自動發送</button>
        <button id="sendBtn">立即送出</button>
      </div>
    </div>
  </div>

  <div class="panel">
    <div class="row">
      <strong>LED 數值 (0.00 ~ 1.00)</strong>
      <span id="ledText">0.02 (PWM: 5/255)</span>
    </div>
    <input id="led" type="range" min="0" max="1" step="0.01" value="0.02" />
  </div>

  <div class="panel">
    <div class="row">
      <strong>CO2 / Relay</strong>
      <button id="co2Btn" class="off" style="min-width: 140px;">CO2: OFF (false)</button>
    </div>
  </div>

  <div class="panel">
    <div style="margin-bottom: 8px;"><strong>已發送 JSON</strong></div>
    <pre id="log"></pre>
  </div>

  <script>
    const wsProto = location.protocol === 'https:' ? 'wss:' : 'ws:';
    const ws = new WebSocket(`${wsProto}//${location.host}/ws/input`);
    const statusEl = document.getElementById('status');
    const ledEl = document.getElementById('led');
    const ledText = document.getElementById('ledText');
    const co2Btn = document.getElementById('co2Btn');
    const intervalEl = document.getElementById('interval');
    const autoBtn = document.getElementById('autoBtn');
    const sendBtn = document.getElementById('sendBtn');
    const logEl = document.getElementById('log');

    let co2 = false;
    let timer = null;

    function addLog(text) {
      logEl.textContent += text + '\\n';
      logEl.scrollTop = logEl.scrollHeight;
    }

    function updateLedLabel() {
      const v = parseFloat(ledEl.value);
      const pwm = Math.round(v * 255);
      ledText.textContent = `${v.toFixed(2)} (PWM: ${pwm}/255)`;
    }

    function buildPayload() {
      const now = new Date();
      const pad = n => String(n).padStart(2, '0');
      return {
        date: `${now.getFullYear()}-${pad(now.getMonth()+1)}-${pad(now.getDate())}`,
        time: `${pad(now.getHours())}:${pad(now.getMinutes())}`,
        led: Number(parseFloat(ledEl.value).toFixed(4)),
        co2,
      };
    }

    function sendOnce() {
      if (ws.readyState !== WebSocket.OPEN) {
        addLog('[WARN] WebSocket 尚未連線');
        return;
      }
      const txt = JSON.stringify(buildPayload());
      ws.send(txt);
      addLog('TX ' + txt);
    }

    ws.onopen = () => { statusEl.textContent = '已連線'; statusEl.style.background = '#15803d'; };
    ws.onclose = () => { statusEl.textContent = '已斷線'; statusEl.style.background = '#b91c1c'; };
    ws.onmessage = (e) => addLog('RX ' + e.data);

    ledEl.addEventListener('input', updateLedLabel);
    co2Btn.addEventListener('click', () => {
      co2 = !co2;
      co2Btn.textContent = co2 ? 'CO2: ON (true)' : 'CO2: OFF (false)';
      co2Btn.className = co2 ? 'on' : 'off';
    });
    sendBtn.addEventListener('click', sendOnce);
    autoBtn.addEventListener('click', () => {
      if (timer) {
        clearInterval(timer);
        timer = null;
        autoBtn.textContent = '開始自動發送';
      } else {
        const sec = Math.max(0.2, parseFloat(intervalEl.value) || 2.0);
        sendOnce();
        timer = setInterval(sendOnce, sec * 1000);
        autoBtn.textContent = '停止自動發送';
      }
    });
    updateLedLabel();
  </script>
</body>
</html>"""


DEVICE_HTML = """<!doctype html>
<html lang="zh-Hant">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Device UI</title>
  <style>
    body { font-family: system-ui, sans-serif; max-width: 640px; margin: 32px auto; padding: 0 16px; background: #0f172a; color: #e2e8f0; }
    .panel { background: #1e293b; border: 1px solid #334155; border-radius: 12px; padding: 16px; margin-bottom: 16px; }
    .row { display: flex; align-items: center; justify-content: space-between; gap: 16px; }
    .pill { padding: 10px 16px; border-radius: 10px; font-weight: 700; text-align: center; flex: 1; }
    .led-row { display: flex; align-items: center; gap: 18px; }
    .bulb { width: 72px; height: 72px; border-radius: 50%; border: 2px solid #64748b; background: #111; transition: background 0.15s, box-shadow 0.15s; flex-shrink: 0; }
    progress { width: 100%; height: 18px; }
    pre { background: #020617; padding: 12px; border-radius: 8px; height: 420px; overflow: auto; resize: vertical; font-size: 0.85rem; margin: 0; }
    .badge { padding: 4px 10px; border-radius: 999px; font-size: 0.8rem; background: #334155; }
  </style>
</head>
<body>
  <div class="row" style="margin-bottom: 12px;">
    <h2>Device UI（Node1 / Node2 模擬狀態）</h2>
    <span id="status" class="badge">連線中...</span>
  </div>

  <div class="panel">
    <div style="margin-bottom: 10px;"><strong>Node1 — Relay &amp; DFPlayer (MP3)</strong></div>
    <div class="row">
      <div id="relay" class="pill" style="background:#475569;">RELAY: OFF</div>
      <div id="mp3" class="pill" style="background:#475569;">MP3: STOPPED</div>
    </div>
  </div>

  <div class="panel">
    <div style="margin-bottom: 10px;"><strong>Node2 — MOS LED PWM</strong></div>
    <div class="led-row">
      <div id="bulb" class="bulb"></div>
      <div style="flex:1;">
        <div id="pwmText" style="font-weight:700; margin-bottom:6px;">PWM Duty: 0 / 255</div>
        <progress id="pwmBar" max="255" value="0"></progress>
        <div id="modeText" style="color:#94a3b8; font-size:0.9rem; margin-top:6px;">Mode: MANUAL</div>
      </div>
    </div>
  </div>

  <div class="panel">
    <div style="margin-bottom: 8px;"><strong>UART 指令紀錄</strong></div>
    <pre id="log"></pre>
  </div>

  <script>
    const wsProto = location.protocol === 'https:' ? 'wss:' : 'ws:';
    const ws = new WebSocket(`${wsProto}//${location.host}/ws/monitor`);
    const statusEl = document.getElementById('status');
    const relayEl = document.getElementById('relay');
    const mp3El = document.getElementById('mp3');
    const bulbEl = document.getElementById('bulb');
    const pwmText = document.getElementById('pwmText');
    const pwmBar = document.getElementById('pwmBar');
    const modeText = document.getElementById('modeText');
    const logEl = document.getElementById('log');

    function render(s) {
      relayEl.textContent = s.relay_on ? 'RELAY: ON' : 'RELAY: OFF';
      relayEl.style.background = s.relay_on ? '#dc2626' : '#475569';

      mp3El.textContent = s.mp3_playing ? `MP3: PLAYING (Track ${s.mp3_track})` : 'MP3: STOPPED';
      mp3El.style.background = s.mp3_playing ? '#2563eb' : '#475569';

      const d = s.led_duty || 0;
      const r = d;
      const g = Math.round(d * 0.78);
      const b = Math.round(d * 0.25);
      bulbEl.style.background = `rgb(${r},${g},${b})`;
      bulbEl.style.boxShadow = d > 10 ? `0 0 ${Math.round(d/8)}px rgb(${r},${g},${b})` : 'none';
      pwmText.textContent = `PWM Duty: ${d} / 255`;
      pwmBar.value = d;
      modeText.textContent = `Mode: ${s.led_mode || 'MANUAL'}`;

      logEl.textContent = (s.uart_log || []).join('\\n');
      logEl.scrollTop = logEl.scrollHeight;
    }

    ws.onopen = () => { statusEl.textContent = '已連線'; statusEl.style.background = '#15803d'; };
    ws.onclose = () => { statusEl.textContent = '已斷線'; statusEl.style.background = '#b91c1c'; };
    ws.onmessage = (e) => render(JSON.parse(e.data));
  </script>
</body>
</html>"""


@app.get("/sender", response_class=HTMLResponse)
async def sender_page() -> str:
    return SENDER_HTML


@app.get("/device", response_class=HTMLResponse)
async def device_page() -> str:
    return DEVICE_HTML


@app.get("/ui", include_in_schema=False)
async def ui_redirect() -> RedirectResponse:
    return RedirectResponse("/")
