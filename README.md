# Dell R720 Intelligent Fan Controller

Statistics-based fan control for a Dell PowerEdge R720 (iDRAC7, 6 fans, 2 sockets).
It learns **which fan cools which CPU**, then runs the **quietest fan mix that keeps
each CPU at its target**, with a live instrument-cluster dashboard.

`fan-control.sh` (the original bash curve) is kept unchanged and is installed as an
automatic fallback service.

---

## Features

| Area | What you get |
|---|---|
| Modes | iDRAC auto · Curve (same maths as `fan-control.sh`) · **Optimized** (model-based) · Manual (auto-revert) · Learn · Emergency (100 %) |
| Fan model | **Statistical contribution model** fitted from normal operating data: how much each fan cools each CPU, with 90 % confidence intervals; short one-fan probes separate fans that normally move together. Optional Learn step test. |
| Optimizer | Quietest per-fan mix that holds the CPU target: fans that barely cool a hot CPU stay at minimum. **Priority presets** Quiet / Balanced / Performance. Curve envelope, exhaust-air guard, falls back to the curve when predictions are unreliable |
| Safety | Stale data, over-temperature, IPMI failure and fan failure overrides; slew limits; min duty; fail-safe on crashes; restore iDRAC auto on every exit path |
| Dashboard | Cockpit (analog gauges, priority selector), Live (synced zoomable charts), Analysis (temp-vs-RPM scatter, PWM→RPM, influence heatmap, curve editor), Fans (contribution matrix, probing, noise-vs-temperature chart), Learn, Compare (A/B experiments), Manual, Events, Settings; dark/light, mobile |
| Ops | SQLite history with rollups, Prometheus `/metrics`, webhook alerts, systemd units |

## Safety design (read this first)

Priority order, evaluated every control tick (2 s), before any mode runs:

1. **No fresh CPU temperature** (older than `stale_after_s`) → iDRAC auto.
2. **Any CPU ≥ `emergency_at`** (85 °C) → all fans 100 %.
3. **Any CPU ≥ `auto_at`** (75 °C) → iDRAC auto until all CPUs ≤ `back_at` (68 °C).
4. **Repeated IPMI command failures** → iDRAC auto, retry after `ipmi_retry_s`.
5. **Fan stalled** while commanded → 100 %. **Fan data stale** while we own the fans → iDRAC auto.
6. Mode output is clamped to `min_pct` and slew-limited (`up_step` / `down_step`).

Fail-safes outside the loop:

- Two consecutive control-loop exceptions → iDRAC auto.
- Process exit (normal, signal, crash) → iDRAC auto via lifespan shutdown, `atexit`,
  and systemd `ExecStopPost=ipmitool raw 0x30 0x30 0x01 0x01`.
- Service crash-looping → systemd starts `fancontrol-fallback.service` (the original bash curve).
- Settings are validated (ranges, ordering, cross-checks) before they are stored; a bad
  value is rejected at the API instead of crashing the loop.
- The optimizer is never quieter than the curve while its prediction confidence is < 50 %,
  a CPU is more than 4 °C over target, or the exhaust air is more than
  `exhaust_rise_max` (20 °C) above inlet (protects DIMMs, RAID and NICs, which have no
  sensor here).

## Quick start on Windows (simulator)

Needs Python ≥ 3.11 and Node ≥ 20.

```powershell
# Backend (mock hardware, thermal simulator)
cd backend
python -m venv .venv
.venv\Scripts\pip install -e .[dev]
.venv\Scripts\python -m fancontrol --config config.example.toml
```

```powershell
# Dashboard: dev server with hot reload on http://localhost:5173 (proxies /api and /ws to :8080)
cd frontend
npm install
npm run dev
```

Or build once (`npm run build`) and open http://localhost:8080 — the backend serves `frontend/dist`.

Tips:

- Set `sim_speed = 20.0` in a copy of the config to make the simulator 20× faster
  (Learn with min/max settle 30/45 s then finishes in ~13 min). Learn timers use
  wall-clock time, so at 20× the learned time constants look ~20× shorter (clamped
  to 10 s) and the gains are noisier (few samples per phase). This is only a UI demo;
  the accuracy figures come from the 1× tests.
- Manual page → *Simulator workload* fixes the simulated CPU load.
- If `npm install` fails with `UNABLE_TO_VERIFY_LEAF_SIGNATURE` (antivirus/proxy TLS
  inspection), run `$env:NODE_USE_SYSTEM_CA = "1"` first so Node trusts the Windows
  certificate store. Do not disable `strict-ssl`.

Tests:

