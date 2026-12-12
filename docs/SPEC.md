# Dell R720 Intelligent Fan Controller — Build Spec

Statistics/model-based fan controller for a Dell PowerEdge R720 (iDRAC7) with a
professional real-time dashboard. Goal: **lowest possible noise while keeping
CPU sockets under target temperature**, with hard safety fallbacks.

`fan-control.sh` (repo root) is the existing working bash curve controller. It
stays untouched as an independent fallback. Its logic (curve, slew, hysteresis
to iDRAC auto) is ported into the Python "Curve" mode.

---

## 1. Decisions (confirmed by user)

| Item | Decision |
|---|---|
| Hardware | Dell R720, iDRAC7, 6 chassis fans, 2 CPU sockets |
| Runs on | The R720's own Linux OS (Proxmox/Debian/Ubuntu), in-band `ipmitool` + `/sys/class/hwmon` |
| Backend | Python 3.11+, asyncio, FastAPI, uvicorn, pydantic v2, numpy, scipy, psutil |
| Storage | SQLite (WAL mode), stdlib `sqlite3` via a thread executor |
| Frontend | Vue 3 + Vite + TypeScript + Tailwind CSS + D3 v7 + Pinia + vue-router |
| Auth | None (trusted LAN). Bind address configurable, default `0.0.0.0:8080` |
| Dev env | Windows. Must fully run on Windows with the **mock hardware simulator** |

---

## 2. Repository layout

```
fan-control.sh                 # existing bash controller (do not modify)
docs/SPEC.md                   # this file
backend/
  pyproject.toml               # package "fancontrol", console script "fancontrol"
  config.example.toml
  fancontrol/
    __init__.py
    __main__.py                # `python -m fancontrol --config ...`
    config.py                  # tomllib config + pydantic models; runtime overrides in DB
    hardware/
      base.py                  # HardwareBackend protocol
      ipmi.py                  # real R720 backend (ipmitool + hwmon)
      mock.py                  # thermal simulator backend
    collector.py               # sampling loop -> Sample objects
    storage.py                 # SQLite schema, writes, rollups, retention, queries
    safety.py                  # watchdog / overrides (highest priority)
    modes/
      base.py                  # Mode interface: decide(state) -> FanCommand
      idrac_auto.py
      curve.py                 # port of fan-control.sh
      manual.py
      emergency.py
      optimized.py             # model-based optimizer + PI trim
      learn.py                 # profiling step-test state machine
    model/
      thermal.py               # influence matrix, first-order fits, RLS online update
      acoustics.py             # PWM->RPM fit, noise proxy
    engine.py                  # orchestrates collector -> mode -> safety -> hardware
    experiments.py             # A/B comparison runs
    alerts.py                  # webhook alerts (optional, config)
    api/
      app.py                   # FastAPI app, serves built frontend from frontend/dist
      routes.py                # REST
      ws.py                    # WebSocket live stream
      metrics.py               # Prometheus /metrics (plain text)
  tests/                       # pytest; uses mock backend
frontend/
  package.json, vite.config.ts, tailwind.config.js, index.html
  src/
    main.ts, App.vue, router.ts
    stores/ (live.ts, settings.ts)
    api/ (client.ts, ws.ts, types.ts)
    components/
      gauges/ (AnalogGauge.vue, Tachometer.vue, LinearBar.vue)
      charts/ (TimeSeries.vue, ScatterTempRpm.vue, Heatmap.vue, CurveEditor.vue, PwmRpmChart.vue, CompareChart.vue)
      ui/ (ModeSwitcher.vue, StatusLight.vue, EmergencyButton.vue, Card.vue)
    views/
      Cockpit.vue, Live.vue, Analysis.vue, Learn.vue, Compare.vue, Manual.vue, Events.vue, Settings.vue
deploy/
  fancontrol.service           # systemd unit
  install.sh                   # creates venv in /opt/fancontrol, builds/copies frontend, enables service
README.md
```

---

## 3. Hardware interface (R720 specifics)

All commands are executed with `asyncio.create_subprocess_exec` (never shell=True),
with a timeout (default 5 s). Every failure is reported up, never swallowed.

