// Hand-written mirrors of the backend's JSON (see backend/fancontrol/engine.py and api/routes.py).

export type ModeName = 'idrac_auto' | 'curve' | 'manual' | 'optimized' | 'learn' | 'emergency'

export interface CpuReading {
  temp: number | null
  core_max: number | null
  load: number
  /** Optimizer target for this socket (optimized mode only). */
  target: number | null
  /** Optimizer's predicted steady-state temperature. */
  pred: number | null
}

export interface FanTick {
  rpm: number
  /** Commanded duty; null while iDRAC owns the fans. */
  cmd_pct: number | null
}

export interface LearnStatus {
  state: 'idle' | 'running' | 'done' | 'aborted' | 'analyzing' | 'complete' | 'failed'
  message: string
  phase: string | null
  fan: number | null
  progress: number
  elapsed_s: number
  estimate_s: number
  partial_G: (number | null)[][]
}

export type Priority = 'quiet' | 'balanced' | 'performance' | 'custom'

export interface ProbeStatus {
  /** off | resting | probing | waiting for thermal headroom | resolved */
  state: string
  /** Fan index being probed (0-based), null when not probing. */
  fan: number | null
  remaining_s: number
  counts: number[]
}

export interface OptimizerInfo {
  solver?: string
  confidence?: number
  offset?: number[]
  t_ss_now?: number[]
  pred_err?: number[]
  checks?: number
  model_id?: number | null
  /** Model governing the fans: contribution (statistical), thermal (Learn), or none (curve). */
  plant?: 'contrib' | 'thermal' | null
  contrib_id?: number | null
  priority?: Priority
  target_idle?: number
  target_load?: number
  exhaust_rise?: number | null
  probe?: ProbeStatus
}

export interface SocketFit {
  a: number
  b: number
  g: number[]
  g_lo: number[]
  g_hi: number[]
  r2: number
  resid_sd: number
}

export interface ContribModel {
  sockets: number
  fans: number
  tau_s: number
  fits: SocketFit[]
  rpm_fit: number[][]
  exhaust_rise_p50: number | null
  n_rows: number
  span_h: number
  fitted_ts: number
}

export interface TradeoffPoint {
  pct: number
  temps: number[]
  noise_db: number
}

export interface ContribPayload {
  model: ContribModel | null
  contrib_id: number | null
  /** Why the model cannot govern yet (null = usable). */
  usable_reason: string | null
  plant: 'contrib' | 'thermal' | null
  probe: ProbeStatus
  probe_enabled: boolean
  /** [socket][fan] share of that CPU's fan cooling. */
  shares?: number[][]
  ci_width?: number[]
  tradeoff: TradeoffPoint[]
}

export interface ExperimentProgress {
  id: number
  name: string
  arm: string
  repeat: number
  index: number
  total: number
  arm_remaining_s: number
  progress: number
}

export interface Tick {
  ts: number
  mode: ModeName
  safety: string[]
  cpu: CpuReading[]
  inlet: number | null
  exhaust: number | null
  power_w: number | null
  fans: FanTick[]
  noise_db: number | null
  stale: string[]
  note: string | null
  manual_remaining_s?: number | null
  learn?: LearnStatus
  optimized?: OptimizerInfo
  experiment?: ExperimentProgress
}

export interface EventMsg {
  type: 'event'
  ts: number
  source: string
  message: string
  data: Record<string, unknown> | null
}

export interface Status {
  mode: ModeName
  requested_mode: ModeName
  /** Mode Manual returns to on timeout / leave. */
  manual_previous: ModeName
  note: string | null
  safety: string[]
  last_trip: string | null
  mode_codes: Record<string, number>
  safety_codes: Record<string, number>
  fan_control_supported: boolean
  is_mock: boolean
  fan_count: number
  socket_count: number
  readings: Tick
}

export interface SafetyConfig {
  auto_at: number
  back_at: number
  emergency_at: number
  stale_after_s: number
  fan_stale_after_s: number
  ipmi_retry_s: number
  min_pct: number
  up_step: number
  down_step: number
}

export interface AppConfig {
  server: { host: string; port: number }
  hardware: { backend: string; fan_count: number; socket_count: number; sim_speed: number }
  intervals: { fast_s: number; slow_s: number; control_s: number }
  safety: SafetyConfig
  curve: { points: string }
  optimizer: {
    priority: Priority
    target_idle: number
    target_load: number
    margin: number
    probe: boolean
    probe_amp_pct: number
    probe_s: number
    probe_rest_s: number
    exhaust_rise_max: number
  }
  manual: { timeout_min: number }
  storage: { path: string }
  alerts: { webhook_url: string }
  startup: { mode: ModeName }
}

export interface SettingsResponse {
  config: AppConfig
  base: AppConfig
  overrides: Record<string, Record<string, unknown>>
}

export interface HistorySeries {
  key: string
  points: [number, number][]
}

export interface EventRow {
  ts: number
  level: string
  source: string
  message: string
  data_json?: string | null
}

export interface StepFit {
  gain: number
  tau_s: number | null
  dead_s: number | null
  delta_c: number
  r2: number | null
  timed_out?: boolean
}

export interface ThermalModel {
  sockets: number
  fans: number
  G: number[][]
  tau_s: number[]
  base_pct: number
  rpm_fit: number[][]
  fan_map: number[]
  created_ts: number
  inlet_c: number | null
  quality: { warnings?: string[]; load_std?: number; mean_load?: number | null; duration_s?: number }
  steps: StepFit[][]
}

export interface ModelRow {
  id: number
  created_ts: number
  kind: string
  active: boolean
  data: ThermalModel
}

export interface ModelSummary {
  id: number
  created_ts: number
  kind: string
  active: boolean
  G: number[][] | null
  quality: ThermalModel['quality'] | null
}

export interface ArmSpec {
  mode: 'idrac_auto' | 'curve' | 'optimized'
  minutes: number
}

export interface ExperimentSpec {
  name: string
  arms: ArmSpec[]
  repeats: number
  settle_frac: number
  sim_load_pct: number | null
}

export interface ArmStats {
  mode: string
  repeat: number
  started_ts: number
  ended_ts: number
  samples: number
  cpu: { avg: number | null; p95: number | null; max: number | null; above_target_frac: number | null }[]
  fan_rpm_avg: (number | null)[]
  noise_db_avg: number | null
  power_w_avg: number | null
  inlet_avg: number | null
  safety_frac: number | null
}

export interface ModeSummary {
  cpu_avg: number | null
  cpu_max: number | null
  noise_db: number | null
  power_w: number | null
  rpm_avg: number | null
  safety_frac: number | null
}

export interface Experiment {
  id: number
  name: string
  started_ts: number
  ended_ts: number | null
  config: ExperimentSpec
  results: {
    status?: 'running' | 'done' | 'cancelled' | 'failed'
    reason?: string
    target_c?: number
    arms?: ArmStats[]
    summary?: Record<string, ModeSummary>
  }
}
