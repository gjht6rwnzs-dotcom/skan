import base64
import io
import json
import os
import threading
import time
import webbrowser
from urllib.error import URLError
from urllib.request import urlopen

from flask import Flask, Response, jsonify, render_template_string, request
from PIL import Image

app = Flask(__name__)

# Усі стани зберігаються виключно в оперативній пам'яті (без файлів на диску)
STATE_LOCK = threading.Lock()
APP_STATE = {
    "scans": 0,
    "wins": 0,
    "losses": 0,
    "last_result": None,
    "history": [],
}

TIMEFRAMES = ("3s", "15s", "30s", "60s")
PAIRS = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "BNBUSDT")
CONFIDENCE_THRESHOLDS = (50.0, 60.0, 70.0)


def compute_ema(values: list[float], period: int) -> list[float]:
    if not values:
        return []
    alpha = 2.0 / (period + 1.0)
    out = [values[0]]
    for price in values[1:]:
        out.append(alpha * price + (1.0 - alpha) * out[-1])
    return out


def compute_rsi(values: list[float], period: int = 14) -> float:
    if len(values) < 2:
        return 50.0
    deltas = [values[i] - values[i - 1] for i in range(1, len(values))]
    recent = deltas[-period:]
    gains = [d for d in recent if d > 0]
    losses = [-d for d in recent if d < 0]
    avg_gain = sum(gains) / period
    avg_loss = sum(losses) / period
    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def analyze_price_series(
    prices: list[float],
    timeframe: str,
    min_conf: float,
    source_label: str,
    preview_data_url: str = "",
) -> dict:
    ema5 = compute_ema(prices, 5)
    ema13 = compute_ema(prices, 13)
    rsi_val = compute_rsi(prices, 14)

    bull_score = 0.0
    bear_score = 0.0

    if ema5[-1] >= ema13[-1]:
        bull_score += 35.0
        ema_status = "EMA5 > EMA13 (Вгору)"
    else:
        bear_score += 35.0
        ema_status = "EMA5 < EMA13 (Вниз)"

    lookback = min(5, len(prices) - 1)
    if lookback > 0 and prices[-1] >= prices[-1 - lookback]:
        bull_score += 30.0
        momentum_status = "Імпульс вгору"
    elif lookback > 0:
        bear_score += 30.0
        momentum_status = "Імпульс вниз"
    else:
        bull_score += 15.0
        bear_score += 15.0
        momentum_status = "Нейтральний імпульс"

    if 52.0 <= rsi_val <= 72.0:
        bull_score += 20.0
    elif rsi_val > 72.0:
        bear_score += 18.0
    elif 28.0 <= rsi_val <= 48.0:
        bear_score += 20.0
    elif rsi_val < 28.0:
        bull_score += 18.0
    else:
        bull_score += 10.0
        bear_score += 10.0

    recent_slice = prices[-12:] if len(prices) >= 12 else prices
    up_steps = sum(1 for i in range(1, len(recent_slice)) if recent_slice[i] >= recent_slice[i - 1])
    dn_steps = max(0, (len(recent_slice) - 1) - up_steps)
    total_steps = max(1, up_steps + dn_steps)
    bull_score += (up_steps / total_steps) * 15.0
    bear_score += (dn_steps / total_steps) * 15.0

    total_score = max(1e-9, bull_score + bear_score)
    bull_pct = round((bull_score / total_score) * 100.0, 1)
    bear_pct = round(100.0 - bull_pct, 1)
    confidence = round(max(bull_pct, bear_pct), 1)

    if confidence < min_conf:
        direction = "НЕЙТРАЛЬНО"
        accent = "#FFB300"
    elif bull_pct >= 50.0:
        direction = "ВГОРУ"
        accent = "#00E676"
    else:
        direction = "ВНИЗ"
        accent = "#FF1744"

    last_price = prices[-1]
    prev_price = prices[-2] if len(prices) > 1 else last_price
    delta_pct = ((last_price - prev_price) / max(1e-9, abs(prev_price))) * 100.0

    return {
        "direction": direction,
        "accent": accent,
        "confidence": confidence,
        "bull_pct": bull_pct,
        "bear_pct": bear_pct,
        "rsi": round(rsi_val, 1),
        "ema_status": ema_status,
        "momentum_status": momentum_status,
        "timeframe": timeframe,
        "source": source_label,
        "last_price": round(last_price, 4),
        "delta_pct": round(delta_pct, 3),
        "prices": [round(p, 4) for p in prices],
        "ema5": [round(v, 4) for v in ema5],
        "ema13": [round(v, 4) for v in ema13],
        "preview": preview_data_url,
        "timestamp": time.strftime("%H:%M:%S"),
    }


