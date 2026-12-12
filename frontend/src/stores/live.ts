// Central live state: WebSocket ticks, status, effective config, toasts, theme.
import { defineStore } from 'pinia'
import { computed, ref, shallowRef } from 'vue'
import { api, ApiError } from '@/api/client'
import { connectLive, type LiveSocket } from '@/api/ws'
import type { AppConfig, EventMsg, ModeName, Status, Tick } from '@/api/types'

/** Ticks kept in memory for sparklines and the cockpit trace (15 min at 1 Hz). */
const BUFFER = 900

export interface Toast {
  id: number
  kind: 'ok' | 'error' | 'info'
  text: string
}

export const useLive = defineStore('live', () => {
  const connected = ref(false)
  const status = ref<Status | null>(null)
  const config = ref<AppConfig | null>(null)
  const tick = shallowRef<Tick | null>(null)
  // shallowRef + replace-on-push keeps reactivity cheap for 900 nested objects.
  const history = shallowRef<Tick[]>([])
  const events = ref<EventMsg[]>([])
  const toasts = ref<Toast[]>([])
  const dark = ref(localStorage.getItem('theme') !== 'light')
  let sock: LiveSocket | null = null
  let toastId = 0

  const mode = computed<ModeName | null>(() => tick.value?.mode ?? status.value?.mode ?? null)
  const safety = computed(() => tick.value?.safety ?? ['ok'])
  const tripped = computed(() => !safety.value.includes('ok'))
  const fanCount = computed(() => status.value?.fan_count ?? tick.value?.fans.length ?? 6)
  const socketCount = computed(() => status.value?.socket_count ?? tick.value?.cpu.length ?? 2)

  function toast(text: string, kind: Toast['kind'] = 'info') {
    const id = ++toastId
    toasts.value.push({ id, kind, text })
    setTimeout(() => (toasts.value = toasts.value.filter((t) => t.id !== id)), kind === 'error' ? 8000 : 4000)
  }

  /** Run an API call; show its error as a toast and return undefined on failure. */
  async function attempt<T>(fn: () => Promise<T>, okText?: string): Promise<T | undefined> {
    try {
      const r = await fn()
      if (okText) toast(okText, 'ok')
      return r
    } catch (e) {
      toast(e instanceof ApiError ? e.message : String(e), 'error')
      return undefined
    }
  }

  async function refreshStatus() {
    const s = await attempt(() => api.status())
    if (s) {
      status.value = s
      if (!tick.value) tick.value = s.readings
    }
  }

  async function refreshConfig() {
    const s = await attempt(() => api.settings())
    if (s) config.value = s.config
  }

  /** Change some settings of one section, keeping every other dashboard override
   * (PUT /settings replaces the whole override set). */
  async function patchSettings(section: string, patch: Record<string, unknown>, okText?: string) {
    const s = await attempt(() => api.settings())
    if (!s) return undefined
    const overrides = { ...s.overrides, [section]: { ...(s.overrides[section] ?? {}), ...patch } }
    const r = await attempt(() => api.putSettings(overrides), okText)
    if (r) config.value = r.config
    return r
  }

  /** Rebuild the last BUFFER seconds of ticks from stored samples so traces are not
   * empty after a page load. Only fields that are persisted can be restored. */
  async function seedHistory() {
    const s = await attempt(() => api.status())
    if (!s) return
    const keys: string[] = []
    for (let i = 0; i < s.socket_count; i++) keys.push(`cpu${i}_temp`, `cpu${i}_load`)
    for (let f = 0; f < s.fan_count; f++) keys.push(`fan${f}_rpm`, `fan${f}_cmd_pct`)
    const to = Date.now() / 1000
    const r = await attempt(() => api.history(keys, to - BUFFER, to, BUFFER))
    if (!r) return
    const byTs = new Map<number, Tick>()
    const get = (ts: number): Tick => {
      let t = byTs.get(ts)
      if (!t) {
        t = {
          ts, mode: s.mode, safety: ['ok'], inlet: null, exhaust: null, power_w: null, noise_db: null, stale: [], note: null,
          cpu: Array.from({ length: s.socket_count }, () => ({ temp: null, core_max: null, load: 0, target: null, pred: null })),
          fans: Array.from({ length: s.fan_count }, () => ({ rpm: 0, cmd_pct: null })),
        }
        byTs.set(ts, t)
      }
      return t
    }
    for (const ser of r.series) {
      const m = /^(cpu|fan)(\d+)_(temp|load|rpm|cmd_pct)$/.exec(ser.key)
      if (!m) continue
      const idx = Number(m[2])
      for (const [ts, v] of ser.points) {
        const t = get(ts)
        if (m[1] === 'cpu' && t.cpu[idx]) {
          if (m[3] === 'temp') t.cpu[idx].temp = v
          else t.cpu[idx].load = v
        } else if (m[1] === 'fan' && t.fans[idx]) {
          if (m[3] === 'rpm') t.fans[idx].rpm = v
          else t.fans[idx].cmd_pct = v
        }
      }
    }
    const seeded = [...byTs.values()].sort((a, b) => a.ts - b.ts)
    // Live ticks that arrived while loading are newer; keep them at the end.
    const first = history.value[0]?.ts ?? Infinity
    history.value = [...seeded.filter((t) => t.ts < first), ...history.value].slice(-BUFFER)
  }

  function start() {
    if (sock) return
    applyTheme()
    refreshStatus()
    refreshConfig()
    seedHistory()
    sock = connectLive(
      (m) => {
        if (m.type === 'tick') {
          tick.value = m
          const h = history.value.length >= BUFFER ? history.value.slice(1) : history.value.slice()
          h.push(m)
          history.value = h
        } else if (m.type === 'event') {
          events.value = [m, ...events.value].slice(0, 100)
          if (m.source === 'mode') refreshStatus()
          if (m.source === 'learn') toast(m.message, 'info')
          if (m.source === 'safety') toast(m.message, m.message.startsWith('Cleared') ? 'ok' : 'error')
        }
      },
      (c) => {
        connected.value = c
        if (c) refreshStatus()
      },
    )
  }

  async function setMode(m: Exclude<ModeName, 'emergency'>, params: Record<string, unknown> = {}) {
    const r = await attempt(() => api.setMode(m, params))
    if (r) {
      if (r.note) toast(r.note, 'info')
      await refreshStatus()
    }
    return r
  }

  async function setEmergency(active: boolean) {
    const r = await attempt(() => api.emergency(active), active ? 'Emergency cooling ON' : 'Emergency cleared')
    await refreshStatus()
    return r
  }

  function applyTheme() {
    document.documentElement.classList.toggle('dark', dark.value)
  }

  function toggleTheme() {
    dark.value = !dark.value
    localStorage.setItem('theme', dark.value ? 'dark' : 'light')
    applyTheme()
  }

  return {
    connected, status, config, tick, history, events, toasts, dark,
    mode, safety, tripped, fanCount, socketCount,
    start, refreshStatus, refreshConfig, patchSettings, setMode, setEmergency, toggleTheme, toast, attempt,
  }
})