### 3.1 Fan control (IPMI raw)
| Action | Command |
|---|---|
| Enable manual control | `ipmitool raw 0x30 0x30 0x01 0x00` |
| Return to iDRAC auto | `ipmitool raw 0x30 0x30 0x01 0x01` |
| All fans to N % | `ipmitool raw 0x30 0x30 0x02 0xff 0xNN` |
| Single fan i (0-based, 0..5) to N % | `ipmitool raw 0x30 0x30 0x02 0x0i 0xNN` |

- Backend tracks whether manual mode is currently enabled to avoid re-sending.
- Only send a fan command when the value for that fan changed, or every 30 s as keep-alive.
- Fan index → sensor name mapping is assumed `i -> "Fan{i+1}"` but is **verified
  during Learn mode** (command fan i, see which RPM sensor responds) and stored.

### 3.2 Sensors
- **Per-socket CPU temperature (primary, fast, 1 °C):** read `/sys/class/hwmon/hwmon*/`
  where `name == "coretemp"`; for each, find the `temp*_label == "Package id N"` and read
  `temp*_input` (millidegrees). Socket = N. Read directly from sysfs (no subprocess). Also
  record max core temp per socket.
- **IPMI temps:** `ipmitool sdr type temperature` → "Inlet Temp", "Exhaust Temp", and the
  two unnamed "Temp" rows (CPU1, CPU2 in order). Used as fallback if coretemp is missing.
- **Fan RPM:** `ipmitool sdr type fan` → rows like `Fan1 RPM | 30h | ok | 7.1 | 3840 RPM`.
  Parse robustly (regex on name + number + "RPM"); handle "Fan1" and "Fan1 RPM" naming.
- **Power:** `ipmitool sdr type current` row "Pwr Consumption" (Watts); fallback
  `ipmitool dcmi power reading`.
- **CPU load:** `psutil.cpu_percent(percpu=True)`; map cores to sockets via
  `/sys/devices/system/cpu/cpu*/topology/physical_package_id`; report per-socket load %.
- **Firmware check at startup:** `ipmitool mc info` → log firmware revision; if raw fan
  command returns an error, mark `fan_control_supported=false`, stay in iDRAC auto, show
  a banner in the dashboard.

### 3.3 Sampling cadence
- Fast loop (1 s): hwmon CPU temps, CPU load.
- Slow loop (default 3 s, configurable): ipmitool fan RPM, IPMI temps, power. (In-band
  `ipmitool sdr` can take 1–2 s on R720; never overlap calls — single IPMI lock.)
- Control loop (default 2 s): engine tick.

### 3.4 Mock backend (`hardware/mock.py`)
A realistic simulator so the whole stack runs on Windows:
- 2 sockets, 6 fans, hidden ground-truth influence matrix (e.g. fans 1–3 mostly cool CPU1,
  fans 4–6 mostly CPU2, with cross-coupling), ambient/inlet ~24 °C with slow drift.
- First-order thermal dynamics per socket: `dT/dt = (P_socket*R(airflow) + T_inlet - T)/tau`,
  airflow from weighted fan RPM; tau ≈ 30–60 s.
- PWM→RPM: `rpm = 1800 + 120*pct` roughly, with per-fan variation, lag ~2 s, noise.
- Synthetic workload generator (idle / bursts / sustained), plus an API hook to force load.
- Optional fault injection (fan failure, sensor timeout) for tests.
- Simulation time can run at 1x (default) or accelerated (config `sim_speed`).

---

## 4. Data model (SQLite)

```
samples(ts REAL, key TEXT, value REAL)            -- raw, 7 days retention
  keys: cpu{n}_temp, cpu{n}_core_max, cpu{n}_load, inlet_temp, exhaust_temp,
        fan{i}_rpm, fan{i}_cmd_pct, power_w, mode, noise_db
samples_1m(ts, key, avg, min, max)                -- 90 days
samples_1h(ts, key, avg, min, max)                -- 2 years
events(ts, level, source, message, data_json)     -- mode changes, safety trips, alerts
settings(key TEXT PRIMARY KEY, value_json TEXT)   -- runtime overrides from dashboard
models(id, created_ts, kind, data_json, active)   -- learned influence matrix, fits
experiments(id, name, started_ts, ended_ts, config_json, results_json)
```
- Indices on `(key, ts)`. Wide-to-long is fine; batch inserts once per second.
- Rollups computed by a background task every minute / hour. Retention prune daily.
- Query API picks the resolution automatically by range (≤2 h raw, ≤3 d 1m, else 1h),
  with server-side downsampling to ≤ 2000 points per series.

