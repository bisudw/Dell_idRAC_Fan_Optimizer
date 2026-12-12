<script setup lang="ts">
// A/B experiments: run modes back to back under the same conditions and compare.
import { computed, onMounted, ref, watch } from 'vue'
import { api } from '@/api/client'
import type { ArmSpec, Experiment, ExperimentSpec, ModeSummary } from '@/api/types'
import CompareChart, { type Metric } from '@/components/charts/CompareChart.vue'
import TimeSeries, { type Series } from '@/components/charts/TimeSeries.vue'
import Card from '@/components/ui/Card.vue'
import { useLive } from '@/stores/live'
import { fmt, fmtDateTime, fmtDuration, MODE_COLOR, MODE_LABEL } from '@/utils/format'

const live = useLive()
const list = ref<Experiment[]>([])
const sel = ref<Experiment | null>(null)
const spec = ref<ExperimentSpec>({
  name: 'Curve vs Optimized',
  arms: [{ mode: 'curve', minutes: 20 }, { mode: 'optimized', minutes: 20 }],
  repeats: 1,
  settle_frac: 0.3,
  sim_load_pct: null,
})
const ARM_MODES: ArmSpec['mode'][] = ['idrac_auto', 'curve', 'optimized']

async function loadList() {
  const r = await live.attempt(() => api.experiments())
  if (r) {
    list.value = r.experiments
    if (!sel.value && r.experiments.length) await open(r.experiments[0].id)
  }
}
async function open(id: number) {
  const r = await live.attempt(() => api.experiment(id))
  if (r) sel.value = r
}
onMounted(loadList)

const running = computed(() => live.tick?.experiment ?? null)
// Refresh when a run starts/ends and periodically while one is running (arms complete).
watch(() => running.value?.index, async () => {
  await loadList()
  if (sel.value) await open(sel.value.id)
})
watch(() => !!running.value, loadList)

const total = computed(() => spec.value.arms.reduce((a, b) => a + b.minutes, 0) * spec.value.repeats * 60)
const valid = computed(() => spec.value.arms.length >= 2 && spec.value.arms.every((a) => a.minutes >= 1 && a.minutes <= 240) && total.value <= 86400)

async function start() {
  const body = { ...spec.value, sim_load_pct: live.status?.is_mock ? spec.value.sim_load_pct : null }
  const r = await live.attempt(() => api.startExperiment(body), 'Experiment started')
  if (r) {
    await loadList()
    await open(r.id)
  }
}
async function cancel() {
  if (!running.value || !confirm('Cancel the running experiment? The previous mode is restored.')) return
  await live.attempt(() => api.cancelExperiment(running.value!.id), 'Experiment cancelled')
}

// ---------------------------------------------------------------- results
const metrics = computed<Metric[]>(() => {
  const s = sel.value?.results.summary
  if (!s) return []
  const pick = (f: (m: ModeSummary) => number | null) => Object.fromEntries(Object.entries(s).map(([k, v]) => [k, f(v)]))
  return [
    { label: 'CPU avg (hottest)', unit: '°C', values: pick((m) => m.cpu_avg) },
    { label: 'CPU max', unit: '°C', values: pick((m) => m.cpu_max) },
    { label: 'Noise', unit: 'dB', values: pick((m) => m.noise_db) },
    { label: 'Avg fan RPM', unit: 'rpm', decimals: 0, values: pick((m) => m.rpm_avg) },
    { label: 'Power', unit: 'W', decimals: 0, values: pick((m) => m.power_w) },
    { label: 'Safety time', unit: '%', values: pick((m) => (m.safety_frac === null ? null : m.safety_frac * 100)) },
  ]
})

