<script setup lang="ts">
// Learn: step-test each fan, fit how much and how fast it cools each CPU, store the model.
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { api } from '@/api/client'
import type { LearnStatus, ModelRow, ModelSummary } from '@/api/types'
import Heatmap from '@/components/charts/Heatmap.vue'
import StepResponse from '@/components/charts/StepResponse.vue'
import TimeSeries, { type Series } from '@/components/charts/TimeSeries.vue'
import Card from '@/components/ui/Card.vue'
import { useLive } from '@/stores/live'
import { fmt, fmtDateTime, fmtDuration, SERIES } from '@/utils/format'

const live = useLive()
const status = ref<(LearnStatus & { active: boolean }) | null>(null)
const models = ref<ModelSummary[]>([])
const selected = ref<ModelRow | null>(null)
const socket = ref(0)
const params = ref({ base_pct: 30, step_pct: 30, min_settle_s: 240, max_settle_s: 600 })
let timer: number | undefined

async function loadStatus() {
  try {
    status.value = await api.learnStatus()
  } catch { /* shown via connection banner */ }
}
async function loadModels() {
  const r = await live.attempt(() => api.models())
  if (r) models.value = r.models
  const active = r?.models.find((m) => m.active) ?? r?.models[0]
  if (active && selected.value?.id !== active.id) await select(active.id)
}
async function select(id: number) {
  const r = await live.attempt(() => api.modelById(id))
  if (r) selected.value = r
}

onMounted(() => {
  loadStatus()
  loadModels()
  timer = window.setInterval(loadStatus, 2000)
})
onUnmounted(() => window.clearInterval(timer))

// Reload models when a run finishes.
watch(() => status.value?.state, (s, prev) => {
  if (prev && prev !== s && (s === 'complete' || s === 'failed' || s === 'aborted')) loadModels()
})

const running = computed(() => status.value?.active && (status.value.state === 'running' || status.value.state === 'analyzing'))
const fans = computed(() => live.fanCount)
/** Same formula as LearnParams.estimate_s on the backend. */
const estimate = computed(() => ((params.value.min_settle_s + params.value.max_settle_s) / 2) * (1 + 2 * fans.value) + 20 * 9)
const valid = computed(() => {
  const p = params.value
  return p.base_pct >= 20 && p.base_pct <= 60 && p.step_pct >= 10 && p.step_pct <= 50 && p.base_pct + p.step_pct <= 100
    && p.min_settle_s >= 30 && p.min_settle_s <= p.max_settle_s && p.max_settle_s <= 1800
})

/** Mean CPU load over the last ~2 min of live ticks (same 25 % limit as the backend quality gate). */
const recentLoad = computed(() => {
  const h = live.history.slice(-60)
  const v = h.flatMap((k) => k.cpu.map((c) => c.load)).filter((x) => Number.isFinite(x))
  return v.length ? v.reduce((a, b) => a + b, 0) / v.length : null
})
const lowLoad = computed(() => recentLoad.value !== null && recentLoad.value < 25)
const smallStep = computed(() => params.value.step_pct < 20)

async function start() {
  if (!confirm(`Learning takes about ${fmtDuration(estimate.value)}. Fans will step between ${params.value.base_pct}% and ${params.value.base_pct + params.value.step_pct}%.\n\nKeep CPU load steady during the run. Safety rules stay active. Start?`)) return
  await live.attempt(() => api.learnStart(params.value), 'Learning started')
  await loadStatus()
}
async function cancel() {
  if (!confirm('Cancel learning? Measurements so far are discarded.')) return
  await live.attempt(() => api.learnCancel(), 'Learning cancelled')
  await loadStatus()
}
async function activate(id: number) {
  await live.attempt(() => api.activateModel(id), `Model #${id} activated`)
  selected.value = null
  await loadModels()
}

