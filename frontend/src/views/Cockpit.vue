<script setup lang="ts">
// Instrument-cluster overview: CPU gauges centre, fan tachometers on the wings.
import { computed } from 'vue'
import AnalogGauge from '@/components/gauges/AnalogGauge.vue'
import LinearBar from '@/components/gauges/LinearBar.vue'
import Tachometer from '@/components/gauges/Tachometer.vue'
import TimeSeries, { type Series } from '@/components/charts/TimeSeries.vue'
import Card from '@/components/ui/Card.vue'
import EmergencyButton from '@/components/ui/EmergencyButton.vue'
import ModeSwitcher from '@/components/ui/ModeSwitcher.vue'
import PrioritySelector from '@/components/ui/PrioritySelector.vue'
import StatusLight from '@/components/ui/StatusLight.vue'
import { useLive } from '@/stores/live'
import { fmt, fmtDuration, MODE_LABEL, SERIES } from '@/utils/format'
import { DEFAULT_SAFETY } from '@/utils/thermal'

const live = useLive()
const t = computed(() => live.tick)
const safety = computed(() => live.config?.safety ?? DEFAULT_SAFETY)
const targetLoad = computed(() => t.value?.optimized?.target_load ?? live.config?.optimizer.target_load ?? 68)
const PLANT: Record<string, string> = { contrib: 'Contribution (stats)', thermal: 'Learn step test' }

function cpuZones(target: number) {
  const s = safety.value
  return [
    { from: 20, to: target, color: 'rgb(var(--ok))' },
    { from: target, to: s.auto_at, color: 'rgb(var(--warn))' },
    { from: s.auto_at, to: s.emergency_at, color: 'rgb(var(--hot) / 0.75)' },
    { from: s.emergency_at, to: 100, color: 'rgb(var(--hot))' },
  ]
}

const maxRpm = computed(() => Math.max(16000, ...(t.value?.fans.map((f) => Math.ceil(f.rpm / 2000) * 2000) ?? [])))
const fanFailed = (i: number) => {
  const f = t.value?.fans[i]
  return !!f && f.rpm < 500 && (f.cmd_pct ?? 30) >= 15
}
const left = computed(() => [0, 1, 2].filter((i) => i < live.fanCount))
const right = computed(() => [3, 4, 5, 6, 7].filter((i) => i < live.fanCount))

const flags = computed(() => new Set(live.safety))
const lights = computed(() => [
  { label: 'SAFETY', on: live.tripped, color: 'hot' as const, blink: true },
  { label: 'FAN', on: flags.value.has('fan_failure') || (t.value?.fans.some((_, i) => fanFailed(i)) ?? false), color: 'hot' as const, blink: true },
  { label: 'TEMP', on: flags.value.has('auto_temp') || flags.value.has('emergency_temp'), color: 'hot' as const, blink: false },
  { label: 'STALE', on: flags.value.has('stale') || (t.value?.stale.length ?? 0) > 0, color: 'warn' as const, blink: false },
  { label: 'IPMI', on: flags.value.has('ipmi_failure'), color: 'warn' as const, blink: false },
  { label: 'AUTO', on: (t.value?.fans[0]?.cmd_pct ?? null) === null, color: 'info' as const, blink: false },
  { label: 'EMERG', on: live.mode === 'emergency', color: 'hot' as const, blink: true },
  { label: 'LINK', on: !live.connected, color: 'warn' as const, blink: true },
])

const dT = computed(() => (t.value?.exhaust != null && t.value?.inlet != null ? t.value.exhaust - t.value.inlet : null))
const avgDuty = computed(() => {
  const c = t.value?.fans.map((f) => f.cmd_pct).filter((v): v is number => v !== null) ?? []
  return c.length ? c.reduce((a, b) => a + b, 0) / c.length : null
})

const trace = computed<Series[]>(() => {
  const h = live.history
  const out: Series[] = []
  for (let s = 0; s < live.socketCount; s++) {
    out.push({ key: `cpu${s}`, label: `CPU${s + 1}`, color: SERIES[s], points: h.map((k) => [k.ts, k.cpu[s]?.temp ?? NaN]) })
    if (h.some((k) => k.cpu[s]?.target != null)) {
      out.push({ key: `tgt${s}`, label: `Target ${s + 1}`, color: SERIES[s], dashed: true, width: 1, step: true, points: h.map((k) => [k.ts, k.cpu[s]?.target ?? NaN]) })
    }
  }
  return out
})
const dutyTrace = computed<Series[]>(() => [
  { key: 'duty', label: 'Avg duty', color: SERIES[2], step: true, points: live.history.map((k) => {
    const c = k.fans.map((f) => f.cmd_pct).filter((v): v is number => v !== null)
    return [k.ts, c.length ? c.reduce((a, b) => a + b, 0) / c.length : NaN]
  }) },
])
const refLines = computed(() => [{ y: safety.value.auto_at, label: `iDRAC ${safety.value.auto_at}°`, color: 'rgb(var(--hot))' }])
</script>