---

## 5. Control engine

Priority order each tick (highest wins):
1. **Safety** (`safety.py`)
2. **Emergency** (if active)
3. **Active mode** (Optimized / Curve / Manual / Learn / iDRAC Auto)

### 5.1 Safety rules (non-negotiable, all thresholds configurable)
- `max_cpu_temp >= auto_at (75)` → iDRAC auto; release only when `<= back_at (68)`, then
  ease down from 35 % (same as bash script).
- `max_cpu_temp >= emergency_at (85)` → all fans 100 %.
- Stale data: no valid CPU temp for `stale_after_s (10)` → iDRAC auto.
- ipmitool failures: 3 consecutive fan-command failures → iDRAC auto + error event.
- Fan failure: commanded ≥ 20 % but RPM < 300 for 10 s → event + emergency on remaining fans.
- Global floor `min_pct (15)`, ceiling 100; slew limits `up_step (5)`, `down_step (3)` per tick
  apply to every non-emergency mode.
- Process exit (normal, SIGTERM, SIGINT, crash via try/finally + atexit) → iDRAC auto.
- Safety trips create events and are shown prominently in the UI.

### 5.2 Modes
- **iDRAC Auto:** hand control to iDRAC; just observe.
- **Curve:** port of `fan-control.sh`: default curve `45:18 55:22 65:26 70:36 74:48`,
  piecewise-linear on max CPU temp, global % to all fans. Curve editable in UI.
- **Manual:** global % or per-fan %. Auto-reverts to previous mode after `manual_timeout_min
  (60)`; safety still active.
- **Emergency Cool:** all fans 100 % until explicitly released (UI button / API).
- **Learn:** profiling state machine (5.3). Aborts to Curve on any safety trip.
- **Optimized:** model-based (5.4, 5.4a). Always enterable: without a usable model it
  follows the Curve (and probes fans) and says so in status.

### 5.3 Learn mode (system identification)
Run under steady load (optionally user starts `stress-ng`; UI tells them; mock can force load).
1. Baseline: all fans at `base_pct (30)` until CPU temps are steady
   (slope < 0.05 °C/s over 60 s, max wait 10 min).
2. For each fan i: raise fan i to `base+step (30+30)`, others at base; hold until steady
   (max 6 min); record per-socket ΔT_ss and fit first-order step response
   (gain K, time constant tau, dead time) via scipy `curve_fit`. Return to baseline, settle.
3. Also sweep global % (20,30,...,100) to fit each fan's PWM→RPM curve
   (`rpm = a + b*pct + c*pct^2`) and verify fan-index→sensor mapping.
4. Result: influence matrix `G[socket][fan]` (°C per %, negative), time constants, PWM→RPM
   fits, timestamp, ambient conditions → stored in `models` table and set active.
- Progress (step, %, ETA, live partial matrix) streamed to UI. Can be cancelled.

### 5.4 Optimized mode
Every control tick:
- Predict steady-state temp per socket: `T_pred = T_now + G·(u - u_now) + d` where `d` is the
  disturbance term from load change (estimated online).
- Target per socket: `T_target = target_idle (55)` at low load, ramping to `target_load (68)`
  at high load (configurable), always < `auto_at - margin`.
- Solve: minimize `Σ noise_i(u_i)` subject to `T_pred_s <= T_target_s` for all sockets,
  `min_pct <= u_i <= 100`, where `noise_i(u) = 50*log10(rpm_i(u))` (relative dB proxy);
  combined noise = `10*log10(Σ 10^(noise_i/10))`. Use `scipy.optimize.minimize(SLSQP)`, warm
  started from the previous solution; if it fails, fall back to uniform % that satisfies the
  constraint.
- **PI trim** on the error `T_meas - T_target` per socket (anti-windup) added through G's
  pseudo-inverse to correct model error.
