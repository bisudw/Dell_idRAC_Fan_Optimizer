// Temperature colouring shared by gauges, chips and charts.
import type { SafetyConfig } from '@/api/types'

export const DEFAULT_SAFETY: SafetyConfig = {
  auto_at: 75, back_at: 68, emergency_at: 85, stale_after_s: 10, fan_stale_after_s: 30,
  ipmi_retry_s: 60, min_pct: 15, up_step: 5, down_step: 3,
}

/** 'ok' below target, 'warn' up to auto_at, 'hot' beyond. */
export function tempLevel(t: number | null | undefined, target: number, s: SafetyConfig): 'ok' | 'warn' | 'hot' | 'none' {
  if (t === null || t === undefined) return 'none'
  if (t >= s.auto_at) return 'hot'
  if (t > target) return 'warn'
  return 'ok'
}

export const LEVEL_TEXT: Record<string, string> = {
  ok: 'text-ok', warn: 'text-warn', hot: 'text-hot', none: 'text-muted',
}