def analyze_uploaded_image(img: Image.Image, filename: str, timeframe: str, min_conf: float) -> dict:
    rgb = img.convert("RGB")
    w, h = rgb.size
    crop = rgb.crop((int(w * 0.45), 0, w, h)).resize((28, 96))
    px = crop.load()

    series: list[float] = []
    cur = 100.0
    for x in range(28):
        net = 0
        for y in range(96):
            r, g, b = px[x, y]
            if g > r + 25 and g > b + 20 and g > 65:
                net += 1
            elif r > g + 25 and r > b + 20 and r > 65:
                net -= 1
        cur += net * 0.05
        series.append(cur)

    thumb = rgb.copy()
    thumb.thumbnail((320, 180))
    buf = io.BytesIO()
    thumb.save(buf, format="JPEG", quality=75)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    preview_url = f"data:image/jpeg;base64,{b64}"

    return analyze_price_series(
        prices=series,
        timeframe=timeframe,
        min_conf=min_conf,
        source_label=f"Скріншот: {filename} ({w}×{h})",
        preview_data_url=preview_url,
    )


def fetch_online_klines(symbol: str) -> list[float]:
    url = f"https://api.binance.com/api/v3/klines?symbol={symbol}&interval=1m&limit=35"
    with urlopen(url, timeout=6) as resp:
        raw = json.loads(resp.read().decode("utf-8"))
    return [float(k[4]) for k in raw]