<template>
  <div v-if="!t" class="grid h-[60vh] place-items-center text-muted">Waiting for first reading…</div>
  <div v-else class="space-y-4">
    <!-- Cluster -->
    <div class="card relative overflow-hidden p-4">
      <div class="grid grid-cols-2 gap-3 md:grid-cols-[1fr_2.6fr_1fr]">
        <!-- left wing -->
        <div class="order-2 grid grid-cols-1 gap-2 md:order-1">
          <div v-for="i in left" :key="i" class="mx-auto aspect-square w-full max-w-[190px]">
            <Tachometer :rpm="t.fans[i]?.rpm ?? null" :cmd-pct="t.fans[i]?.cmd_pct ?? null" :label="`Fan ${i + 1}`" :max-rpm="maxRpm" :failed="fanFailed(i)" />
          </div>
        </div>

        <!-- centre -->
        <div class="order-1 col-span-2 flex flex-col items-center gap-3 md:order-2 md:col-span-1">
          <div class="grid w-full grid-cols-2 gap-2">
            <div v-for="(c, s) in t.cpu" :key="s" class="mx-auto aspect-square w-full max-w-[360px]">
              <AnalogGauge :value="c.temp" :min="20" :max="100" :major-step="10" :minor-per-major="5"
                :label="`CPU ${s + 1}`" unit="°C" :zones="cpuZones(c.target ?? targetLoad)" :marker="c.target" :ghost="c.pred"
                :sub="`load ${fmt(c.load)}% · core ${fmt(c.core_max)}°`"
                :ring-label="c.pred != null ? `pred ${fmt(c.pred, 1)}°` : ''"
                :alert="c.temp !== null && c.temp >= safety.auto_at" />
            </div>
          </div>

          <div class="grid w-full grid-cols-4 gap-1.5 sm:grid-cols-8">
            <StatusLight v-for="l in lights" :key="l.label" v-bind="l" />
          </div>

          <ModeSwitcher />
          <PrioritySelector v-if="live.mode === 'optimized'" compact class="w-full max-w-md" />

          <div class="grid w-full grid-cols-3 gap-2 text-center">
            <div class="rounded-lg border border-line bg-panel2 py-2">
              <div class="card-title">Noise</div>
              <div class="num font-display text-xl">{{ fmt(t.noise_db, 1) }}<span class="text-xs text-muted"> dB*</span></div>
            </div>
            <div class="rounded-lg border border-line bg-panel2 py-2">
              <div class="card-title">Power</div>
              <div class="num font-display text-xl">{{ fmt(t.power_w) }}<span class="text-xs text-muted"> W</span></div>
            </div>
            <div class="rounded-lg border border-line bg-panel2 py-2">
              <div class="card-title">Avg duty</div>
              <div class="num font-display text-xl">{{ avgDuty === null ? 'AUTO' : fmt(avgDuty) }}<span v-if="avgDuty !== null" class="text-xs text-muted">%</span></div>
            </div>
          </div>
        </div>

        <!-- right wing -->
        <div class="order-3 grid grid-cols-1 gap-2">
          <div v-for="i in right" :key="i" class="mx-auto aspect-square w-full max-w-[190px]">
            <Tachometer :rpm="t.fans[i]?.rpm ?? null" :cmd-pct="t.fans[i]?.cmd_pct ?? null" :label="`Fan ${i + 1}`" :max-rpm="maxRpm" :failed="fanFailed(i)" />
          </div>
        </div>
      </div>
    </div>

    <div class="grid gap-4 lg:grid-cols-3">
      <Card title="Environment">
        <div class="space-y-3">
          <LinearBar label="Inlet" :value="t.inlet" :min="10" :max="45" unit="°C" :warn-at="30" :hot-at="35" :stale="t.stale.includes('inlet')" />
          <LinearBar label="Exhaust" :value="t.exhaust" :min="15" :max="70" unit="°C" :warn-at="50" :hot-at="60" :stale="t.stale.includes('exhaust')" />
          <LinearBar label="Airflow ΔT (exhaust − inlet)" :value="dT" :min="0" :max="30" unit="°C" :warn-at="18" :hot-at="24" />
          <LinearBar v-for="(c, s) in t.cpu" :key="s" :label="`CPU${s + 1} load`" :value="c.load" unit="%" :warn-at="80" />
          <LinearBar label="Power" :value="t.power_w" :min="0" :max="750" unit="W" :warn-at="500" :hot-at="650" :stale="t.stale.includes('power')" />
        </div>
      </Card>

      <Card title="Last 15 minutes" class="lg:col-span-2">
        <TimeSeries :series="trace" :height="190" unit="°C" :ref-lines="refLines" :sync="false" />
        <TimeSeries :series="dutyTrace" :height="110" unit="%" :y-domain="[0, 100]" :sync="false" :decimals="0" />
      </Card>
    </div>

    <div class="grid gap-4 lg:grid-cols-3">
      <Card v-if="t.optimized" title="Optimizer">
        <dl class="grid grid-cols-2 gap-y-1 text-sm">
          <dt class="text-muted">Solver</dt><dd class="num text-right">{{ t.optimized.solver ?? '—' }}</dd>
          <dt class="text-muted">Model confidence</dt>
          <dd class="num text-right" :class="(t.optimized.confidence ?? 0) < 0.5 ? 'text-warn' : 'text-ok'">{{ fmt((t.optimized.confidence ?? 0) * 100) }}%</dd>
          <dt class="text-muted">Prediction checks</dt><dd class="num text-right">{{ t.optimized.checks ?? 0 }}</dd>
          <dt class="text-muted">Prediction error</dt><dd class="num text-right">{{ t.optimized.pred_err?.map((e) => fmt(e, 2, '°')).join(' / ') ?? '—' }}</dd>
          <dt class="text-muted">Model</dt>
          <dd class="num text-right">{{ t.optimized.plant ? PLANT[t.optimized.plant] : 'none → curve' }}
            #{{ (t.optimized.plant === 'contrib' ? t.optimized.contrib_id : t.optimized.model_id) ?? '—' }}</dd>
          <dt class="text-muted">Priority</dt>
          <dd class="num text-right capitalize">{{ t.optimized.priority ?? '—' }} ({{ fmt(t.optimized.target_idle) }}° / {{ fmt(t.optimized.target_load) }}°)</dd>
          <dt class="text-muted">Probing</dt>
          <dd class="num text-right" :class="t.optimized.probe?.fan != null ? 'text-warn' : ''">
            {{ t.optimized.probe?.fan != null ? `fan ${t.optimized.probe.fan + 1} · ${fmtDuration(t.optimized.probe.remaining_s)}` : t.optimized.probe?.state ?? '—' }}
          </dd>
        </dl>
        <RouterLink to="/fans" class="mt-2 inline-block text-xs text-info">Fan model →</RouterLink>
      </Card>
      <Card v-if="t.learn" title="Learning">
        <p class="text-sm">{{ t.learn.message }}</p>
        <div class="mt-2 h-2 overflow-hidden rounded-full bg-line"><div class="h-full bg-warn transition-all" :style="{ width: `${t.learn.progress * 100}%` }" /></div>
        <RouterLink to="/learn" class="mt-2 inline-block text-xs text-info">Details →</RouterLink>
      </Card>
      <Card v-if="t.experiment" title="Experiment running">
        <p class="text-sm">{{ t.experiment.name }} · arm {{ t.experiment.index }}/{{ t.experiment.total }} ({{ MODE_LABEL[t.experiment.arm] }}) · {{ fmtDuration(t.experiment.arm_remaining_s) }} left</p>
        <div class="mt-2 h-2 overflow-hidden rounded-full bg-line"><div class="h-full bg-info transition-all" :style="{ width: `${t.experiment.progress * 100}%` }" /></div>
        <RouterLink to="/compare" class="mt-2 inline-block text-xs text-info">Details →</RouterLink>
      </Card>
      <Card v-if="t.manual_remaining_s != null" title="Manual mode">
        <p class="text-sm">Reverts automatically in <span class="num font-semibold">{{ fmtDuration(t.manual_remaining_s) }}</span></p>
        <RouterLink to="/manual" class="mt-2 inline-block text-xs text-info">Adjust →</RouterLink>
      </Card>
      <div class="lg:hidden"><EmergencyButton big /></div>
    </div>
    <p class="text-[11px] text-muted">* Noise is a relative proxy from fan RPM (not a calibrated sound meter); 3 dB ≈ half as loud in energy terms.</p>
  </div>
</template>
