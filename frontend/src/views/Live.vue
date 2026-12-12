<script setup lang="ts">
// Synchronized history charts. Data comes from /api/history (auto resolution) and
// refreshes periodically; zoom (brush) is shared across all charts.
import { computed, onActivated, onDeactivated, onMounted, onUnmounted, ref, watch } from 'vue'
import { api } from '@/api/client'
import type { HistorySeries } from '@/api/types'
import TimeSeries, { type Annotation, type Series } from '@/components/charts/TimeSeries.vue'
import Card from '@/components/ui/Card.vue'
import { zoomRange } from '@/composables/chartSync'
import { useLive } from '@/stores/live'
import { MODE_COLOR, MODE_LABEL, SERIES } from '@/utils/format'
import { DEFAULT_SAFETY } from '@/utils/thermal'

defineOptions({ name: 'Live' })
const live = useLive()
const RANGES = [
  { id: '5m', s: 300, refresh: 3000 },
  { id: '1h', s: 3600, refresh: 10000 },
  { id: '6h', s: 6 * 3600, refresh: 30000 },
  { id: '24h', s: 86400, refresh: 60000 },
  { id: '7d', s: 7 * 86400, refresh: 300000 },
]
const range = ref(RANGES[1])
const data = ref<Record<string, [number, number][]>>({})
const loading = ref(false)
const xDomain = ref<[number, number] | null>(null)
let timer: number | undefined

const keys = computed(() => {
  const k = ['inlet_temp', 'exhaust_temp', 'power_w', 'noise_db', 'mode']
  for (let s = 0; s < live.socketCount; s++) k.push(`cpu${s}_temp`, `cpu${s}_load`)
  for (let f = 0; f < live.fanCount; f++) k.push(`fan${f}_rpm`, `fan${f}_cmd_pct`)
  return k
})

async function load() {
  loading.value = true
  const to = Date.now() / 1000
  const from = to - range.value.s
  const r = await live.attempt(() => api.history(keys.value, from, to, 1200))
  loading.value = false
  if (!r) return
  const out: Record<string, [number, number][]> = {}
  r.series.forEach((s: HistorySeries) => (out[s.key] = s.points))
  data.value = out
  xDomain.value = [from, to]
}

function schedule() {
  window.clearInterval(timer)
  // Don't refresh under the user while they are zoomed in.
  timer = window.setInterval(() => { if (!zoomRange.value) load() }, range.value.refresh)
}

watch(range, () => {
  zoomRange.value = null
  load()
  schedule()
})
onMounted(() => { load(); schedule() })
onActivated(() => { load(); schedule() })
onDeactivated(() => window.clearInterval(timer))
onUnmounted(() => window.clearInterval(timer))

const pts = (k: string) => data.value[k] ?? []
const safety = computed(() => live.config?.safety ?? DEFAULT_SAFETY)

const temps = computed<Series[]>(() => Array.from({ length: live.socketCount }, (_, s) => ({ key: `cpu${s}`, label: `CPU${s + 1}`, color: SERIES[s], points: pts(`cpu${s}_temp`) })))
const rpms = computed<Series[]>(() => Array.from({ length: live.fanCount }, (_, f) => ({ key: `r${f}`, label: `Fan ${f + 1}`, color: SERIES[f % SERIES.length], points: pts(`fan${f}_rpm`), width: 1.3 })))
const duty = computed<Series[]>(() => Array.from({ length: live.fanCount }, (_, f) => ({ key: `d${f}`, label: `Fan ${f + 1}`, color: SERIES[f % SERIES.length], points: pts(`fan${f}_cmd_pct`), step: true, width: 1.3 })))
const loads = computed<Series[]>(() => Array.from({ length: live.socketCount }, (_, s) => ({ key: `l${s}`, label: `CPU${s + 1}`, color: SERIES[s], points: pts(`cpu${s}_load`), width: 1.2 })))
const env = computed<Series[]>(() => [
  { key: 'in', label: 'Inlet', color: SERIES[4], points: pts('inlet_temp') },
  { key: 'ex', label: 'Exhaust', color: SERIES[3], points: pts('exhaust_temp') },
])
const power = computed<Series[]>(() => [{ key: 'p', label: 'Power', color: SERIES[1], points: pts('power_w') }])
const noise = computed<Series[]>(() => [{ key: 'n', label: 'Noise', color: SERIES[5], points: pts('noise_db') }])

/** Mode changes as vertical annotations (from the stored numeric mode code). */
const annotations = computed<Annotation[]>(() => {
  const codes = live.status?.mode_codes ?? {}
  const byCode = Object.fromEntries(Object.entries(codes).map(([k, v]) => [Math.round(v), k]))
  const out: Annotation[] = []
  let prev: number | null = null
  for (const [ts, v] of pts('mode')) {
    const c = Math.round(v)
    if (prev !== null && c !== prev) {
      const name = byCode[c] ?? '?'
      out.push({ ts, label: MODE_LABEL[name] ?? name, color: MODE_COLOR[name] ?? '#888' })
    }
    prev = c
  }
  return out.slice(-40)
})
const tempRefs = computed(() => [
  { y: safety.value.auto_at, label: `iDRAC ${safety.value.auto_at}°`, color: 'rgb(var(--warn))' },
  { y: safety.value.emergency_at, label: `Emergency ${safety.value.emergency_at}°`, color: 'rgb(var(--hot))' },
])
</script>

<template>
  <div class="space-y-4">
    <div class="flex flex-wrap items-center gap-2">
      <div class="inline-flex rounded-xl border border-line bg-panel2 p-1">
        <button v-for="r in RANGES" :key="r.id" class="rounded-lg px-3 py-1 text-xs font-semibold uppercase"
          :class="range.id === r.id ? 'bg-fg text-bg' : 'text-muted hover:text-fg'" @click="range = r">{{ r.id }}</button>
      </div>
      <button class="btn" :disabled="loading" @click="load">{{ loading ? 'Loading…' : 'Refresh' }}</button>
      <button v-if="zoomRange" class="btn" @click="zoomRange = null">Reset zoom</button>
      <span class="text-xs text-muted">Drag on a chart to zoom · double-click to reset · crosshair is shared</span>
    </div>

    <Card title="CPU temperature (°C)">
      <TimeSeries :series="temps" :height="240" unit="°" :annotations="annotations" :ref-lines="tempRefs" :x-domain="xDomain" />
    </Card>
    <div class="grid gap-4 xl:grid-cols-2">
      <Card title="Fan speed (RPM)"><TimeSeries :series="rpms" :height="200" :decimals="0" :x-domain="xDomain" :annotations="annotations" /></Card>
      <Card title="Commanded duty (%)" subtitle="Gaps = iDRAC in control"><TimeSeries :series="duty" :height="200" unit="%" :decimals="0" :y-domain="[0, 100]" :x-domain="xDomain" :annotations="annotations" /></Card>
      <Card title="CPU load (%)"><TimeSeries :series="loads" :height="160" unit="%" :decimals="0" :y-domain="[0, 100]" :x-domain="xDomain" /></Card>
      <Card title="Inlet / exhaust (°C)"><TimeSeries :series="env" :height="160" unit="°" :x-domain="xDomain" /></Card>
      <Card title="Power (W)"><TimeSeries :series="power" :height="160" unit=" W" :decimals="0" :x-domain="xDomain" /></Card>
      <Card title="Noise proxy (dB)"><TimeSeries :series="noise" :height="160" unit=" dB" :x-domain="xDomain" /></Card>
    </div>
  </div>
</template>
