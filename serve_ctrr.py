#!/usr/bin/env python3
"""Live viewer for CTRR: one fixed transmitter, eight MUX receive channels."""

from __future__ import annotations

import argparse
import glob
import math
import struct
import threading
import time

import numpy as np
import serial
from flask import Flask, Response, request

from host.run_array_test import Frame, read_frame, simulated_frames

SERIAL_BAUD = 921600
SAMPLE_RATE_MHZ = 60.0
PATHS = [(1, rx) for rx in range(1, 9)]
SETTINGS_DEFAULTS = {
    "dac": 300,
    "pon": 250,
    "poff": 250,
    "damp": 10000,
    "samples": 3000,
    "settle_us": 8,
    "blank_us": 0,
}

app = Flask(__name__)
state_lock = threading.Condition()
stream_stop = threading.Event()
stream_thread: threading.Thread | None = None
stream_error: str | None = None
latest_payload: bytes | None = None
latest_cycle_id = 0
latest_cycle_ms = 0.0
latest_path_fps = 0.0
simulate = False


def validated_settings() -> dict[str, int]:
    settings = {}
    limits = {
        "dac": (0, 1023),
        "pon": (8, 800),
        "poff": (8, 800),
        "damp": (0, 30000),
        "samples": (1, 3000),
        "settle_us": (5, 1000),
        "blank_us": (0, 50),
    }
    for key, default in SETTINGS_DEFAULTS.items():
        value = request.args.get(key, default)
        try:
            value = int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{key} must be an integer") from exc
        low, high = limits[key]
        if not low <= value <= high:
            raise ValueError(f"{key} must be between {low} and {high}")
        settings[key] = value
    return settings


def find_port() -> str:
    ports = (
        glob.glob("/dev/cu.usbmodem*")
        + glob.glob("/dev/tty.usbmodem*")
        + glob.glob("/dev/cu.usbserial*")
        + glob.glob("/dev/ttyACM*")
    )
    if not ports:
        raise RuntimeError("No Pico serial port found.")
    return ports[0]


def pack_samples(samples: np.ndarray) -> bytes:
    bitbuf = 0
    bits = 0
    out = bytearray()
    for sample in samples.astype(np.uint16):
        bitbuf |= (int(sample) & 0x03FF) << bits
        bits += 10
        while bits >= 8:
            out.append(bitbuf & 0xFF)
            bitbuf >>= 8
            bits -= 8
    if bits:
        out.append(bitbuf & 0xFF)
    return bytes(out)


def publish_cycle(frames: list[Frame], elapsed: float) -> None:
    global latest_payload, latest_cycle_id, latest_cycle_ms, latest_path_fps
    if len(frames) != len(PATHS):
        raise RuntimeError(f"Expected {len(PATHS)} RX frames, got {len(frames)}.")
    count = frames[0].sample_count
    if any(frame.sample_count != count for frame in frames):
        raise RuntimeError("Sample count changed inside a scan.")

    payload = bytearray()
    cycle_id = frames[-1].sequence // len(PATHS) + 1
    payload += struct.pack("<IH", cycle_id, count)
    for frame in frames:
        payload += pack_samples(frame.samples)

    with state_lock:
        latest_payload = bytes(payload)
        latest_cycle_id = cycle_id
        latest_cycle_ms = elapsed * 1000.0
        latest_path_fps = len(frames) / elapsed if elapsed > 0 else 0.0
        state_lock.notify_all()


def hardware_worker(settings: dict[str, int]) -> None:
    command = (
        f"ctrr stream {settings['samples']} {settings['pon']} "
        f"{settings['poff']} {settings['damp']} {settings['settle_us']} "
        f"{settings['blank_us']}\n"
    )
    with serial.Serial(find_port(), SERIAL_BAUD, timeout=2, write_timeout=2) as ser:
        ser.write(b"q\n")
        time.sleep(0.05)
        ser.reset_input_buffer()
        ser.write(f"write dac {settings['dac']}\n".encode("ascii"))
        time.sleep(0.05)
        ser.reset_input_buffer()
        ser.write(command.encode("ascii"))

        cycle: list[Frame] = []
        cycle_started = time.perf_counter()
        while not stream_stop.is_set():
            frame = read_frame(ser)
            if frame.mode != 3:
                raise RuntimeError(f"Expected CTRR frame mode 3, got {frame.mode}.")
            if frame.sequence % len(PATHS) == 0:
                cycle = []
                cycle_started = time.perf_counter()
            cycle.append(frame)
            if len(cycle) == len(PATHS):
                publish_cycle(cycle, time.perf_counter() - cycle_started)


def simulated_worker(settings: dict[str, int]) -> None:
    sequence = 0
    while not stream_stop.is_set():
        started = time.perf_counter()
        frames = simulated_frames(1, settings["samples"], SAMPLE_RATE_MHZ, PATHS)
        for index, frame in enumerate(frames):
            frame.mode = 3
            frame.tx = 1
            frame.rx_mask = 1 << index
            frame.sequence = sequence
            sequence += 1
        publish_cycle(frames, time.perf_counter() - started)
        time.sleep(0.04)


def worker(settings: dict[str, int]) -> None:
    global stream_error
    try:
        if simulate:
            simulated_worker(settings)
        else:
            hardware_worker(settings)
    except Exception as exc:
        with state_lock:
            stream_error = str(exc)
            state_lock.notify_all()