- **Online adaptation:** recursive least squares (forgetting factor 0.995) on G using
  residuals; only update when excitation is sufficient; clamp to sane bounds; expose
  model confidence. If confidence low → blend toward Curve output.
- Respect slew limits and hysteresis (don't change a fan for < 1 % deltas).
- Expose per-tick diagnostics: predicted temps, targets, solver status, noise estimate.

(As built: a disturbance observer replaced the PI trim and RLS; see `modes/optimized.py`.)

### 5.4a Fan contribution model and governor (Dec 2026)
- **Model** (`model/contrib.py`), per socket:
  `T − T_inlet = a + b·load + Σ g_i · 1000/rpm_i`, g_i ≥ 0, b ≥ 0. Regressors are low-pass
  filtered with τ (grid 45–180 s, best fit). Bounded least squares (`lsq_linear`) on all raw
  history; samples within 5 min after a gap > 60 s are not fitted. 90 % intervals from a
  10-min block bootstrap (100 rounds). PWM→RPM per fan from rows with a steady command.
- **Usable** when ≥ 120 rows, 15 % → 100 % predicted effect per CPU in [2, 30] °C and
  residual SD ≤ 4 °C. Refit every 10 min (engine background task, worker thread); stored as
  `models.kind = 'contrib'` (newest 20 kept), never as the active step-test model.
- **Governor:** Optimized uses the contribution model when usable, else the Learn model, else
  the Curve. Constraint `c + h(u) ≤ target` with analytic Jacobian. Priority presets
  (`optimizer.priority`): quiet 65/70, balanced 60/68, performance 52/65, custom.
- **Probing:** with every CPU ≥ 3 °C below target, one fan +`probe_amp_pct` (20) for `probe_s`
  (360 s), then `probe_rest_s` (360 s) rest. Fan with widest interval first, never the same fan
  twice in a row; stops near target (−1 °C) and when all intervals < 25 % of the smallest
  per-CPU total.
- **Exhaust guard:** exhaust − inlet > `exhaust_rise_max` (20 °C) → every fan ≥ curve duty.
- API: `GET /api/contrib`, `POST /api/contrib/refit`. UI: Fans page.

### 5.5 Experiments (A/B comparison)
- An experiment runs a list of arms (e.g. iDRAC Auto, Curve, Optimized), each for N minutes
  (default 20), optionally repeated/interleaved. Records per-arm: avg/p95/max CPU temp per
  socket, avg RPM per fan, avg noise proxy, avg power, time above target, # safety trips.
- Results persisted in `experiments`; UI shows side-by-side.

### 5.6 Alerts
Optional webhook URL in config (generic JSON POST; also works for Discord/ntfy-style URLs).
Triggered on safety trips, fan failure, emergency, ipmitool errors. Rate-limited.

---

## 6. API

REST (prefix `/api`):
- `GET  /status` — mode, safety state, fan_control_supported, current readings, model info, version
- `GET  /history?keys=a,b&from=&to=&res=auto` — time series
- `GET  /scatter?x=cpu0_temp&y=fan0_rpm&from=&to=` — paired samples for scatter plots
- `POST /mode` `{mode, params}` — switch mode (idrac_auto|curve|manual|optimized|learn)
- `POST /manual` `{global_pct?|fans:[...]}`
- `POST /emergency` `{active: bool}`
- `GET/PUT /settings` — thresholds, curve, targets, intervals
- `GET  /model`, `GET /models`, `POST /models/{id}/activate`
- `POST /learn/start`, `POST /learn/cancel`, `GET /learn/status`
- `GET/POST /experiments`, `GET /experiments/{id}`, `POST /experiments/{id}/cancel`
- `GET  /events?level=&limit=`
- `POST /sim/load` `{socket, pct}` (mock backend only)
- `GET  /metrics` — Prometheus text format (root path, not `/api`)

WebSocket `/ws`: server pushes a `tick` message every second:
`{ts, mode, safety, cpu:[{temp,core_max,load,target,pred}], inlet, exhaust, power_w,
fans:[{rpm,cmd_pct}], noise_db, learn?:{...}, experiment?:{...}}` plus `event` messages.
Client auto-reconnects with backoff.

All request/response bodies are pydantic models; generate matching TS types in
`frontend/src/api/types.ts` by hand.

---

## 7. Dashboard (Vue 3 + D3)

Visual direction: **Porsche instrument cluster** — dark carbon/graphite background,
crisp white tick marks, red-line zones, amber/red warning lights, a monospaced numeric
font (e.g. "JetBrains Mono" / "Orbitron" for numerals, "Inter" for UI). Smooth needle
animations with D3 transitions. Responsive (works on a phone), dark theme default with
light toggle.

Pages:
1. **Cockpit** — centre: large dual analog gauges for CPU1/CPU2 temp (green/amber/red zones
   at target / auto_at / emergency_at, target marker, predicted-temp ghost needle). Around
   them: six fan tachometers (RPM, commanded % arc), inlet/exhaust/ΔT, power W, noise dB,
   mode switcher, warning lights (SAFETY, FAN FAIL, STALE, AUTO, EMERG), big Emergency
   button.
2. **Live** — synchronized zoomable D3 time series: CPU temps (+ targets), fan RPM, fan %,
   power, inlet/exhaust. Range presets 5m/1h/6h/24h/7d, brush-to-zoom, crosshair tooltip
   shared across charts, mode-change annotations.
3. **Analysis** — temp-vs-RPM scatter (colored by load, regression line per mode), PWM→RPM
   curves per fan, fan→socket influence heatmap (from active model), fan curve editor with
   draggable points (saves to settings), model confidence.
4. **Learn** — start/cancel, explanation, progress & ETA, live partial heatmap, step response
   chart, model history with activate button.
5. **Compare** — create experiment (arms, duration), progress, results table + grouped bar
   charts + overlaid temp/RPM traces per arm; past experiments list.
6. **Manual** — global slider and six per-fan sliders, live RPM feedback, timeout countdown.
7. **Events** — filterable log.
8. **Settings** — all thresholds/targets/intervals/webhook with validation.

Global: top bar with connection status, current mode chip, safety banner;
"fan control unsupported" banner if firmware blocks raw commands; mock-mode badge.

---

## 8. Config (`config.example.toml`)

```toml
[server]   host = "0.0.0.0"; port = 8080
[hardware] backend = "mock"   # "ipmi" on the real R720
           ipmitool = "ipmitool"; fan_count = 6; socket_count = 2
           sim_speed = 1.0
[intervals] fast_s = 1; slow_s = 3; control_s = 2
[safety]   auto_at = 75; back_at = 68; emergency_at = 85; stale_after_s = 10
           min_pct = 15; up_step = 5; down_step = 3
[curve]    points = "45:18 55:22 65:26 70:36 74:48"
[optimizer] target_idle = 55; target_load = 68; margin = 4
[manual]   timeout_min = 60
[storage]  path = "/var/lib/fancontrol/fancontrol.db"
[alerts]   webhook_url = ""
[startup]  mode = "curve"
```

---

## 9. Quality bar
- Typed Python (mypy-friendly), docstrings and comments explaining *why* on non-obvious logic.
- pytest suite using the mock backend: curve interpolation, slew limits, every safety rule,
  learn mode recovers the simulator's hidden influence matrix within tolerance, optimizer
  satisfies constraints and is quieter than curve in the simulator, storage rollups.
- Frontend: `npm run build` must succeed with no TS errors.
- Everything must run on Windows with `backend = "mock"`:
  `cd backend; python -m venv .venv; .venv\Scripts\pip install -e .[dev]; python -m fancontrol --config config.example.toml`
  and `cd frontend; npm install; npm run dev` (Vite proxies `/api` and `/ws` to :8080).

## 10. Build phases
1. Backend core: config, hardware (ipmi + mock), collector, storage, safety, engine, modes
   idrac_auto/curve/manual/emergency, tests.
2. API + WebSocket + metrics + events + alerts.
3. Frontend shell, Cockpit, Live, Manual, Events, Settings.
4. Learn mode + thermal/acoustic models + Analysis & Learn pages.
5. Optimized mode + experiments + Compare page.
6. Deploy (systemd, install.sh), README, final polish.
