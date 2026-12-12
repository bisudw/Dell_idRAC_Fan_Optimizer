<script setup lang="ts">
// Analysis: temperature vs RPM, PWM → RPM, learned influence matrix, curve editor.
import { computed, onMounted, ref, watch } from 'vue'
import { api } from '@/api/client'
import type { ModelRow } from '@/api/types'
import CurveEditor from '@/components/charts/CurveEditor.vue'
import Heatmap from '@/components/charts/Heatmap.vue'
import PwmRpmChart from '@/components/charts/PwmRpmChart.vue'
import ScatterTempRpm, { type ScatterGroup } from '@/components/charts/ScatterTempRpm.vue'
import Card from '@/components/ui/Card.vue'
import { useLive } from '@/stores/live'
import { fmt, fmtDateTime, MODE_COLOR, MODE_LABEL, SERIES } from '@/utils/format'
import { DEFAULT_SAFETY } from '@/utils/thermal'

const live = useLive()
const RANGES = [{ id: '1h', s: 3600 }, { id: '6h', s: 21600 }, { id: '24h', s: 86400 }, { id: '7d', s: 604800 }]

// ---------------------------------------------------------------- scatter
const range = ref(RANGES[0])
const socket = ref(0)
const fan = ref(0)
const groupBy = ref<'load' | 'mode'>('mode')
const raw = ref<number[][]>([])
async function loadScatter() {
  const to = Date.now() / 1000
  const r = await live.attempt(() => api.scatter(`cpu${socket.value}_temp`, `fan${fan.value}_rpm`, `cpu${socket.value}_load`, to - range.value.s, to, ['mode']))
  if (r) raw.value = r.points
}
const groups = computed<ScatterGroup[]>(() => {
  if (groupBy.value === 'load') return [{ label: 'All samples', color: 'rgb(var(--fg))', points: raw.value }]
  const byCode = Object.fromEntries(Object.entries(live.status?.mode_codes ?? {}).map(([k, v]) => [Math.round(v), k]))
  const m = new Map<string, number[][]>()
  for (const p of raw.value) {
    const name = byCode[Math.round(p[3])] ?? 'other'
    if (!m.has(name)) m.set(name, [])
    m.get(name)!.push(p)
  }
  return [...m.entries()].map(([name, pts]) => ({ label: MODE_LABEL[name] ?? name, color: MODE_COLOR[name] ?? '#888', points: pts }))
})
watch([range, socket, fan], loadScatter)

// ------------------------------------------------------------------ model
const model = ref<ModelRow | null>(null)
async function loadModel() {
  const r = await live.attempt(() => api.model())
  if (r) model.value = r.model
}

// PWM → RPM live samples per fan.
const pwmLive = ref<[number, number][][]>([])
async function loadPwm() {
  const to = Date.now() / 1000
  const res = await Promise.all(Array.from({ length: live.fanCount }, (_, i) =>
    api.scatter(`fan${i}_cmd_pct`, `fan${i}_rpm`, undefined, to - range.value.s, to).catch(() => ({ points: [] }))))
  pwmLive.value = res.map((r) => r.points.map((p) => [p[0], p[1]] as [number, number]))
}

// ------------------------------------------------------------------ curve
const safety = computed(() => live.config?.safety ?? DEFAULT_SAFETY)
const curvePts = ref<[number, number][]>([])
const savedCurve = ref('')
const parse = (s: string) => s.trim().split(/\s+/).map((p) => p.split(':').map(Number) as [number, number])
const serialize = (p: [number, number][]) => p.map(([t, d]) => `${t}:${d}`).join(' ')
watch(() => live.config?.curve.points, (p) => {
  if (p && p !== savedCurve.value) {
    savedCurve.value = p
    curvePts.value = parse(p)
  }
}, { immediate: true })
const curveDirty = computed(() => serialize(curvePts.value) !== savedCurve.value)

async function saveCurve() {
  // PUT replaces all overrides, so merge with what is stored.
  const s = await live.attempt(() => api.settings())
  if (!s) return
  const ov = JSON.parse(JSON.stringify(s.overrides ?? {})) as Record<string, Record<string, unknown>>
  const pts = serialize(curvePts.value)
  if (pts === s.base.curve.points) delete ov.curve
  else ov.curve = { points: pts }
  const r = await live.attempt(() => api.putSettings(ov), 'Curve saved')
  if (r) {
    live.config = r.config
    savedCurve.value = r.config.curve.points
  }
}
function revertCurve() {
  curvePts.value = parse(savedCurve.value)
}
async function resetCurveToFile() {
  const s = await live.attempt(() => api.settings())
  if (s) curvePts.value = parse(s.base.curve.points)
}