```powershell
cd backend; .venv\Scripts\python -m pytest -q
cd frontend; npm run build      # includes vue-tsc type check
```

## Install on the R720 (Linux, in-band IPMI)

```bash
# The built dashboard (frontend/dist) is committed, so the server needs no Node.js.
git clone https://github.com/bisudw/Dell_idRAC_Fan_Optimizer.git
cd Dell_idRAC_Fan_Optimizer
sudo ./deploy/install.sh
```

**Update:** `git pull && sudo ./deploy/install.sh`. Code, dashboard and Python
packages are replaced; the database is kept. If your `/etc/fancontrol/config.toml`
differs from the new default, the installer shows the diff and asks
*Replace config with the new default? (yes/no)*. **yes** backs up your file as
`config.toml.bak-<date>` and installs the new default; **no** keeps your config.

One Python service on port 8080 serves the dashboard, the REST API (`/api`),
the WebSocket (`/ws`) and Prometheus metrics (`/metrics`). After changing the
frontend, run `npm run build` and commit `frontend/dist`.

The installer:

- Installs `ipmitool` and the Python venv.
- Loads `ipmi_si`, `ipmi_devintf` and `coretemp`.
- Probes raw fan control.
- Copies everything to `/opt/fancontrol`.
- Writes `/etc/fancontrol/config.toml` with `backend = "ipmi"`. An existing config is kept.
- Enables `fancontrol.service`.

The dashboard runs on `http://<server>:8080/`. There is no authentication, so keep it on a trusted LAN.

```bash
journalctl -u fancontrol -f              # live log
systemctl stop fancontrol                # stop → fans return to iDRAC auto
systemctl start fancontrol-fallback      # run the original bash curve instead
ipmitool raw 0x30 0x30 0x01 0x01         # emergency: give fans back to iDRAC by hand
```

> iDRAC7 firmware **3.30.30.30 and later blocks raw fan commands**. The installer
> detects this; the dashboard then shows a banner and runs monitor-only.

## First run: the fan model learns by itself

Switch to **Optimized** and pick a priority (Cockpit or **Fans** page). Nothing else is
needed:

1. The contribution model fits from the stored history about a minute after start and
   again every 10 minutes (all raw history, 7 days by default; a few CPU-seconds in a
   worker thread). About 25 minutes of data is enough for a first model.
2. Until a model passes its checks, Optimized follows the curve. Checks: at least 2 °C
   and at most 30 °C predicted effect from 15 % → 100 % fans per CPU, scatter ≤ 4 °C.
3. With thermal headroom (every CPU ≥ 3 °C below target), Optimized **probes**: one
   fan +20 % for 6 min, then 6 min rest. The least certain fan goes first. A probe
   stops at once if a CPU comes within 1 °C of target. Probing stops when every fan
   is resolved; turn it off on the Fans page or in Settings.
4. The **Fans** page shows which fan cools which CPU (share + 90 % interval), the
   probe status, and the predicted noise-vs-temperature line.

### Optional: Learn step test

A controlled step test gives a linear model. Optimized uses it only while no
contribution model is usable.

1. Run a **steady CPU load of about 50–70 %** (e.g. `stress-ng --cpu 0 --cpu-load 60`).
   At idle the fans move the CPU temperature by less than the 1 °C sensor step, and
   the model is flagged unusable. Keep the step size at 20 % or more.
2. Open **Learn** and start with the defaults (base 30 %, step 30 %, settle 240–600 s).
   It takes about 1.5 h on the real machine. All safety rules stay active; a safety
   override aborts the run. Learn measures the CPU rise **above inlet** (low-passed),
   so room/AC temperature swings do not show up as fake fan effects.
3. A quality gate checks the result: load too low, step too small, strongest fan
   moving a CPU by < 1.5 °C, a fan that seems to *heat* a CPU (noise), or reference
   drift > 1 °C around a step. Each failure is a warning. When the model is clean,
   the controller switches to **Optimized** automatically; with warnings it stays on
   Curve and you decide. Learn ends its RPM sweep at low duty, so it finishes quiet.
4. Use **Compare** to run Curve vs Optimized A/B (e.g. 2 × 20 min, repeats 2) and
   check noise, temperatures and power side by side.

## How the optimizer works (short)

- **Contribution model** (per CPU, fitted by bounded least squares, g ≥ 0):
  `T − T_inlet = a + b·load + Σ gᵢ · 1000/rpmᵢ`. The regressors are low-pass filtered
  with the fitted time constant. 1000/rpm is the air energy balance (temperature rise =
  heat / airflow). It has strong diminishing returns: 4000 → 5000 rpm cools about 5×
  more than 9000 → 14000 rpm. On the first real R720 it fitted better than a
  power law and predicted both ends of the measured range (23 % → 15 %: +4.6/+5.1 °C
  predicted, +5.0/+4.4 °C measured). A fan with a small gᵢ for the hot CPU is not
  sped up for it. A 10-minute block bootstrap gives the 90 % intervals.