HTML_PAGE = """<!DOCTYPE html>
<html lang="uk">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Pocket Scanner</title>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; font-family: Arial, sans-serif; }
    body {
      background: #050507;
      color: #F5F5F7;
      min-height: 100vh;
      display: flex;
      flex-direction: column;
      justify-content: space-between;
    }
    .topbar {
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
      padding: 14px 28px;
      background: #08080C;
      border-bottom: 1px solid #171720;
    }
    .stats { font-size: 13px; font-weight: 700; color: #9E9EA8; }
    .controls { display: flex; flex-wrap: wrap; align-items: center; gap: 12px; }
    .control-group { display: flex; align-items: center; gap: 6px; font-size: 12px; color: #8E8E98; font-weight: 700; }
    select {
      background: #121218;
      color: #FFFFFF;
      border: 1px solid #242430;
      border-radius: 6px;
      padding: 6px 10px;
      font-weight: 700;
      cursor: pointer;
    }
    .center-wrap {
      flex: 1;
      display: flex;
      align-items: center;
      justify-content: center;
      padding: 20px;
    }
    .card {
      width: 100%;
      max-width: 1060px;
      background: #0C0C11;
      border: 1px solid #1E1E29;
      border-radius: 16px;
      padding: 28px;
      box-shadow: 0 20px 60px rgba(0, 0, 0, 0.65);
    }
    .card-header {
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
      margin-bottom: 18px;
    }
    .signal-title {
      font-size: 34px;
      font-weight: 800;
      color: #8E8E98;
      letter-spacing: 0.5px;
    }
    .conf-badge {
      background: #161620;
      color: #B0B0BC;
      padding: 8px 14px;
      border-radius: 8px;
      font-size: 13px;
      font-weight: 700;
    }
    .timer-box {
      font-size: 22px;
      font-weight: 800;
      color: #00E676;
    }
    .grid {
      display: grid;
      grid-template-columns: 330px 1fr;
      gap: 22px;
      margin-bottom: 20px;
    }
    @media (max-width: 860px) {
      .grid { grid-template-columns: 1fr; }
    }
    .left-panel {
      background: #111118;
      border: 1px solid #1F1F2B;
      border-radius: 12px;
      padding: 14px;
      display: flex;
      flex-direction: column;
      gap: 10px;
    }
    .preview-box {
      width: 100%;
      height: 145px;
      background: #161620;
      border-radius: 8px;
      display: flex;
      align-items: center;
      justify-content: center;
      overflow: hidden;
      color: #656572;
      font-size: 12px;
      font-weight: 700;
      text-align: center;
      padding: 8px;
    }
    .preview-box img {
      width: 100%;
      height: 100%;
      object-fit: cover;
    }
    .info-line { font-size: 12px; color: #D4D4DE; font-weight: 700; }
    .sub-line { font-size: 12px; color: #8E8E98; line-height: 1.45; }
    .bar-bg {
      width: 100%;
      height: 12px;
      background: #1E1E28;
      border-radius: 6px;
      overflow: hidden;
      display: flex;
    }
    .bar-bull { background: #00E676; height: 100%; width: 50%; transition: width 0.25s; }
    .bar-bear { background: #FF1744; height: 100%; width: 50%; transition: width 0.25s; }
    .chart-panel {
      background: #101017;
      border: 1px solid #1F1F2B;
      border-radius: 12px;
      padding: 12px;
      display: flex;
      flex-direction: column;
    }
    .chart-caption {
      font-size: 11px;
      font-weight: 700;
      color: #8E8E98;
      margin-bottom: 6px;
      display: flex;
      justify-content: space-between;
    }
    canvas {
      width: 100%;
      height: 245px;
      background: #0D0D13;
      border-radius: 8px;
    }
    .actions {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 10px;
      margin-bottom: 14px;
    }
    button {
      border: none;
      border-radius: 8px;
      padding: 12px 18px;
      font-weight: 800;
      font-size: 13px;
      cursor: pointer;
    }
    .btn-primary {
      background: #00C853;
      color: #000000;
      font-size: 15px;
      padding: 13px 24px;
    }
    .btn-primary:hover { background: #00E676; }
    .btn-sec { background: #181822; color: #FFFFFF; }
    .btn-sec:hover { background: #242433; }
    .btn-win { background: #12271C; color: #00E676; }
    .btn-loss { background: #2A1318; color: #FF5252; }
    .btn-clear { background: #181822; color: #A0A0AC; margin-left: auto; }
    .footer-bar {
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 10px;
      font-size: 12px;
      color: #7A7A86;
    }
    .bottom-note {
      text-align: center;
      padding: 10px;
      font-size: 11px;
      color: #4D4D56;
    }
  </style>
</head>
<body>
  <div class="topbar">
    <div class="stats" id="statsText">СКАНУВАНЬ: 0 | СТАТ: 0+/0-</div>
    <div class="controls">
      <div class="control-group">
        <span>ПАРА:</span>
        <select id="pairSelect">
          {% for p in pairs %}<option value="{{ p }}">{{ p }}</option>{% endfor %}
        </select>
      </div>
      <div class="control-group">
        <span>ПОРІГ:</span>
        <select id="confSelect">
          {% for c in confs %}<option value="{{ c }}" {% if c == 60.0 %}selected{% endif %}>{{ c|int }}%</option>{% endfor %}
        </select>
      </div>
      <div class="control-group">
        <span>ЧАС УГОДИ:</span>
        <select id="tfSelect">
          {% for t in tfs %}<option value="{{ t }}" {% if t == "15s" %}selected{% endif %}>{{ t }}</option>{% endfor %}
        </select>
      </div>
    </div>
  </div>

  <div class="center-wrap">
    <div class="card">
      <div class="card-header">
        <div style="display:flex; align-items:center; gap:14px; flex-wrap:wrap;">
          <div class="signal-title" id="signalTitle">ОЧІКУВАННЯ АНАЛІЗУ</div>
          <div class="conf-badge" id="confBadge">ВПЕВНЕНІСТЬ: —</div>
        </div>
        <div class="timer-box" id="timerBox"></div>
      </div>

      <div class="grid">
        <div class="left-panel">
          <div class="preview-box" id="previewBox">НАТИСНІТЬ «З САЙТА» АБО ЗАВАНТАЖТЕ СКРІНШОТ</div>
          <div class="info-line" id="sourceLine">Джерело: —</div>
          <div class="sub-line" id="indLine">EMA: — | RSI: —<br/>Імпульс: —</div>
          <div class="bar-bg">
            <div class="bar-bull" id="bullBar"></div>
            <div class="bar-bear" id="bearBar"></div>
          </div>
        </div>

        <div class="chart-panel">
          <div class="chart-caption">
            <span>ГРАФІК ЦІНИ ТА ІНДИКАТОРІВ (EMA5 / EMA13)</span>
            <span id="chartMeta">Орієнтир напрямку</span>
          </div>
          <canvas id="priceChart" width="660" height="245"></canvas>
        </div>
      </div>

      <div class="actions">
        <button class="btn-primary" onclick="runOnlineScan()">З САЙТА (ОНЛАЙН)</button>
        <button class="btn-sec" onclick="document.getElementById('fileInput').click()">ЗАВАНТАЖИТИ СКРІН</button>
        <input type="file" id="fileInput" accept="image/*" style="display:none" onchange="handleFileUpload(this)" />
        <button class="btn-sec" id="autoBtn" onclick="toggleAuto()">АВТО (6с): ВИМК</button>
        <button class="btn-sec" onclick="copySummary()">КОПІЮВАТИ</button>
        <button class="btn-win" onclick="recordMark('win')">+ ВІРНО</button>
        <button class="btn-loss" onclick="recordMark('loss')">- МІМО</button>
        <button class="btn-clear" onclick="resetAll()">ОЧИСТИТИ</button>
      </div>

      <div class="footer-bar">
        <div id="historyText">Історія сесії порожня</div>
        <div id="statusMsg">Готово до роботи</div>
      </div>
    </div>
  </div>

  <div class="bottom-note">Усі дані живуть лише в оперативній пам'яті (без збереження файлів) • Візуальний аналітичний інструмент</div>

  <script>
    let countdownTimer = null;
    let autoTimer = null;
    let latestSummary = "";

    function getParams() {
      return {
        pair: document.getElementById("pairSelect").value,
        timeframe: document.getElementById("tfSelect").value,
        min_conf: parseFloat(document.getElementById("confSelect").value),
      };
    }

    function startCountdown(tfStr) {
      if (countdownTimer) clearInterval(countdownTimer);
      let secs = parseInt(tfStr.replace("s", ""), 10) || 15;
      const box = document.getElementById("timerBox");
      box.textContent = "⏱ " + secs + "с";
      countdownTimer = setInterval(() => {
        secs -= 1;
        if (secs > 0) {
          box.textContent = "⏱ " + secs + "с";
        } else {
          clearInterval(countdownTimer);
          box.textContent = "ГОТОВО";
        }
      }, 1000);
    }

    function drawChart(data) {
      const canvas = document.getElementById("priceChart");
      const ctx = canvas.getContext("2d");
      const w = canvas.width;
      const h = canvas.height;
      ctx.clearRect(0, 0, w, h);

      const prices = data.prices || [];
      const ema5 = data.ema5 || [];
      const ema13 = data.ema13 || [];
      if (!prices.length) return;

      const allVals = prices.concat(ema5, ema13);
      const minV = Math.min.apply(null, allVals);
      const maxV = Math.max.apply(null, allVals);
      const span = Math.max(1e-9, maxV - minV);

      const padL = 56, padR = 24, padT = 18, padB = 26;
      const plotW = w - padL - padR;
      const plotH = h - padT - padB;

      ctx.strokeStyle = "#1B1B26";
      ctx.lineWidth = 1;
      for (let i = 0; i <= 4; i++) {
        const y = padT + (plotH * i) / 4;
        ctx.beginPath();
        ctx.moveTo(padL, y);
        ctx.lineTo(w - padR, y);
        ctx.stroke();

        const labelVal = (maxV - (span * i) / 4).toFixed(2);
        ctx.fillStyle = "#686876";
        ctx.font = "10px Arial";
        ctx.fillText(labelVal, 6, y + 3);
      }

      function mapPoints(arr) {
        return arr.map((val, idx) => {
          const x = padL + (idx / Math.max(1, arr.length - 1)) * (plotW * 0.78);
          const norm = (val - minV) / span;
          const y = padT + (1 - norm) * plotH;
          return [x, y];
        });
      }

      function strokeSeries(pts, color, width) {
        if (!pts.length) return;
        ctx.strokeStyle = color;
        ctx.lineWidth = width;
        ctx.beginPath();
        pts.forEach(([x, y], i) => {
          if (i === 0) ctx.moveTo(x, y);
          else ctx.lineTo(x, y);
        });
        ctx.stroke();
      }

      const pPts = mapPoints(prices);
      strokeSeries(mapPoints(ema13), "#5C85D6", 2);
      strokeSeries(mapPoints(ema5), "#FFB300", 2);
      strokeSeries(pPts, "#F0F0F8", 2.5);

      const last = pPts[pPts.length - 1];
      const projX = w - padR;
      let deltaY = 0;
      if (data.direction === "ВГОРУ") deltaY = -plotH * 0.22;
      else if (data.direction === "ВНИЗ") deltaY = plotH * 0.22;
      const projY = Math.max(padT + 6, Math.min(h - padB - 4, last[1] + deltaY));

      ctx.save();
      ctx.setLineDash([6, 4]);
      ctx.strokeStyle = data.accent;
      ctx.lineWidth = 3;
      ctx.beginPath();
      ctx.moveTo(last[0], last[1]);
      ctx.lineTo(projX, projY);
      ctx.stroke();
      ctx.restore();

      ctx.fillStyle = data.accent;
      ctx.beginPath();
      ctx.arc(projX, projY, 5, 0, Math.PI * 2);
      ctx.fill();

      ctx.fillStyle = "#8E8E98";
      ctx.font = "11px Arial";
      ctx.fillText("Біла: Ціна • Жовта: EMA5 • Синя: EMA13", padL, h - 8);
    }

    function renderState(payload) {
      const st = payload.state;
      const res = st.last_result;

      const totalMarks = st.wins + st.losses;
      const wr = totalMarks ? ` (${Math.round((st.wins * 100) / totalMarks)}%)` : "";
      document.getElementById("statsText").textContent =
        `СКАНУВАНЬ: ${st.scans}  |  СТАТ: ${st.wins}+/${st.losses}-${wr}`;

      if (st.history && st.history.length) {
        document.getElementById("historyText").textContent =
          "Останні: " + st.history.slice(-5).join("  •  ");
      } else {
        document.getElementById("historyText").textContent = "Історія сесії порожня";
      }

      if (!res) {
        document.getElementById("signalTitle").textContent = "ОЧІКУВАННЯ АНАЛІЗУ";
        document.getElementById("signalTitle").style.color = "#8E8E98";
        document.getElementById("confBadge").textContent = "ВПЕВНЕНІСТЬ: —";
        document.getElementById("sourceLine").textContent = "Джерело: —";
        document.getElementById("indLine").innerHTML = "EMA: — | RSI: —<br/>Імпульс: —";
        document.getElementById("previewBox").innerHTML = "НАТИСНІТЬ «З САЙТА» АБО ЗАВАНТАЖТЕ СКРІНШОТ";
        document.getElementById("bullBar").style.width = "50%";
        document.getElementById("bearBar").style.width = "50%";
        document.getElementById("timerBox").textContent = "";
        const c = document.getElementById("priceChart");
        c.getContext("2d").clearRect(0, 0, c.width, c.height);
        return;
      }

      const titleEl = document.getElementById("signalTitle");
      titleEl.textContent = "КУРС: " + res.direction;
      titleEl.style.color = res.accent;

      const badgeEl = document.getElementById("confBadge");
      badgeEl.textContent = `ВПЕВНЕНІСТЬ: ${res.confidence}%`;
      badgeEl.style.color = res.accent;

      document.getElementById("sourceLine").textContent =
        `${res.source} • Ціна: ${res.last_price}`;
      document.getElementById("indLine").innerHTML =
        `${res.ema_status} | RSI: <b>${res.rsi}</b><br/>` +
        `${res.momentum_status} (${res.bull_pct}% / ${res.bear_pct}%)`;

      document.getElementById("bullBar").style.width = res.bull_pct + "%";
      document.getElementById("bearBar").style.width = res.bear_pct + "%";
      document.getElementById("chartMeta").textContent =
        `${res.direction} • ${res.timeframe} • ${res.timestamp}`;

      const prevEl = document.getElementById("previewBox");
      if (res.preview) {
        prevEl.innerHTML = `<img src="${res.preview}" alt="preview" />`;
      } else {
        prevEl.innerHTML = `<div style="color:${res.accent}">${res.source}<br/>${res.last_price}</div>`;
      }

      latestSummary =
        `Курс: ${res.direction} | Впевненість: ${res.confidence}% | ` +
        `Час: ${res.timeframe} | ${res.ema_status} | RSI: ${res.rsi}`;

      drawChart(res);
      startCountdown(res.timeframe);
    }

    async function runOnlineScan() {
      const p = getParams();
      document.getElementById("statusMsg").textContent = "Завантаження з сайта...";
      const resp = await fetch("/api/scan-online", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(p),
      });
      const data = await resp.json();
      if (!resp.ok) {
        document.getElementById("statusMsg").textContent = "Помилка: " + (data.error || "мережа");
        return;
      }
      document.getElementById("statusMsg").textContent = "Оновлено з сайта";
      renderState(data);
    }

    async function handleFileUpload(input) {
      if (!input.files || !input.files[0]) return;
      const p = getParams();
      const fd = new FormData();
      fd.append("file", input.files[0]);
      fd.append("timeframe", p.timeframe);
      fd.append("min_conf", String(p.min_conf));
      document.getElementById("statusMsg").textContent = "Аналіз скріншота...";
      const resp = await fetch("/api/scan-image", { method: "POST", body: fd });
      const data = await resp.json();
      input.value = "";
      if (!resp.ok) {
        document.getElementById("statusMsg").textContent = "Помилка: " + (data.error || "файл");
        return;
      }
      document.getElementById("statusMsg").textContent = "Скріншот проаналізовано";
      renderState(data);
    }

    async function recordMark(outcome) {
      const resp = await fetch("/api/mark", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ outcome }),
      });
      const data = await resp.json();
      renderState(data);
    }

    async function resetAll() {
      if (autoTimer) {
        clearInterval(autoTimer);
        autoTimer = null;
        document.getElementById("autoBtn").textContent = "АВТО (6с): ВИМК";
      }
      const resp = await fetch("/api/reset", { method: "POST" });
      const data = await resp.json();
      renderState(data);
    }

    function toggleAuto() {
      const btn = document.getElementById("autoBtn");
      if (autoTimer) {
        clearInterval(autoTimer);
        autoTimer = null;
        btn.textContent = "АВТО (6с): ВИМК";
      } else {
        runOnlineScan();
        autoTimer = setInterval(runOnlineScan, 6000);
        btn.textContent = "АВТО (6с): УВІМК";
      }
    }

    function copySummary() {
      if (!latestSummary) return;
      navigator.clipboard.writeText(latestSummary);
      document.getElementById("statusMsg").textContent = "Скопійовано в буфер";
    }

    window.addEventListener("DOMContentLoaded", async () => {
      const resp = await fetch("/api/state");
      const data = await resp.json();
      renderState(data);
    });
  </script>
</body>
</html>
"""