def stop_current_stream() -> None:
    global stream_thread
    stream_stop.set()
    thread = stream_thread
    if thread is not None:
        thread.join(timeout=1.5)
    stream_thread = None


@app.post("/stream/start")
def start_stream():
    global stream_thread, stream_error, latest_payload, latest_cycle_id
    try:
        settings = validated_settings()
    except ValueError as exc:
        return str(exc), 400
    stop_current_stream()
    with state_lock:
        stream_error = None
        latest_payload = None
        latest_cycle_id = 0
    stream_stop.clear()
    stream_thread = threading.Thread(target=worker, args=(settings,), daemon=True)
    stream_thread.start()
    return {"ok": True}


@app.post("/stream/stop")
def stop_stream():
    stop_current_stream()
    return {"ok": True}


@app.get("/stream/latest.bin")
def latest_bin():
    after = int(request.args.get("after", 0))
    timeout_ms = int(request.args.get("timeout_ms", 1000))
    deadline = time.monotonic() + timeout_ms / 1000
    with state_lock:
        while latest_cycle_id <= after and stream_error is None and time.monotonic() < deadline:
            state_lock.wait(timeout=max(0.0, deadline - time.monotonic()))
        if stream_error is not None:
            return stream_error, 500
        if latest_payload is None or latest_cycle_id <= after:
            return b"", 204
        payload = latest_payload
        cycle_ms = latest_cycle_ms
        path_fps = latest_path_fps
    response = Response(payload, mimetype="application/octet-stream")
    response.headers["X-Cycle-Ms"] = f"{cycle_ms:.3f}"
    response.headers["X-Path-FPS"] = f"{path_fps:.2f}"
    return response


@app.get("/")
def index():
    return HTML


