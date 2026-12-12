<script setup lang="ts">
// Fan contribution model: which fan cools which CPU, learned from normal operating
// data (and short probes), how sure the statistics are, and what the noise /
// temperature trade-off looks like. Optimized mode uses this model to run fans that
// barely cool a CPU at minimum and to stop at the duty where more RPM stops helping.
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { api } from '@/api/client'
import type { ContribPayload } from '@/api/types'
import TradeoffChart from '@/components/charts/TradeoffChart.vue'
import Card from '@/components/ui/Card.vue'
import PrioritySelector from '@/components/ui/PrioritySelector.vue'
import { useLive } from '@/stores/live'
import { fmt, fmtDateTime, fmtDuration, SERIES } from '@/utils/format'

const live = useLive()
const data = ref<ContribPayload | null>(null)
const refitting = ref(false)
let timer: number | undefined

async function load() {
  const r = await live.attempt(() => api.contrib())
  if (r) data.value = r
}
onMounted(() => {
  load()
  timer = window.setInterval(load, 15000)
})
onUnmounted(() => window.clearInterval(timer))

async function refit() {
  refitting.value = true
  try {
    const r = await live.attempt(() => api.contribRefit(), 'Model refitted')
    if (r) data.value = r
  } finally {
    refitting.value = false
  }
}

async function toggleProbe() {
  const on = !(data.value?.probe_enabled ?? true)
  await live.patchSettings('optimizer', { probe: on }, on ? 'Probing enabled' : 'Probing disabled')
  await load()
}

const m = computed(() => data.value?.model ?? null)
/** Live probe status from the tick when in Optimized mode, else the last REST snapshot. */
const probe = computed(() => live.tick?.optimized?.probe ?? data.value?.probe ?? null)
const fans = computed(() => m.value?.fans ?? live.fanCount)

/** Largest upper interval bound, for the interval bars' scale. */
const gMax = computed(() => Math.max(1, ...(m.value?.fits.flatMap((f) => f.g_hi) ?? [1])))
/** Per fan: resolved when its interval is narrow relative to the smallest CPU total. */
const resolvedFrac = computed(() => {
  const mm = m.value
  if (!mm || !data.value?.ci_width) return []
  const scale = Math.min(...mm.fits.map((f) => f.g.reduce((a, b) => a + b, 0)))
  return data.value.ci_width.map((w) => (scale > 0 ? w / scale : Infinity))
})

const PLANT_LABEL: Record<string, string> = {
  contrib: 'Contribution model (statistical)', thermal: 'Learn step-test model', none: 'None: following curve',
}
const avgDuty = computed(() => {
  const c = live.tick?.fans.map((f) => f.cmd_pct).filter((v): v is number => v !== null) ?? []
  return c.length ? c.reduce((a, b) => a + b, 0) / c.length : null
})
const target = computed(() => {
  const t = live.tick?.cpu.map((c) => c.target).filter((v): v is number => v != null) ?? []
  return t.length ? Math.min(...t) : null
})
</script>