@app.get("/")
def index() -> str:
    return render_template_string(
        HTML_PAGE,
        tfs=TIMEFRAMES,
        pairs=PAIRS,
        confs=CONFIDENCE_THRESHOLDS,
    )


@app.get("/api/state")
def get_state() -> Response:
    with STATE_LOCK:
        return jsonify({"state": APP_STATE})


@app.post("/api/scan-online")
def scan_online() -> tuple[Response, int] | Response:
    body = request.get_json(silent=True) or {}
    pair = str(body.get("pair", "BTCUSDT"))
    timeframe = str(body.get("timeframe", "15s"))
    min_conf = float(body.get("min_conf", 60.0))

    try:
        prices = fetch_online_klines(pair)
    except (URLError, TimeoutError, ValueError, KeyError, json.JSONDecodeError) as exc:
        return jsonify({"error": str(exc)}), 502

    result = analyze_price_series(
        prices=prices,
        timeframe=timeframe,
        min_conf=min_conf,
        source_label=f"Онлайн: {pair} ({len(prices)} барів)",
    )

    with STATE_LOCK:
        APP_STATE["scans"] += 1
        APP_STATE["last_result"] = result
        APP_STATE["history"].append(
            f"{pair} {result['direction']} ({result['confidence']}%, {timeframe})"
        )
        return jsonify({"state": APP_STATE})