- **Steady state:** `T_ss = c + h(u)`, where `h` is the fan term of the model (or `G·u`
  from Learn) and `c` is an offset tracked online by a disturbance observer. The
  observer absorbs load, inlet temperature and model error. A refit shifts `c` so
  that the commanded duty does not jump.
- **Target:** per socket, from the idle target at ≤ 10 % load to the load target at
  ≥ 70 % load, capped at `auto_at − margin`. Priority presets (idle / load):
  **Quiet** 65 / 70 °C, **Balanced** 60 / 68 °C, **Performance** 52 / 65 °C,
  **Custom** = `target_idle` / `target_load`.
- **Solve:** minimise Σ(rpm/1000)^5, a loudness proxy that heavily penalises one fast
  fan, subject to `c + h(u) ≤ target` and `min_pct ≤ u ≤ 100` (SLSQP).
- **Validate:** each prediction is checked about 120 s later, only while the observer
  offset is settled (so a load step is not blamed on the model). If predictions
  miss, Optimized follows the curve exactly until confidence recovers to 65 %.
- **Curve envelope:** with every CPU more than 2 °C below target, Optimized is never
  louder than the curve; it may only be louder when a CPU actually needs cooling.
- **Robust to model error:** the observer offset works like integral action. Tests
  run with fan gains 3× too strong and 3× too weak still hold the target; a bad model
  costs noise, not cooling. The safety layer (auto/emergency) is independent of it.

In the simulator it runs **2–5 dB quieter than the curve** at the same or lower temperatures.

Model fitted on 5 h of the first real R720's data (Dec 2026), solver output:

| State | Priority | Fans 1–6 (%) | CPU1 / CPU2 | Noise* |
|---|---|---|---|---|
| idle | curve (23 % all) | 23 23 23 23 23 23 | 54.9 / 58.3 °C | 45.2 dB |
| idle | Quiet | 15 15 15 15 15 15 | 60 / 64 °C | 39.3 dB |
| idle | Balanced | 15 15 15 15 **22** 15 | 60 / 60 °C | 40.6 dB |
| 60 % load | Quiet | 15 19 27 16 15 17 | 69.2 / 66.4 °C | 42.7 dB |
| 60 % load | Balanced | 15 26 33 22 15 19 | 66.7 / 65.9 °C | 45.8 dB |

Balanced at idle raises only fan 5, the fan that cools CPU2. −6 dB is about a third
less loudness.

\* Relative noise proxy from RPM.

## System load

Measured: ~0.3 % of one CPU core and ~60 MB RAM.

| Activity | Default rate |
|---|---|
| CPU temps (coretemp sysfs, no process) | 1 s |
| ipmitool fan / temp / power reads (3 short processes) | 5 s (`intervals.slow_s`) |
| Safety check + fan decision | 2 s |
| History stored (24 values) | 10 s (`storage.persist_s`) |
| Disk commit (one batch) | 30 s (`storage.flush_s`) |
| Fan contribution model refit (worker thread, a few CPU-seconds) | 10 min |

Database: ~17 MB/day, levels off at ~0.4 GB (raw 7 days, 1-min averages 90 days,
1-h averages 2 years). Safety events are written immediately, not batched.

## Configuration

See [`backend/config.example.toml`](backend/config.example.toml). Most values can
also be changed live on the **Settings** page. Those changes are stored as overrides
in the database and validated against the file config.

## API

- REST under `/api`: `status`, `history`, `scatter`, `mode`, `manual`, `emergency`,
  `settings`, `events`, `learn/*`, `model`, `models`, `contrib` (fan contribution
  model, probe status, trade-off), `contrib/refit`, `experiments`, `sim/load`.
- WebSocket `/ws`: a 1 Hz `tick` plus `event` messages.
- Prometheus metrics at `/metrics`.

Full description: [`docs/SPEC.md`](docs/SPEC.md).

## Layout

```
fan-control.sh        original bash controller (unchanged; fallback service)
backend/fancontrol/   FastAPI app, engine, safety, modes, models, storage
backend/tests/        pytest suite (mock hardware)
frontend/             Vue 3 + Vite + TypeScript + Tailwind + D3 dashboard
deploy/               systemd units and install.sh
docs/SPEC.md          design spec
```
