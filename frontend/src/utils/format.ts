// Formatting helpers and shared mode/flag metadata.
import type { ModeName } from '@/api/types'

export const fmt = (v: number | null | undefined, digits = 0, unit = ''): string =>
  v === null || v === undefined || Number.isNaN(v) ? '—' : `${v.toFixed(digits)}${unit}`

export function fmtDuration(s: number | null | undefined): string {
  if (s === null || s === undefined || !Number.isFinite(s)) return '—'
  s = Math.max(0, Math.round(s))
  const h = Math.floor(s / 3600)
  const m = Math.floor((s % 3600) / 60)
  const sec = s % 60
  return h ? `${h}h ${String(m).padStart(2, '0')}m` : `${m}:${String(sec).padStart(2, '0')}`
}

export const fmtTime = (ts: number) =>
  new Date(ts * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' })

export const fmtDateTime = (ts: number) =>
  new Date(ts * 1000).toLocaleString([], { month: 'short', day: '2-digit', hour: '2-digit', minute: '2-digit' })

export const MODES: { id: Exclude<ModeName, 'emergency'>; label: string; hint: string }[] = [
  { id: 'idrac_auto', label: 'iDRAC', hint: 'Dell firmware controls the fans' },
  { id: 'curve', label: 'Curve', hint: 'Temperature → duty curve (same as fan-control.sh)' },
  { id: 'optimized', label: 'Optimized', hint: 'Model-based: quietest duty that meets target' },
  { id: 'manual', label: 'Manual', hint: 'Fixed duty, auto-reverts after timeout' },
  { id: 'learn', label: 'Learn', hint: 'Step tests to learn which fan cools which CPU' },
]

export const MODE_LABEL: Record<string, string> = {
  idrac_auto: 'iDRAC Auto', curve: 'Curve', optimized: 'Optimized', manual: 'Manual',
  learn: 'Learning', emergency: 'Emergency',
}

/** Series colours for modes in comparisons and annotations. */
export const MODE_COLOR: Record<string, string> = {
  idrac_auto: '#8a929e', curve: '#46a0f5', optimized: '#2fbf71', manual: '#b48cf2',
  learn: '#f5a623', emergency: '#ee2d3c',
}

export const FLAG_LABEL: Record<string, string> = {
  ok: 'OK', stale: 'Stale data', emergency_temp: 'Emergency temp', auto_temp: 'Hot → iDRAC',
  ipmi_failure: 'IPMI failure', fan_failure: 'Fan failure',
}

/** Palette for per-fan / per-socket series. */
export const SERIES = ['#46a0f5', '#f5a623', '#2fbf71', '#e45bd0', '#9b8cf2', '#3fd0c9', '#ee2d3c', '#c9d14b']