<template>
  <div class="space-y-4">
    <div class="grid gap-4 lg:grid-cols-3">
      <Card title="Priority" subtitle="Noise vs cooling for Optimized mode">
        <PrioritySelector />
        <p v-if="live.mode !== 'optimized'" class="mt-2 text-xs text-warn">
          Optimized mode is off; the priority applies when you switch to Optimized.
        </p>
      </Card>

      <Card title="Model status">
        <dl class="grid grid-cols-2 gap-y-1 text-sm">
          <dt class="text-muted">Governing</dt>
          <dd class="text-right">{{ live.mode === 'optimized' ? PLANT_LABEL[live.tick?.optimized?.plant ?? 'none'] : '— (not in Optimized)' }}</dd>
          <dt class="text-muted">Contribution model</dt>
          <dd class="text-right" :class="data?.usable_reason ? 'text-warn' : 'text-ok'">
            {{ !m ? 'not fitted yet' : data?.usable_reason ? data.usable_reason : `#${data?.contrib_id} usable` }}
          </dd>
          <template v-if="m">
            <dt class="text-muted">Fitted</dt><dd class="num text-right">{{ fmtDateTime(m.fitted_ts) }}</dd>
            <dt class="text-muted">Data used</dt><dd class="num text-right">{{ fmt(m.span_h, 1) }} h · {{ m.n_rows }} samples</dd>
            <dt class="text-muted">Time constant</dt><dd class="num text-right">{{ fmt(m.tau_s) }} s</dd>
            <dt class="text-muted">Fit R² / scatter</dt>
            <dd class="num text-right">{{ m.fits.map((f) => `${fmt(f.r2, 2)} / ±${fmt(f.resid_sd, 1)}°`).join('  ') }}</dd>
          </template>
        </dl>
        <button class="btn mt-3" :disabled="refitting" @click="refit">{{ refitting ? 'Fitting…' : 'Refit now' }}</button>
        <p class="mt-1 text-[11px] text-muted">Refits automatically every 10 minutes on all stored raw history (7 days by default).</p>
      </Card>

      <Card title="Probing" subtitle="One fan at a time, briefly faster">
        <div class="flex items-center justify-between">
          <div>
            <div class="text-sm font-semibold capitalize">{{ probe?.state ?? '—' }}</div>
            <div v-if="probe?.fan != null" class="text-xs text-warn">
              Fan {{ probe.fan + 1 }} +{{ live.config?.optimizer.probe_amp_pct ?? 20 }}% · {{ fmtDuration(probe.remaining_s) }} left
            </div>
            <div v-else-if="probe?.state === 'resting'" class="text-xs text-muted">next in {{ fmtDuration(probe.remaining_s) }}</div>
          </div>
          <button class="btn" @click="toggleProbe">{{ data?.probe_enabled ? 'Turn off' : 'Turn on' }}</button>
        </div>
        <p class="mt-2 text-[11px] text-muted">
          Fans normally move together, so statistics cannot tell them apart. A probe gives one fan
          +{{ live.config?.optimizer.probe_amp_pct ?? 20 }}% for {{ fmtDuration(live.config?.optimizer.probe_s ?? 360) }},
          only while every CPU is ≥ 3 °C below target, and stops at once near target.
          Runs only in Optimized mode; stops when every fan is resolved.
        </p>
        <div v-if="probe?.counts?.length" class="mt-2 flex flex-wrap gap-1 text-[11px]">
          <span v-for="(c, i) in probe.counts" :key="i" class="chip">Fan {{ i + 1 }}: {{ c }}×</span>
        </div>
      </Card>
    </div>

    <Card title="Which fan cools which CPU" subtitle="Share of each CPU's fan cooling, with 90 % confidence interval of the effect">
      <div v-if="!m" class="py-8 text-center text-sm text-muted">
        {{ data?.usable_reason ?? 'Loading…' }}. The model fits from stored history (normal operation is enough);
        Optimized mode follows the curve and probes fans meanwhile.
      </div>
      <div v-else class="overflow-x-auto">
        <table class="w-full border-separate border-spacing-1 text-center text-xs">
          <thead>
            <tr>
              <th />
              <th v-for="i in fans" :key="i" class="pb-1 font-semibold" :class="probe?.fan === i - 1 ? 'text-warn' : 'text-muted'">
                Fan {{ i }}<span v-if="probe?.fan === i - 1"> ◉</span>
              </th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="(f, s) in m.fits" :key="s">
              <th class="pr-2 text-right font-semibold" :style="{ color: SERIES[s] }">CPU{{ s + 1 }}</th>
              <td v-for="(g, i) in f.g" :key="i" class="rounded-md px-1 py-2"
                :style="{ background: `rgb(var(--accent) / ${0.08 + 0.75 * (data?.shares?.[s][i] ?? 0)})` }">
                <div class="num text-sm font-semibold">{{ Math.round((data?.shares?.[s][i] ?? 0) * 100) }}%</div>
                <!-- interval bar: lo..hi on a common scale, dot = estimate -->
                <svg viewBox="0 0 100 8" class="mx-auto mt-1 h-2 w-full max-w-[90px]" preserveAspectRatio="none">
                  <rect x="0" y="3" width="100" height="2" fill="rgb(var(--line))" />
                  <rect :x="100 * f.g_lo[i] / gMax" y="2" :width="Math.max(1.5, 100 * (f.g_hi[i] - f.g_lo[i]) / gMax)" height="4" fill="rgb(var(--fg) / 0.45)" />
                  <circle :cx="100 * g / gMax" cy="4" r="3" fill="rgb(var(--fg))" />
                </svg>
                <div class="num text-[10px] opacity-70">{{ fmt(g, 1) }} [{{ fmt(f.g_lo[i], 0) }}–{{ fmt(f.g_hi[i], 0) }}]</div>
              </td>
            </tr>
            <tr>
              <th class="pr-2 text-right text-[10px] font-normal text-muted">certainty</th>
              <td v-for="(r, i) in resolvedFrac" :key="i" class="text-[10px]" :class="r < 0.25 ? 'text-ok' : r < 0.6 ? 'text-warn' : 'text-muted'">
                {{ r < 0.25 ? 'resolved' : r < 0.6 ? 'fair' : 'uncertain' }}
              </td>
            </tr>
          </tbody>
        </table>
        <p class="mt-2 text-[11px] text-muted">
          Model per CPU: temperature above inlet = a + b·load + Σ g<sub>i</sub>·1000/rpm<sub>i</sub>.
          g (°C·krpm) is fan i's effect; the 1/rpm shape means each extra 1000 rpm helps less.
          A fan with a small share is kept near minimum. Wide intervals shrink as probes add data.
        </p>
      </div>
    </Card>

    <Card title="Noise vs temperature" subtitle="Model prediction at today's load and inlet, all fans at the same duty">
      <TradeoffChart :points="data?.tradeoff ?? []" :target="target" :current-pct="avgDuty" />
      <p class="mt-1 text-[11px] text-muted">
        Optimized does better than any point on this line: it speeds up only the fans that cool the hot CPU.
        Steady state after ~{{ fmt((m?.tau_s ?? 90) * 3 / 60) }} min; noise is a relative proxy.
      </p>
    </Card>
  </div>
</template>