/** Overlaid per-arm traces, aligned to each arm's start. */
const traces = ref<{ temp: Series[]; rpm: Series[] }>({ temp: [], rpm: [] })
watch(sel, async (e) => {
  traces.value = { temp: [], rpm: [] }
  const arms = e?.results.arms ?? []
  if (!arms.length) return
  const keys = [...Array.from({ length: live.socketCount }, (_, s) => `cpu${s}_temp`), ...Array.from({ length: live.fanCount }, (_, f) => `fan${f}_rpm`)]
  const temp: Series[] = []
  const rpm: Series[] = []
  await Promise.all(arms.map(async (a, i) => {
    const r = await api.history(keys, a.started_ts, a.ended_ts, 600).catch(() => null)
    if (!r) return
    const by = Object.fromEntries(r.series.map((s) => [s.key, s.points]))
    // Hottest socket and mean RPM per timestamp keep the overlay readable.
    const hot = new Map<number, number>()
    const rp = new Map<number, number[]>()
    for (const k of keys) {
      for (const [ts, v] of by[k] ?? []) {
        const t = ts - a.started_ts
        if (k.startsWith('cpu')) hot.set(t, Math.max(hot.get(t) ?? -Infinity, v))
        else { if (!rp.has(t)) rp.set(t, []); rp.get(t)!.push(v) }
      }
    }
    const label = `${MODE_LABEL[a.mode] ?? a.mode} #${a.repeat}`
    const color = MODE_COLOR[a.mode] ?? '#888'
    const dashed = a.repeat > 1
    temp[i] = { key: `t${i}`, label, color, dashed, points: [...hot.entries()].sort((x, y) => x[0] - y[0]) }
    rpm[i] = { key: `r${i}`, label, color, dashed, points: [...rp.entries()].sort((x, y) => x[0] - y[0]).map(([t, v]) => [t, v.reduce((p, q) => p + q, 0) / v.length]) }
  }))
  traces.value = { temp: temp.filter(Boolean), rpm: rpm.filter(Boolean) }
})

const STATUS_CLASS: Record<string, string> = { done: 'border-ok/60 text-ok', running: 'border-info/60 text-info', cancelled: 'border-warn/60 text-warn', failed: 'border-hot/60 text-hot' }
</script>