@app.post("/api/scan-image")
def scan_image() -> tuple[Response, int] | Response:
    file = request.files.get("file")
    if file is None or not file.filename:
        return jsonify({"error": "Файл не передано"}), 400

    timeframe = str(request.form.get("timeframe", "15s"))
    min_conf = float(request.form.get("min_conf", 60.0))

    try:
        img = Image.open(file.stream)
        result = analyze_uploaded_image(img, file.filename, timeframe, min_conf)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400

    with STATE_LOCK:
        APP_STATE["scans"] += 1
        APP_STATE["last_result"] = result
        APP_STATE["history"].append(
            f"{result['direction']} ({result['confidence']}%, {timeframe})"
        )
        return jsonify({"state": APP_STATE})


@app.post("/api/mark")
def mark_outcome() -> Response:
    body = request.get_json(silent=True) or {}
    outcome = body.get("outcome")
    with STATE_LOCK:
        if outcome == "win":
            APP_STATE["wins"] += 1
        elif outcome == "loss":
            APP_STATE["losses"] += 1
        return jsonify({"state": APP_STATE})


@app.post("/api/reset")
def reset_state() -> Response:
    with STATE_LOCK:
        APP_STATE["scans"] = 0
        APP_STATE["wins"] = 0
        APP_STATE["losses"] = 0
        APP_STATE["last_result"] = None
        APP_STATE["history"] = []
        return jsonify({"state": APP_STATE})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    host = "0.0.0.0" if "PORT" in os.environ else "127.0.0.1"
    if host == "127.0.0.1":
        threading.Timer(1.0, lambda: webbrowser.open(f"http://127.0.0.1:{port}")).start()
    app.run(host=host, port=port, debug=False)