const remaining = computed(() => {
  const s = status.value
  if (!s || !s.progress) return null
  return Math.max(0, s.elapsed_s / s.progress - s.elapsed_s)
})
const trace = computed<Series[]>(() => {
  const h = live.history
  const out: Series[] = []
  for (let s = 0; s < live.socketCount; s++) out.push({ key: `c${s}`, label: `CPU${s + 1}`, color: SERIES[s], points: h.map((k) => [k.ts, k.cpu[s]?.temp ?? NaN]) })
  return out
})
const dutyTrace = computed<Series[]>(() => Array.from({ length: live.fanCount }, (_, f) => ({
  key: `f${f}`, label: `Fan ${f + 1}`, color: SERIES[f % SERIES.length], step: true, width: 1.3,
  points: live.history.map((k) => [k.ts, k.fans[f]?.cmd_pct ?? NaN] as [number, number]),
})))
</script>

<template>
  <div class="space-y-4">
    <div class="grid gap-4 lg:grid-cols-3">
      <Card title="Thermal learning" class="lg:col-span-2">
        <template v-if="!running">
          <p class="text-sm leading-relaxed text-muted">
            Learn holds all fans at a base duty until temperatures are steady, then raises <b class="text-fg">one fan at a time</b>
            and measures how much and how fast each CPU cools. A final sweep maps duty to RPM. The result is a model of
            <b class="text-fg">which fan cools which socket</b>; the Optimized mode uses it to find the quietest fan mix that meets the target.
          </p>
          <div class="mt-3 rounded-lg border border-line bg-panel2 px-3 py-2 text-xs leading-relaxed text-muted">
            <b class="text-fg">For a usable model, run Learn under a steady CPU load of about 50–70 %</b>, e.g.
            <code class="num text-fg">stress-ng --cpu 0 --cpu-load 60</code> (stop it afterwards). At idle the fans change CPU temperature
            by less than the 1 °C sensor step, and the result is flagged as unusable. Keep the step at 20 % or more.
            Models with warnings are never switched to Optimized automatically.
          </div>
          <div class="mt-4 grid grid-cols-2 gap-3 sm:grid-cols-4">
            <label class="text-xs text-muted">Base duty %<input v-model.number="params.base_pct" type="number" min="20" max="60" class="input mt-1" /></label>
            <label class="text-xs text-muted">Step size %<input v-model.number="params.step_pct" type="number" min="10" max="50" class="input mt-1" /></label>
            <label class="text-xs text-muted">Min settle s<input v-model.number="params.min_settle_s" type="number" min="30" max="1800" class="input mt-1" /></label>
            <label class="text-xs text-muted">Max settle s<input v-model.number="params.max_settle_s" type="number" min="30" max="1800" class="input mt-1" /></label>
          </div>
          <p class="mt-2 text-xs text-muted">Estimated duration ≈ <span class="num text-fg">{{ fmtDuration(estimate) }}</span>. Min settle below 240 s biases gains low on real hardware.</p>
          <p v-if="lowLoad" class="mt-1 text-xs text-warn">
            CPU load is only {{ fmt(recentLoad ?? 0) }} % now: start a steady load first, or the model will be flagged unusable.
          </p>
          <p v-if="smallStep" class="mt-1 text-xs text-warn">Step below 20 % gives sub-degree changes; the model will be flagged unusable.</p>
          <div class="mt-4 flex items-center gap-3">
            <button class="btn btn-primary" :disabled="!valid || live.mode === 'emergency'" @click="start">Start learning</button>
            <span v-if="!valid" class="text-xs text-hot">Check values: base 20–60, step 10–50, base+step ≤ 100, min ≤ max settle.</span>
          </div>
          <div v-if="status && status.state !== 'idle'" class="mt-4 rounded-lg border px-3 py-2 text-sm"
            :class="status.state === 'complete' ? 'border-ok/50 text-ok' : status.state === 'failed' || status.state === 'aborted' ? 'border-hot/50 text-hot' : 'border-line'">
            Last run: {{ status.message }}
          </div>
        </template>

        <template v-else-if="status">
          <div class="flex items-center justify-between">
            <div>
              <div class="font-display text-3xl">{{ fmt(status.progress * 100) }}%</div>
              <div class="text-sm">{{ status.message }}</div>
            </div>
            <div class="text-right text-sm">
              <div><span class="text-muted">Elapsed</span> <span class="num">{{ fmtDuration(status.elapsed_s) }}</span></div>
              <div><span class="text-muted">Remaining ≈</span> <span class="num">{{ fmtDuration(remaining) }}</span></div>
            </div>
          </div>
          <div class="mt-3 h-3 overflow-hidden rounded-full bg-line"><div class="h-full bg-warn transition-all duration-700" :style="{ width: `${status.progress * 100}%` }" /></div>
          <div class="mt-4 flex gap-2">
            <button class="btn" @click="cancel">Cancel</button>
            <span class="self-center text-xs text-muted">Phase: {{ status.phase }}{{ status.fan !== null ? ` · fan ${status.fan + 1}` : '' }}</span>
          </div>
        </template>
      </Card>

      <Card title="Influence (live)" :subtitle="running ? 'Fills in as each fan step completes' : 'From the last run'">
        <Heatmap v-if="status?.partial_G?.length" :matrix="status.partial_G" :active-col="running && status.phase !== 'sweep' ? status.fan : null" />
        <p v-else class="text-sm text-muted">No data yet.</p>
      </Card>
    </div>

    <Card v-if="running" title="Run trace (last 15 min)">
      <TimeSeries :series="trace" :height="180" unit="°" :sync="false" />
      <TimeSeries :series="dutyTrace" :height="120" unit="%" :decimals="0" :y-domain="[0, 100]" :sync="false" />
    </Card>

    <div class="grid gap-4 xl:grid-cols-2">
      <Card v-if="selected" :title="`Step responses · model #${selected.id}`" subtitle="Fitted first-order + dead-time curves for a 1-step of each fan">
        <template #actions>
          <select v-model.number="socket" class="input w-auto"><option v-for="s in selected.data.sockets" :key="s" :value="s - 1">CPU{{ s }}</option></select>
        </template>
        <StepResponse :steps="selected.data.steps" :socket="socket" />
        <div v-if="selected.data.quality?.warnings?.length" class="mt-3 rounded-lg border border-warn/50 px-3 py-2 text-xs">
          <div class="mb-1 font-semibold text-warn">Model #{{ selected.id }} quality warnings (not used automatically)</div>
          <ul class="list-disc space-y-0.5 pl-4 text-muted">
            <li v-for="(w, i) in selected.data.quality.warnings" :key="i">{{ w }}</li>
          </ul>
        </div>
      </Card>

      <Card title="Model history">
        <table class="w-full text-sm">
          <thead><tr class="text-left text-xs text-muted"><th class="py-1">#</th><th>Learned</th><th>Strongest fan / CPU</th><th>Warnings</th><th /></tr></thead>
          <tbody>
            <tr v-for="m in models" :key="m.id" class="cursor-pointer border-t border-line hover:bg-panel2"
              :class="selected?.id === m.id ? 'bg-panel2' : ''" @click="select(m.id)">
              <td class="num py-1.5">{{ m.id }}</td>
              <td class="text-xs">{{ fmtDateTime(m.created_ts) }}</td>
              <td class="num text-xs">
                <template v-if="m.G">
                  <span v-for="(row, s) in m.G" :key="s" class="mr-2">CPU{{ s + 1 }}: F{{ row.indexOf(Math.min(...row)) + 1 }}</span>
                </template>
              </td>
              <td class="text-xs" :class="m.quality?.warnings?.length ? 'text-warn' : 'text-muted'">{{ m.quality?.warnings?.length ?? 0 }}</td>
              <td class="text-right">
                <span v-if="m.active" class="chip border-ok/60 text-ok">active</span>
                <button v-else class="btn text-xs" @click.stop="activate(m.id)">Activate</button>
              </td>
            </tr>
            <tr v-if="!models.length"><td colspan="5" class="py-4 text-center text-muted">No models yet</td></tr>
          </tbody>
        </table>
      </Card>
    </div>
  </div>
</template>