<template>
  <div class="space-y-4">
    <div class="grid gap-4 lg:grid-cols-3">
      <Card v-if="!running" title="New comparison" class="lg:col-span-2" subtitle="Each arm runs one mode; the first part of each arm is discarded while temperatures settle.">
        <div class="grid gap-3 sm:grid-cols-[2fr_1fr_1fr]">
          <label class="text-xs text-muted">Name<input v-model="spec.name" class="input mt-1" maxlength="80" /></label>
          <label class="text-xs text-muted">Repeats (ABAB)<input v-model.number="spec.repeats" type="number" min="1" max="5" class="input mt-1" /></label>
          <label class="text-xs text-muted">Settle discard<select v-model.number="spec.settle_frac" class="input mt-1">
            <option :value="0.2">20 %</option><option :value="0.3">30 %</option><option :value="0.5">50 %</option></select></label>
        </div>
        <div class="mt-3 space-y-2">
          <div v-for="(a, i) in spec.arms" :key="i" class="flex items-center gap-2">
            <span class="w-14 text-xs text-muted">Arm {{ i + 1 }}</span>
            <select v-model="a.mode" class="input w-40"><option v-for="m in ARM_MODES" :key="m" :value="m">{{ MODE_LABEL[m] }}</option></select>
            <input v-model.number="a.minutes" type="number" min="1" max="240" class="input w-24" /><span class="text-xs text-muted">min</span>
            <button class="btn btn-ghost text-xs" :disabled="spec.arms.length <= 2" @click="spec.arms.splice(i, 1)">✕</button>
          </div>
          <button class="btn text-xs" :disabled="spec.arms.length >= 6" @click="spec.arms.push({ mode: 'idrac_auto', minutes: 20 })">+ Add arm</button>
        </div>
        <div v-if="live.status?.is_mock" class="mt-3 flex items-center gap-3 text-sm">
          <label class="flex items-center gap-2"><input type="checkbox" :checked="spec.sim_load_pct !== null" @change="spec.sim_load_pct = spec.sim_load_pct === null ? 50 : null" /> Fix simulated load</label>
          <input v-if="spec.sim_load_pct !== null" v-model.number="spec.sim_load_pct" type="range" min="0" max="100" step="5" class="w-48" />
          <span v-if="spec.sim_load_pct !== null" class="num">{{ spec.sim_load_pct }}%</span>
        </div>
        <div class="mt-4 flex items-center gap-3">
          <button class="btn btn-primary" :disabled="!valid" @click="start">Start ({{ fmtDuration(total) }})</button>
          <span class="text-xs text-muted">Changing mode manually or Emergency cancels the run. Safety rules stay active.</span>
        </div>
      </Card>

      <Card v-else title="Running" class="lg:col-span-2">
        <div class="flex items-end justify-between">
          <div>
            <div class="text-lg font-semibold">{{ running.name }}</div>
            <div class="text-sm text-muted">Arm {{ running.index }}/{{ running.total }} · <span :style="{ color: MODE_COLOR[running.arm] }">{{ MODE_LABEL[running.arm] }}</span> · repeat {{ running.repeat }}</div>
          </div>
          <div class="num text-sm">{{ fmtDuration(running.arm_remaining_s) }} left in arm</div>
        </div>
        <div class="mt-3 h-3 overflow-hidden rounded-full bg-line"><div class="h-full bg-info transition-all duration-700" :style="{ width: `${running.progress * 100}%` }" /></div>
        <button class="btn mt-4" @click="cancel">Cancel</button>
      </Card>

      <Card title="Past experiments">
        <ul class="max-h-80 space-y-1 overflow-auto">
          <li v-for="e in list" :key="e.id">
            <button class="flex w-full items-center justify-between rounded-lg px-2 py-1.5 text-left text-sm hover:bg-panel2" :class="sel?.id === e.id ? 'bg-panel2' : ''" @click="open(e.id)">
              <span><span class="num text-muted">#{{ e.id }}</span> {{ e.name }}<br /><span class="text-[11px] text-muted">{{ fmtDateTime(e.started_ts) }}</span></span>
              <span class="chip" :class="STATUS_CLASS[e.results.status ?? 'running']">{{ e.results.status ?? 'running' }}</span>
            </button>
          </li>
          <li v-if="!list.length" class="py-4 text-center text-sm text-muted">None yet</li>
        </ul>
      </Card>
    </div>

    <template v-if="sel">
      <Card :title="`Results · ${sel.name}`" :subtitle="sel.results.reason ? `Stopped: ${sel.results.reason}` : `Target ${fmt(sel.results.target_c)}°C · lower is better; best value outlined`">
        <CompareChart v-if="metrics.length" :metrics="metrics" />
        <p v-else class="text-sm text-muted">No completed arms yet.</p>
      </Card>

      <div v-if="traces.temp.length" class="grid gap-4 xl:grid-cols-2">
        <Card title="Hottest CPU per arm (aligned to arm start)"><TimeSeries :series="traces.temp" :height="220" unit="°" relative :sync="false" /></Card>
        <Card title="Mean fan RPM per arm"><TimeSeries :series="traces.rpm" :height="220" :decimals="0" relative :sync="false" /></Card>
      </div>

      <Card v-if="sel.results.arms?.length" title="Arms">
        <div class="overflow-x-auto">
          <table class="w-full text-sm">
            <thead><tr class="text-left text-xs text-muted">
              <th class="py-1">Arm</th><th>Samples</th>
              <th v-for="s in live.socketCount" :key="s" class="text-right">CPU{{ s }} avg / p95 / max</th>
              <th class="text-right">Above target</th><th class="text-right">Noise</th><th class="text-right">Power</th><th class="text-right">Inlet</th><th class="text-right">Safety</th>
            </tr></thead>
            <tbody>
              <tr v-for="(a, i) in sel.results.arms" :key="i" class="border-t border-line">
                <td class="py-1.5"><span :style="{ color: MODE_COLOR[a.mode] }">{{ MODE_LABEL[a.mode] }}</span> <span class="text-muted">#{{ a.repeat }}</span></td>
                <td class="num">{{ a.samples }}</td>
                <td v-for="(c, s) in a.cpu" :key="s" class="num text-right">{{ fmt(c.avg, 1) }} / {{ fmt(c.p95, 1) }} / {{ fmt(c.max, 1) }}</td>
                <td class="num text-right">{{ fmt(Math.max(...a.cpu.map((c) => c.above_target_frac ?? 0)) * 100) }}%</td>
                <td class="num text-right">{{ fmt(a.noise_db_avg, 1) }}</td>
                <td class="num text-right">{{ fmt(a.power_w_avg) }}</td>
                <td class="num text-right">{{ fmt(a.inlet_avg, 1) }}</td>
                <td class="num text-right" :class="(a.safety_frac ?? 0) > 0 ? 'text-hot' : ''">{{ fmt((a.safety_frac ?? 0) * 100) }}%</td>
              </tr>
            </tbody>
          </table>
        </div>
      </Card>
    </template>
  </div>
</template>