HTML = r"""
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>pic0rick CTRR</title>
<style>
:root { color-scheme: dark; }
* { box-sizing: border-box; }
body {
  margin: 0;
  background: #101318;
  color: #e8ebf0;
  font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Helvetica Neue", sans-serif;
}
main { width: min(1760px, 100%); margin: 0 auto; padding: 12px 16px 16px; }
header { display: flex; align-items: baseline; gap: 18px; margin-bottom: 8px; }
h1 { margin: 0; font-size: 21px; font-weight: 700; letter-spacing: 0; }
.sub { margin-left: auto; color: #9aa6b6; font-size: 12px; text-align: right; }
.accent { color: #5eead4; }
.toolbar {
  display: grid;
  grid-template-columns: repeat(7, 128px) 1fr;
  gap: 8px;
  align-items: end;
  margin-bottom: 8px;
}
label { display: grid; gap: 5px; color: #aeb7c5; font-size: 12px; }
input {
  width: 100%;
  height: 34px;
  border: 1px solid #2c3340;
  border-radius: 6px;
  background: #171c24;
  color: #f4f7fb;
  padding: 0 9px;
  font: inherit;
}
button {
  height: 34px;
  border: 1px solid #334155;
  border-radius: 6px;
  background: #1b2430;
  color: #f8fafc;
  padding: 0 13px;
  font: inherit;
  cursor: pointer;
}
.presets { display: flex; justify-content: flex-end; gap: 6px; }
.preset { width: 76px; padding: 0; color: #aeb7c5; white-space: nowrap; }
.preset.active { background: #0f766e; border-color: #14b8a6; color: #fff; }
input:disabled, button:disabled { opacity: .48; cursor: not-allowed; }
.status {
  min-height: 50px;
  margin-bottom: 8px;
  padding: 7px 10px 7px 12px;
  border-left: 4px solid #2dd4bf;
  border-radius: 6px;
  background: #151b23;
}
.status.warn { border-color: #f59e0b; }
.status-grid {
  display: grid;
  grid-template-columns: repeat(6, 116px) 1fr;
  gap: 10px;
  align-items: center;
}
.metric { width: 116px; font-variant-numeric: tabular-nums; }
.metric span { display: block; color: #95a0ae; font-size: 10px; white-space: nowrap; }
.metric b { display: block; color: #edf4fb; font-size: 13px; font-weight: 650; white-space: nowrap; }
.actions {
  justify-self: end;
  display: flex;
  align-items: center;
  gap: 8px;
}
.actions button {
  width: 116px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
#liveBtn.live-on {
  background: #0f766e;
  border-color: #14b8a6;
  color: #fff;
}
#recordBtn.recording {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 7px;
  background: #dc2626;
  border-color: #dc2626;
  color: #fff;
}
.rec-dot { width: 10px; height: 10px; border-radius: 50%; background: white; animation: pulse 1s ease-out infinite; }
@keyframes pulse {
  0% { box-shadow: 0 0 0 0 rgba(255,255,255,.7); }
  70% { box-shadow: 0 0 0 8px rgba(255,255,255,0); }
  100% { box-shadow: 0 0 0 0 rgba(255,255,255,0); }
}
.line-panel {
  margin-bottom: 4px;
  border-radius: 6px;
  background: #151b23;
  padding: 8px 12px 2px 0;
}
.section-title {
  margin: 0 0 6px;
  color: #dce6f2;
  font-size: 14px;
  font-weight: 650;
  text-align: center;
  user-select: none;
}
.section-title.toggle {
  cursor: pointer;
}
.section-title.toggle:hover {
  color: #2dd4bf;
}
.line-body {
  display: grid;
  grid-template-columns: 46px minmax(0, 1fr);
}
.line-depth-axis {
  position: relative;
  height: 250px;
  color: #d9e2ec;
  font-size: 11px;
}
.line-depth-axis span {
  position: absolute;
  right: 4px;
  transform: translateY(-50%);
}
.line-depth-title {
  position: absolute;
  left: 2px;
  top: 50%;
  transform: translateY(-50%);
  writing-mode: vertical-rl;
  white-space: nowrap;
  font-size: 12px;
}
.line-stage {
  position: relative;
  height: 270px;
  border: 1px solid #3b4655;
  background: #05070a;
  overflow: hidden;
}
#lineScan { display: block; width: 100%; height: 100%; image-rendering: auto; }
.line-channel-axis {
  position: relative;
  height: 18px;
  margin-left: 46px;
  color: #d9e2ec;
  font-size: 11px;
}
.line-channel-axis span {
  position: absolute;
  top: 1px;
  transform: translateX(-50%);
}
.matrix {
  display: grid;
  grid-template-columns: repeat(8, minmax(0, 1fr));
  gap: 0;
  margin-left: 46px;
  padding-right: 12px;
  background: #151b23;
}
.plot {
  position: relative;
  height: clamp(105px, 15vh, 145px);
  min-width: 0;
  overflow: visible;
  border-radius: 0;
  border: 1px solid #202938;
  background: #151b23;
  cursor: pointer;
}
.plot.selected {
  outline: 2px solid #2dd4bf;
  outline-offset: -2px;
}
.mini-y-axis {
  position: absolute;
  left: -35px;
  top: 6px;
  bottom: 17px;
  width: 30px;
  color: #d9e2ec;
  font-size: 10px;
  line-height: 1;
  pointer-events: none;
  text-align: right;
}
.mini-y-axis span {
  position: absolute;
  right: 2px;
  transform: translateY(-50%);
}
.selected-panel {
  position: relative;
  margin-top: 4px;
  border-radius: 6px;
  background: #151b23;
  padding: 10px 12px 10px 46px;
}
.selected-y-axis {
  position: absolute;
  left: 5px;
  top: 20px;
  bottom: 32px;
  width: 36px;
  color: #d9e2ec;
  font-size: 10px;
  line-height: 1;
  pointer-events: none;
  text-align: right;
}
.selected-y-axis span {
  position: absolute;
  right: 2px;
  transform: translateY(-50%);
}
.selected-plot {
  position: relative;
  height: clamp(180px, 26vh, 260px);
  overflow: hidden;
  border-radius: 6px;
  background: #151b23;
}
canvas { display: block; width: 100%; height: 100%; }
@media (max-width: 1050px) {
  header { flex-wrap: wrap; }
  .sub { text-align: left; margin-left: 0; }
  .toolbar { grid-template-columns: repeat(4, minmax(110px, 1fr)); }
  .presets { grid-column: 1 / -1; justify-content: flex-start; }
  .status-grid { grid-template-columns: repeat(4, minmax(90px, 1fr)); }
  .matrix { grid-template-columns: repeat(4, minmax(0, 1fr)); margin-left: 0; padding-right: 0; }
}
@media (max-width: 620px) {
  main { padding: 12px 10px; }
  .toolbar { grid-template-columns: repeat(2, minmax(100px, 1fr)); }
  .line-stage, .line-depth-axis { height: 240px; }
  .matrix { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .plot { height: 190px; }
  .selected-plot { height: 240px; }
}
</style>
</head>
<body>
<main>
  <header>
    <h1>pic0rick CTRR</h1>
    <div class="sub">Fixed TX on the original pulser · <span class="accent">MUX receives RX1-RX8 only</span> · 3x3 display with center empty</div>
  </header>

  <section class="toolbar">
    <label>DAC gain<input id="dac" type="number" min="0" max="1023" value="300"></label>
    <label>pon ns<input id="pon" type="number" min="8" max="800" value="250"></label>
    <label>poff ns<input id="poff" type="number" min="8" max="800" value="250"></label>
    <label>damp ns<input id="damp" type="number" min="0" max="30000" value="10000"></label>
    <label>Samples<input id="samples" type="number" min="1" max="3000" value="3000"></label>
    <label>MUX settle us<input id="settle_us" type="number" min="5" max="1000" value="8"></label>
    <label>RX blank us<input id="blank_us" type="number" min="0" max="50" value="0"></label>
    <div class="presets" aria-label="Piezo frequency">
      <button class="preset" data-frequency="1">1 MHz</button>
      <button class="preset active" data-frequency="2">2 MHz</button>
      <button class="preset" data-frequency="3">3 MHz</button>
      <button class="preset" data-frequency="3.8">3.8 MHz</button>
      <button class="preset" data-frequency="5">5 MHz</button>
      <button class="preset" data-frequency="10">10 MHz</button>
    </div>
  </section>

  <section class="status" id="status">
    <div class="status-grid">
      <div class="metric"><span>Scan</span><b id="scan">--</b></div>
      <div class="metric"><span>Scan rate</span><b id="scanRate">-- Hz</b></div>
      <div class="metric"><span>Path rate</span><b id="pathRate">-- fps</b></div>
      <div class="metric"><span>Scan time</span><b id="scanMs">-- ms</b></div>
      <div class="metric"><span>Samples / path</span><b id="sampleInfo">--</b></div>
      <div class="metric"><span>Global min / max</span><b id="minMax">--</b></div>
      <div class="actions">
        <button id="folderBtn">Folder</button>
        <button id="recordBtn">Record</button>
        <button id="liveBtn">Live off</button>
      </div>
    </div>
  </section>

  <section class="line-panel">
    <div class="section-title toggle" id="modeTitle" title="Click to switch B-Mode / M-Mode">B-Mode</div>
    <div class="line-channel-axis" id="lineChannelAxis"></div>
    <div class="line-body">
      <div class="line-depth-axis" id="lineDepthAxis"></div>
      <div class="line-stage">
        <canvas id="lineScan"></canvas>
      </div>
    </div>
  </section>

  <section class="matrix" id="matrix"></section>

  <section class="selected-panel">
    <div class="selected-y-axis" id="selectedYAxis"></div>
    <div class="selected-plot"><canvas id="selectedPlot"></canvas></div>
  </section>
</main>
<script>
const PATHS = [
  {id:"rx1", label:"RX1"},
  {id:"rx2", label:"RX2"},
  {id:"rx3", label:"RX3"},
  {id:"rx4", label:"RX4"},
  {id:"rx5", label:"RX5"},
  {id:"rx6", label:"RX6"},
  {id:"rx7", label:"RX7"},
  {id:"rx8", label:"RX8"},
];
const FRAME_PATHS = PATHS;
const SETTINGS = ["dac","pon","poff","damp","samples","settle_us","blank_us"];
const STORAGE_KEY = "pic0rick.ctrr.settings.v1";
const PRESETS = {"1":500,"2":250,"3":167,"3.8":133,"5":100,"10":50};
const SAMPLE_RATE_MHZ = 60;
const SCALE_SHRINK_DELAY_MS = 3000;
let running = false;
let inFlight = false;
let cycleId = 0;
let rateHistory = [];
let selectedIndex = 0;
let latestSamples = [];
let selectedScaleState = {path: -1, range: null, shrinkTarget: null, shrinkSince: 0};
let lineMode = "b";
let mModeReady = false;
let mModeCount = 0;
let mModeBuffers = [];
let recordDirHandle = null;
let recording = false;
let recordStartedAt = 0;
let recordStartedIso = "";
let recordTimer = null;
let recordId = "";
let recordChunks = [];
let recordScanCount = 0;
let recordRowCount = 0;

const el = id => document.getElementById(id);
const number = id => Number(el(id).value);

function buildMatrix(){
  const matrix = el("matrix");
  matrix.innerHTML = "";
  for(const [index, path] of PATHS.entries()){
    const cell = document.createElement("div");
    cell.className = index === selectedIndex ? "plot selected" : "plot";
    cell.dataset.index = String(index);
    cell.innerHTML = `${index === 0 ? `<div class="mini-y-axis">
      <span style="top:0%">1023</span>
      <span style="top:25%">768</span>
      <span style="top:50%">512</span>
      <span style="top:75%">256</span>
      <span style="top:100%">0</span>
    </div>` : ""}<canvas id="p${path.id}"></canvas>`;
    cell.addEventListener("click", () => selectPath(index));
    matrix.appendChild(cell);
  }
}

function selectPath(index){
  selectedIndex = index;
  document.querySelectorAll(".plot").forEach((plot, plotIndex) => {
    plot.classList.toggle("selected", plotIndex === selectedIndex);
  });
  if(latestSamples[selectedIndex]){
    updateSelectedYAxis(latestSamples[selectedIndex]);
    draw(el("selectedPlot"), latestSamples[selectedIndex], {showY: false, large: true, dynamicY: true, flushFrame: true});
  }
}

function dynamicRange(samples){
  let y0 = 0, y1 = 1023, halfRange = 512;
  if(samples && samples.length){
    let minValue = 1023;
    let maxValue = 0;
    for(const value of samples){
      if(value < minValue) minValue = value;
      if(value > maxValue) maxValue = value;
    }
    const deviation = Math.max(Math.abs(minValue - 512), Math.abs(maxValue - 512));
    halfRange = Math.min(512, Math.max(128, Math.ceil((deviation + 32) / 128) * 128));
    y0 = 512 - halfRange;
    y1 = 512 + halfRange;
  }
  return {y0, y1, halfRange};
}

function stableSelectedRange(samples){
  const desired = dynamicRange(samples);
  const now = performance.now();
  if(selectedScaleState.path !== selectedIndex || !selectedScaleState.range){
    selectedScaleState = {path: selectedIndex, range: desired, shrinkTarget: null, shrinkSince: 0};
    return desired;
  }

  const current = selectedScaleState.range;
  if(desired.halfRange >= current.halfRange){
    selectedScaleState.range = desired;
    selectedScaleState.shrinkTarget = null;
    selectedScaleState.shrinkSince = 0;
    return desired;
  }

  if(!selectedScaleState.shrinkTarget || selectedScaleState.shrinkTarget.halfRange !== desired.halfRange){
    selectedScaleState.shrinkTarget = desired;
    selectedScaleState.shrinkSince = now;
  }

  if(now - selectedScaleState.shrinkSince >= SCALE_SHRINK_DELAY_MS){
    selectedScaleState.range = selectedScaleState.shrinkTarget;
    selectedScaleState.shrinkTarget = null;
    selectedScaleState.shrinkSince = 0;
  }
  return selectedScaleState.range;
}

function updateSelectedYAxis(samples){
  const {y0, y1} = stableSelectedRange(samples);
  const ticks = Array.from({length: Math.floor((y1-y0)/128)+1}, (_, i) => y0 + i * 128);
  el("selectedYAxis").innerHTML = ticks.map(tick => {
    const top = (y1 - tick) / Math.max(1, y1 - y0) * 100;
    return `<span style="top:${top}%">${tick}</span>`;
  }).join("");
}

function updateLineAxes(count){
  const durationUs = count / SAMPLE_RATE_MHZ;
  const depthAxis = el("lineDepthAxis");
  depthAxis.innerHTML = [0, .25, .5, .75, 1].map(fraction => {
    const value = durationUs * fraction;
    return `<span style="top:${fraction * 100}%">${value.toFixed(value < 10 ? 1 : 0)}</span>`;
  }).join("") + `<b class="line-depth-title">Depth / time (us)</b>`;

  const channelAxis = el("lineChannelAxis");
  channelAxis.innerHTML = FRAME_PATHS.map((path, index) => {
    const pct = (index + 0.5) / FRAME_PATHS.length * 100;
    return `<span style="left:${pct}%">${path.label}</span>`;
  }).join("");
}

function saveSettings(){
  const data = {};
  for(const id of SETTINGS) data[id] = el(id).value;
  localStorage.setItem(STORAGE_KEY, JSON.stringify(data));
}

function loadSettings(){
  try{
    const saved = JSON.parse(localStorage.getItem(STORAGE_KEY) || "{}");
    for(const id of SETTINGS){
      if(saved[id] !== undefined) el(id).value = saved[id];
    }
  }catch(_){}
}

function setControls(disabled){
  for(const id of SETTINGS) el(id).disabled = disabled;
  for(const button of document.querySelectorAll(".preset")) button.disabled = disabled;
}

function setLiveUi(){
  const button = el("liveBtn");
  button.className = running ? "live-on" : "";
  button.textContent = running ? "Live on" : "Live off";
  el("recordBtn").disabled = !running;
  setControls(running);
}

function timestampForFile(){
  const pad = value => String(value).padStart(2, "0");
  const now = new Date();
  return `${now.getFullYear()}${pad(now.getMonth()+1)}${pad(now.getDate())}_${pad(now.getHours())}${pad(now.getMinutes())}${pad(now.getSeconds())}`;
}

async function chooseFolder(){
  if(!window.showDirectoryPicker){
    alert("Folder selection is not supported in this browser. CSV files will download when recording stops.");
    return;
  }
  try{
    recordDirHandle = await window.showDirectoryPicker({mode: "readwrite"});
    el("folderBtn").textContent = recordDirHandle.name || "Folder";
    el("folderBtn").title = recordDirHandle.name || "";
  }catch(_){}
}

function updateRecordUi(){
  const button = el("recordBtn");
  if(recording){
    const elapsed = (performance.now() - recordStartedAt) / 1000;
    button.className = "recording";
    button.innerHTML = `<i class="rec-dot"></i><span>${Math.floor(elapsed)}s</span>`;
  }else{
    button.className = "";
    button.textContent = "Record";
  }
}

function startRecording(){
  if(recording) return;
  recordStartedAt = performance.now();
  recordStartedIso = new Date().toISOString();
  recordId = `ctrr_${timestampForFile()}`;
  recordScanCount = 0;
  recordRowCount = 0;
  recordChunks = ["sample_index,time_us,rx1_adc,rx2_adc,rx3_adc,rx4_adc,rx5_adc,rx6_adc,rx7_adc,rx8_adc\n"];
  recording = true;
  updateRecordUi();
  recordTimer = setInterval(updateRecordUi, 1000);
}

function recordCycle(_scan, count, allSamples){
  if(!recording) return;
  const lines = [];
  for(let sampleIndex=0; sampleIndex<count; sampleIndex++){
    const values = [];
    for(let channel=0; channel<FRAME_PATHS.length; channel++){
      values.push(allSamples[channel]?.[sampleIndex] ?? "");
    }
    lines.push(`${sampleIndex},${(sampleIndex/SAMPLE_RATE_MHZ).toFixed(6)},${values.join(",")}\n`);
  }
  recordChunks.push(lines.join(""));
  recordScanCount += 1;
  recordRowCount += count;
}

async function saveTextFile(name, content){
  if(recordDirHandle && recordDirHandle.getFileHandle){
    const handle = await recordDirHandle.getFileHandle(name, {create: true});
    const writable = await handle.createWritable();
    if(Array.isArray(content)){
      for(const chunk of content) await writable.write(chunk);
    }else{
      await writable.write(content);
    }
    await writable.close();
    return;
  }
  const blob = new Blob(Array.isArray(content) ? content : [content], {type: "text/csv;charset=utf-8"});
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = name;
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

async function stopRecording(){
  if(!recording) return;
  recording = false;
  if(recordTimer) clearInterval(recordTimer);
  recordTimer = null;
  updateRecordUi();
  const rawName = `${recordId}_raw.csv`;
  try{
    await saveTextFile(rawName, recordChunks);
  }catch(error){
    el("status").classList.add("warn");
    el("minMax").textContent = `Save failed: ${error.message}`;
  }
}

async function toggleRecord(){
  if(recording){
    await stopRecording();
    return;
  }
  if(!running) return;
  startRecording();
}

function params(){
  const value = new URLSearchParams();
  for(const id of SETTINGS) value.set(id, el(id).value);
  return value;
}

function unpack10bit(bytes, count){
  const output = new Uint16Array(count);
  let bitbuf = 0;
  let bits = 0;
  let byteIndex = 0;
  for(let i=0;i<count;i++){
    while(bits < 10){
      bitbuf |= bytes[byteIndex++] << bits;
      bits += 8;
    }
    output[i] = bitbuf & 0x03ff;
    bitbuf >>= 10;
    bits -= 10;
  }
  return output;
}

function draw(canvas, samples, options={}){
  const showY = options.showY !== false;
  const large = options.large === true;
  const dynamicY = options.dynamicY === true;
  const flushFrame = options.flushFrame === true;
  const ratio = window.devicePixelRatio || 1;
  const rect = canvas.getBoundingClientRect();
  const width = Math.max(1, Math.round(rect.width * ratio));
  const height = Math.max(1, Math.round(rect.height * ratio));
  if(canvas.width !== width || canvas.height !== height){
    canvas.width = width;
    canvas.height = height;
  }
  const ctx = canvas.getContext("2d");
  ctx.setTransform(ratio,0,0,ratio,0,0);
  const w = rect.width, h = rect.height;
  const left = flushFrame ? 1 : (showY ? 42 : 5);
  const right = flushFrame ? 1 : 6;
  const top = large ? 10 : 6;
  const bottom = large ? 22 : 17;
  const pw = Math.max(1, w-left-right), ph = Math.max(1, h-top-bottom);
  ctx.clearRect(0,0,w,h);
  ctx.fillStyle = "#151b23";
  ctx.fillRect(0,0,w,h);

  const totalUs = samples.length / SAMPLE_RATE_MHZ;
  const startUs = 0;
  const endUs = totalUs;
  let y0 = 0, y1 = 1023;
  if(dynamicY) ({y0, y1} = stableSelectedRange(samples));

  ctx.strokeStyle = "#3b4655";
  ctx.lineWidth = 1;
  ctx.setLineDash([]);
  ctx.strokeRect(left + .5, top + .5, pw, ph);

  ctx.fillStyle = "#d9e2ec";
  ctx.font = "10px -apple-system, sans-serif";
  if(showY){
    ctx.textAlign = "right";
    ctx.textBaseline = "middle";
    const ticks = dynamicY
      ? Array.from({length: Math.floor((y1-y0)/128)+1}, (_, i) => y0 + i * 128)
      : [0, 256, 512, 768, 1023];
    for(const tick of ticks){
      if(tick < y0 || tick > y1) continue;
      const y = top + (y1-tick)/Math.max(1,y1-y0)*ph;
      ctx.fillText(String(tick), left-5, Math.min(top+ph-5, Math.max(top+5, y)));
    }
  }

  ctx.save();
  ctx.strokeStyle = "#3b4655";
  ctx.lineWidth = 1;
  ctx.setLineDash([3, 4]);
  ctx.textBaseline = "alphabetic";
  for(let tick=0; tick<=endUs + 0.001; tick+=5){
    const x = left + tick/endUs*pw;
    ctx.beginPath(); ctx.moveTo(x+.5,top); ctx.lineTo(x+.5,top+ph); ctx.stroke();
    ctx.textAlign = tick === 0 ? "left" : (tick + 0.001 >= endUs ? "right" : "center");
    ctx.fillText(String(Math.round(tick)), x, top + ph + 12);
  }
  ctx.restore();

  ctx.strokeStyle = "#2dd4bf";
  ctx.lineWidth = large ? 1.4 : 1.1;
  ctx.beginPath();
  const visible = Math.max(1, samples.length-1);
  const step = Math.max(1, Math.floor(visible / Math.max(1, Math.floor(pw*1.5))));
  let first = true;
  for(let i=0;i<samples.length;i+=step){
    const x = left + i/visible*pw;
    const clipped = Math.max(y0, Math.min(y1, samples[i]));
    const y = top + (y1-clipped)/Math.max(1,y1-y0)*ph;
    if(first){ ctx.moveTo(x,y); first=false; } else ctx.lineTo(x,y);
  }
  ctx.stroke();
}

function drawLineScan(channelSamples, count){
  const canvas = el("lineScan");
  const ratio = window.devicePixelRatio || 1;
  const rect = canvas.getBoundingClientRect();
  const width = Math.max(1, Math.round(rect.width * ratio));
  const height = Math.max(1, Math.round(rect.height * ratio));
  if(canvas.width !== width || canvas.height !== height){
    canvas.width = width;
    canvas.height = height;
  }
  updateLineAxes(count);

  const ctx = canvas.getContext("2d");
  ctx.setTransform(1,0,0,1,0,0);
  ctx.clearRect(0,0,width,height);
  ctx.fillStyle = "#05070a";
  ctx.fillRect(0,0,width,height);

  const columns = channelSamples.length;
  const image = ctx.createImageData(width, height);
  const centeredChannels = channelSamples.map(samples => {
    let sum = 0;
    for(const value of samples) sum += value;
    const mean = sum / Math.max(1, samples.length);
    return samples.map(value => value - mean);
  });

  let scale = 1;
  for(const values of centeredChannels){
    for(const value of values) scale = Math.max(scale, Math.abs(value));
  }

  for(let y=0; y<height; y++){
    const sampleLo = Math.floor(y * count / height);
    const sampleHi = Math.max(sampleLo + 1, Math.floor((y + 1) * count / height));
    for(let x=0; x<width; x++){
      const channel = Math.min(columns - 1, Math.floor(x * columns / width));
      const values = centeredChannels[channel];
      let amplitude = 0;
      for(let i=sampleLo; i<sampleHi && i<values.length; i++){
        amplitude = Math.max(amplitude, Math.abs(values[i]));
      }
      const compressed = Math.log1p(10 * amplitude / scale) / Math.log1p(10);
      const shade = Math.max(0, Math.min(255, Math.round(compressed * 255)));
      const p = (y * width + x) * 4;
      image.data[p] = shade;
      image.data[p + 1] = shade;
      image.data[p + 2] = shade;
      image.data[p + 3] = 255;
    }
  }
  ctx.putImageData(image, 0, 0);

  ctx.save();
  ctx.scale(ratio, ratio);
  const w = rect.width;
  const h = rect.height;
  ctx.strokeStyle = "#f59e0b";
  ctx.lineWidth = 1;
  for(let i=1; i<columns; i++){
    const x = Math.round(i / columns * w) + 0.5;
    ctx.beginPath();
    ctx.moveTo(x, 0);
    ctx.lineTo(x, h);
    ctx.stroke();
  }
  ctx.restore();
}

function resetMMode(){
  mModeReady = false;
  mModeCount = 0;
  mModeBuffers = [];
}

function toggleLineMode(){
  lineMode = lineMode === "b" ? "m" : "b";
  el("modeTitle").textContent = lineMode === "b" ? "B-Mode" : "M-Mode";
  resetMMode();
  if(latestSamples.length){
    drawTopMode(latestSamples, latestSamples[0]?.length || 0);
  }
}

function drawMMode(channelSamples, count){
  const canvas = el("lineScan");
  const ratio = window.devicePixelRatio || 1;
  const rect = canvas.getBoundingClientRect();
  const width = Math.max(1, Math.round(rect.width * ratio));
  const height = Math.max(1, Math.round(rect.height * ratio));
  if(canvas.width !== width || canvas.height !== height){
    canvas.width = width;
    canvas.height = height;
    resetMMode();
  }
  updateLineAxes(count);

  const ctx = canvas.getContext("2d");
  ctx.setTransform(1,0,0,1,0,0);
  const columns = channelSamples.length;
  const step = Math.max(1, Math.round(ratio));
  const columnWidths = Array.from({length: columns}, (_, channel) => {
    const sx = Math.round(channel * width / columns);
    const ex = Math.round((channel + 1) * width / columns);
    return Math.max(1, ex - sx);
  });
  const needsReset = !mModeReady || mModeCount !== count || mModeBuffers.length !== columns ||
    mModeBuffers.some((buffer, channel) => !buffer || buffer.width !== columnWidths[channel] || buffer.height !== height);

  if(needsReset){
    mModeBuffers = columnWidths.map(columnWidth => {
      const buffer = document.createElement("canvas");
      buffer.width = columnWidth;
      buffer.height = height;
      const bufferCtx = buffer.getContext("2d");
      bufferCtx.fillStyle = "#05070a";
      bufferCtx.fillRect(0, 0, columnWidth, height);
      return buffer;
    });
    mModeReady = true;
    mModeCount = count;
  }

  const centeredChannels = channelSamples.map(samples => {
    let sum = 0;
    for(const value of samples) sum += value;
    const mean = sum / Math.max(1, samples.length);
    return samples.map(value => value - mean);
  });

  let scale = 1;
  for(const values of centeredChannels){
    for(const value of values) scale = Math.max(scale, Math.abs(value));
  }

  for(let channel=0; channel<columns; channel++){
    const buffer = mModeBuffers[channel];
    const bufferCtx = buffer.getContext("2d");
    const sw = buffer.width;
    if(sw > step){
      bufferCtx.drawImage(buffer, 0, 0, sw - step, height, step, 0, sw - step, height);
    }
    bufferCtx.fillStyle = "#05070a";
    bufferCtx.fillRect(0, 0, step, height);

    const values = centeredChannels[channel];
    const image = ctx.createImageData(step, height);
    for(let y=0; y<height; y++){
      const sampleLo = Math.floor(y * count / height);
      const sampleHi = Math.max(sampleLo + 1, Math.floor((y + 1) * count / height));
      let amplitude = 0;
      for(let i=sampleLo; i<sampleHi && i<values.length; i++){
        amplitude = Math.max(amplitude, Math.abs(values[i]));
      }
      const compressed = Math.log1p(10 * amplitude / scale) / Math.log1p(10);
      const shade = Math.max(0, Math.min(255, Math.round(compressed * 255)));
      for(let x=0; x<step; x++){
        const p = (y * step + x) * 4;
        image.data[p] = shade;
        image.data[p + 1] = shade;
        image.data[p + 2] = shade;
        image.data[p + 3] = 255;
      }
    }
    bufferCtx.putImageData(image, 0, 0);
  }

  ctx.fillStyle = "#05070a";
  ctx.fillRect(0,0,width,height);
  for(let channel=0; channel<columns; channel++){
    const sx = Math.round(channel * width / columns);
    ctx.drawImage(mModeBuffers[channel], sx, 0);
  }

  ctx.save();
  ctx.scale(ratio, ratio);
  const w = rect.width;
  const h = rect.height;
  ctx.strokeStyle = "#f59e0b";
  ctx.lineWidth = 1;
  for(let i=1; i<columns; i++){
    const x = Math.round(i / columns * w) + 0.5;
    ctx.beginPath();
    ctx.moveTo(x, 0);
    ctx.lineTo(x, h);
    ctx.stroke();
  }
  ctx.restore();
}

function drawTopMode(channelSamples, count){
  if(lineMode === "m") drawMMode(channelSamples, count);
  else drawLineScan(channelSamples, count);
}

function renderCycle(buffer, response){
  const view = new DataView(buffer);
  const embeddedId = view.getUint32(0, true);
  const count = view.getUint16(4, true);
  const payload = new Uint8Array(buffer, 6);
  const packedBytes = Math.ceil(count * 10 / 8);
  let globalMin = 1023, globalMax = 0;
  const allSamples = [];
  for(let pathIndex=0; pathIndex<FRAME_PATHS.length; pathIndex++){
    const path = FRAME_PATHS[pathIndex];
    const packed = payload.subarray(pathIndex*packedBytes, (pathIndex+1)*packedBytes);
    const samples = unpack10bit(packed, count);
    let min=1023,max=0;
    for(const value of samples){ if(value<min)min=value; if(value>max)max=value; }
    if(min<globalMin)globalMin=min;
    if(max>globalMax)globalMax=max;
    allSamples.push(Array.from(samples));
    draw(el(`p${path.id}`), samples, {showY: false});
  }
  latestSamples = allSamples;
  recordCycle(embeddedId, count, allSamples);
  drawTopMode(allSamples, count);
  if(latestSamples[selectedIndex]){
    updateSelectedYAxis(latestSamples[selectedIndex]);
    draw(el("selectedPlot"), latestSamples[selectedIndex], {showY: false, large: true, dynamicY: true, flushFrame: true});
  }
  cycleId = embeddedId;
  const cycleMs = Number(response.headers.get("X-Cycle-Ms")) || 0;
  const pathFps = Number(response.headers.get("X-Path-FPS")) || 0;
  rateHistory.push(cycleMs);
  if(rateHistory.length > 30) rateHistory.shift();
  const avgMs = rateHistory.reduce((a,b)=>a+b,0)/rateHistory.length;
  el("scan").textContent = cycleId;
  el("scanRate").textContent = `${(1000/avgMs).toFixed(1)} Hz`;
  el("pathRate").textContent = `${pathFps.toFixed(1)} fps`;
  el("scanMs").textContent = `${avgMs.toFixed(1)} ms`;
  el("sampleInfo").textContent = `${count} / ${(count/SAMPLE_RATE_MHZ).toFixed(2)} us`;
  el("minMax").textContent = `${globalMin} / ${globalMax}`;
}

async function nextCycle(){
  if(!running || inFlight) return;
  inFlight = true;
  try{
    const response = await fetch(`/stream/latest.bin?after=${cycleId}&timeout_ms=1000`);
    if(response.status === 204) return;
    if(!response.ok) throw new Error(await response.text() || "Live scan failed");
    renderCycle(await response.arrayBuffer(), response);
    el("status").classList.remove("warn");
  }catch(error){
    el("status").classList.add("warn");
    el("minMax").textContent = error.message;
  }finally{
    inFlight = false;
    if(running) setTimeout(nextCycle, 0);
  }
}

async function startLive(){
  if(running) return;
  saveSettings();
  running = true;
  cycleId = 0;
  rateHistory = [];
  resetMMode();
  setLiveUi();
  try{
    const response = await fetch(`/stream/start?${params()}`, {method:"POST"});
    if(!response.ok) throw new Error(await response.text() || "Could not start scan");
    nextCycle();
  }catch(error){
    running = false;
    setLiveUi();
    el("status").classList.add("warn");
    el("minMax").textContent = error.message;
  }
}

async function stopLive(){
  if(!running) return;
  if(recording) await stopRecording();
  running = false;
  setLiveUi();
  try{ await fetch("/stream/stop", {method:"POST"}); }catch(_){}
}

async function toggleLive(){
  if(running) await stopLive();
  else await startLive();
}

buildMatrix();
loadSettings();
el("recordBtn").disabled = true;
for(const id of SETTINGS) el(id).addEventListener("input", saveSettings);
for(const button of document.querySelectorAll(".preset")){
  button.addEventListener("click", () => {
    document.querySelectorAll(".preset").forEach(item => item.classList.remove("active"));
    button.classList.add("active");
    el("pon").value = PRESETS[button.dataset.frequency];
    el("poff").value = PRESETS[button.dataset.frequency];
    saveSettings();
  });
}
el("liveBtn").addEventListener("click", toggleLive);
el("folderBtn").addEventListener("click", chooseFolder);
el("recordBtn").addEventListener("click", toggleRecord);
el("modeTitle").addEventListener("click", toggleLineMode);
</script>
</body>
</html>
"""


def main() -> None:
    global simulate
    parser = argparse.ArgumentParser(description="Serve the fixed-TX / 8-RX CTRR live viewer.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=5177)
    parser.add_argument("--simulate", action="store_true", help="Run the UI without connected hardware")
    args = parser.parse_args()
    simulate = args.simulate
    print(f"open http://{args.host}:{args.port}/")
    app.run(host=args.host, port=args.port, threaded=True, debug=False)


if __name__ == "__main__":
    main()