onMounted(() => {
  loadScatter()
  loadModel()
  loadPwm()
})
const liveTemps = computed(() => live.tick?.cpu.map((c) => c.temp) ?? [])
</script>

<template>
  <div class="space-y-4">
    <Card title="Temperature vs fan speed" subtitle="Each dot = one control tick. Lines = least-squares fit per group.">
      <template #actions>
        <select v-model.number="socket" class="input w-auto"><option v-for="s in live.socketCount" :key="s" :value="s - 1">CPU{{ s }}</option></select>
        <select v-model.number="fan" class="input w-auto"><option v-for="f in live.fanCount" :key="f" :value="f - 1">Fan {{ f }}</option></select>
        <select v-model="groupBy" class="input w-auto"><option value="mode">By mode</option><option value="load">Colour by load</option></select>
        <select v-model="range" class="input w-auto"><option v-for="r in RANGES" :key="r.id" :value="r">{{ r.id }}</option></select>
      </template>
      <ScatterTempRpm :groups="groups" :x-label="`CPU${socket + 1} °C`" :y-label="`Fan ${fan + 1} RPM`" c-label="CPU load" :color-by-c="groupBy === 'load'" />
    </Card>

    <div class="grid gap-4 xl:grid-cols-2">
      <Card title="Fan → CPU influence" :subtitle="model ? `Model #${model.id} · learned ${fmtDateTime(model.data.created_ts)}` : 'No model yet'">
        <template #actions><RouterLink to="/learn" class="btn">{{ model ? 'Re-learn' : 'Run Learn' }}</RouterLink></template>
        <template v-if="model">
          <Heatmap :matrix="model.data.G" />
          <dl class="mt-3 grid grid-cols-2 gap-y-1 text-sm sm:grid-cols-4">
            <template v-for="(tau, s) in model.data.tau_s" :key="s">
              <dt class="text-muted">τ CPU{{ s + 1 }}</dt><dd class="num">{{ fmt(tau) }} s</dd>
            </template>
            <dt class="text-muted">Inlet at learn</dt><dd class="num">{{ fmt(model.data.inlet_c, 1) }} °C</dd>
            <dt class="text-muted">Live confidence</dt>
            <dd class="num">{{ live.tick?.optimized?.confidence != null ? `${fmt(live.tick.optimized.confidence * 100)}%` : 'n/a (not optimizing)' }}</dd>
          </dl>
          <ul v-if="model.data.quality.warnings?.length" class="mt-2 list-disc pl-5 text-xs text-warn">
            <li v-for="w in model.data.quality.warnings" :key="w">{{ w }}</li>
          </ul>
        </template>
        <p v-else class="text-sm text-muted">Learn mode measures how much each fan cools each CPU. The optimizer needs this model.</p>
      </Card>

      <Card title="Duty → RPM" subtitle="Lines: fitted during Learn. Dots: recent live samples.">
        <PwmRpmChart :fits="model?.data.rpm_fit ?? null" :live="pwmLive" />
        <div class="mt-1 flex flex-wrap gap-3 text-[11px]">
          <span v-for="f in live.fanCount" :key="f" class="flex items-center gap-1"><span class="inline-block h-2 w-3 rounded" :style="{ background: SERIES[(f - 1) % SERIES.length] }" />Fan {{ f }}</span>
        </div>
      </Card>
    </div>

    <Card title="Fan curve editor" subtitle="Used by Curve mode and as the optimizer's safety floor when its confidence is low.">
      <template #actions>
        <button class="btn" @click="resetCurveToFile">File default</button>
        <button class="btn" :disabled="!curveDirty" @click="revertCurve">Revert</button>
        <button class="btn btn-primary" :disabled="!curveDirty" @click="saveCurve">Save curve</button>
      </template>
      <CurveEditor v-model:points="curvePts" :live="liveTemps" :auto-at="safety.auto_at" :emergency-at="safety.emergency_at" :min-pct="safety.min_pct" />
      <div class="mt-2 font-mono text-xs text-muted">{{ serialize(curvePts) }}</div>
    </Card>
  </div>
</template>
