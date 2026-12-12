// Thin typed wrapper around the REST API. Errors surface the backend's `detail` text.
import type {
  AppConfig, ContribPayload, EventRow, Experiment, ExperimentSpec, HistorySeries, LearnStatus, ModeName, ModelRow,
  ModelSummary, SettingsResponse, Status,
} from './types'

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message)
  }
}

async function req<T>(method: string, path: string, body?: unknown): Promise<T> {
  const res = await fetch(`/api${path}`, {
    method,
    headers: body !== undefined ? { 'Content-Type': 'application/json' } : undefined,
    body: body !== undefined ? JSON.stringify(body) : undefined,
  })
  if (!res.ok) {
    let msg = res.statusText
    try {
      const j = await res.json()
      // FastAPI: `detail` is a string (HTTPException) or a list (validation errors).
      msg = typeof j.detail === 'string' ? j.detail
        : Array.isArray(j.detail) ? j.detail.map((d: { loc?: unknown[]; msg: string }) =>
          `${(d.loc ?? []).slice(1).join('.')}: ${d.msg}`).join('; ')
          : JSON.stringify(j)
    } catch { /* keep statusText */ }
    throw new ApiError(res.status, msg)
  }
  return res.json() as Promise<T>
}

const qs = (o: Record<string, string | number | undefined | null>) =>
  new URLSearchParams(Object.entries(o).filter(([, v]) => v !== undefined && v !== null)
    .map(([k, v]) => [k, String(v)])).toString()

export const api = {
  status: () => req<Status>('GET', '/status'),
  history: (keys: string[], from_ts?: number, to_ts?: number, max_points = 1500) =>
    req<{ series: HistorySeries[] }>('GET', `/history?${qs({ keys: keys.join(','), from_ts, to_ts, max_points })}`),
  scatter: (x: string, y: string, c?: string, from_ts?: number, to_ts?: number, extra?: string[]) =>
    req<{ points: number[][] }>('GET', `/scatter?${qs({ x, y, c, from_ts, to_ts, extra: extra?.join(',') })}`),
  setMode: (mode: Exclude<ModeName, 'emergency'>, params: Record<string, unknown> = {}) =>
    req<{ ok: boolean; mode: ModeName; note: string | null }>('POST', '/mode', { mode, params }),
  manual: (body: { global_pct?: number; fans?: number[] }) => req<{ ok: boolean }>('POST', '/manual', body),
  emergency: (active: boolean) => req<{ ok: boolean }>('POST', '/emergency', { active }),
  settings: () => req<SettingsResponse>('GET', '/settings'),
  putSettings: (overrides: Record<string, Record<string, unknown>>) =>
    req<{ ok: boolean; config: AppConfig }>('PUT', '/settings', { overrides }),
  events: (level?: string, limit = 300) => req<{ events: EventRow[] }>('GET', `/events?${qs({ level, limit })}`),
  simLoad: (socket: number, pct: number | null) => req<{ ok: boolean }>('POST', '/sim/load', { socket, pct }),
  learnStart: (p: { base_pct: number; step_pct: number; min_settle_s: number; max_settle_s: number }) =>
    req<{ ok: boolean }>('POST', '/learn/start', p),
  learnCancel: () => req<{ ok: boolean }>('POST', '/learn/cancel'),
  learnStatus: () => req<LearnStatus & { active: boolean }>('GET', '/learn/status'),
  model: () => req<{ model: ModelRow | null }>('GET', '/model'),
  modelById: (id: number) => req<ModelRow>('GET', `/models/${id}`),
  models: () => req<{ models: ModelSummary[] }>('GET', '/models'),
  activateModel: (id: number) => req<{ ok: boolean }>('POST', `/models/${id}/activate`),
  contrib: () => req<ContribPayload>('GET', '/contrib'),
  contribRefit: () => req<ContribPayload>('POST', '/contrib/refit'),
  experiments: () => req<{ experiments: Experiment[]; running: unknown }>('GET', '/experiments'),
  experiment: (id: number) => req<Experiment>('GET', `/experiments/${id}`),
  startExperiment: (spec: ExperimentSpec) => req<{ ok: boolean; id: number }>('POST', '/experiments', spec),
  cancelExperiment: (id: number) => req<{ ok: boolean }>('POST', `/experiments/${id}/cancel`),
}
