<script setup lang="ts">
// Manual duty control. The backend still applies safety rules, the min_pct floor and
// slew limits, and reverts to the previous mode after manual.timeout_min.
import { computed, ref, watch } from 'vue'
import { api } from '@/api/client'
import Card from '@/components/ui/Card.vue'
import { useLive } from '@/stores/live'
import { fmt, fmtDuration, MODE_LABEL } from '@/utils/format'
import { DEFAULT_SAFETY } from '@/utils/thermal'

const live = useLive()
const t = computed(() => live.tick)
const minPct = computed(() => (live.config?.safety ?? DEFAULT_SAFETY).min_pct)
const perFan = ref(false)
const global = ref(40)
const fans = ref<number[]>([])
const autoApply = ref(true)
const active = computed(() => live.mode === 'manual')
let debounce: number | undefined

// Start sliders from what the fans are doing now.
watch(() => live.fanCount, (n) => {
  const cur = t.value?.fans.map((f) => f.cmd_pct ?? 40) ?? []
  fans.value = Array.from({ length: n }, (_, i) => Math.max(minPct.value, cur[i] ?? 40))
  global.value = Math.max(minPct.value, Math.round(cur.reduce((a, b) => a + b, 0) / Math.max(1, cur.length)) || 40)
}, { immediate: true })

async function apply() {
  const body = perFan.value ? { fans: fans.value.map((v) => Math.round(v)) } : { global_pct: Math.round(global.value) }
  await live.attempt(() => api.manual(body), active.value ? undefined : 'Manual mode on')
  await live.refreshStatus()
}

function changed() {
  if (!autoApply.value || !active.value) return
  window.clearTimeout(debounce)
  debounce = window.setTimeout(apply, 250)
}

async function leave() {
  const prev = live.status?.manual_previous ?? 'curve'
  await live.setMode(prev === 'manual' || prev === 'emergency' || prev === 'learn' ? 'curve' : prev)
}

const presets = [20, 30, 40, 60, 80, 100]

// Simulator controls.
const simLoad = ref<(number | null)[]>([null, null])
async function setSim(s: number, v: number | null) {
  simLoad.value[s] = v
  await live.attempt(() => api.simLoad(s, v))
}
</script>

<template>
  <div class="grid gap-4 lg:grid-cols-3">
    <Card title="Manual control" class="lg:col-span-2"
      :subtitle="active ? `Active · reverts in ${fmtDuration(t?.manual_remaining_s)}` : `Current mode: ${MODE_LABEL[live.mode ?? ''] ?? '—'}. Apply to take manual control.`">
      <template #actions>
        <label class="flex items-center gap-2 text-xs"><input v-model="perFan" type="checkbox" /> per fan</label>
        <label class="flex items-center gap-2 text-xs"><input v-model="autoApply" type="checkbox" /> live apply</label>
      </template>

      <div v-if="!perFan" class="space-y-4">
        <div class="flex items-end gap-4">
          <div class="font-display text-6xl font-semibold tabular-nums">{{ global }}<span class="text-2xl text-muted">%</span></div>
          <div class="pb-2 text-sm text-muted">all fans</div>
        </div>
        <input v-model.number="global" type="range" :min="minPct" max="100" step="1" class="w-full" @input="changed" />
        <div class="flex flex-wrap gap-2">
          <button v-for="p in presets" :key="p" class="btn" :disabled="p < minPct" @click="global = p; changed()">{{ p }}%</button>
        </div>
      </div>

      <div v-else class="grid grid-cols-3 gap-4 sm:grid-cols-6">
        <div v-for="(_, i) in fans" :key="i" class="flex flex-col items-center gap-2">
          <div class="card-title">Fan {{ i + 1 }}</div>
          <input v-model.number="fans[i]" type="range" :min="minPct" max="100" step="1" class="h-40 [writing-mode:vertical-lr] [direction:rtl]" @input="changed" />
          <div class="num text-lg font-semibold">{{ fans[i] }}%</div>
          <div class="num text-xs text-muted">{{ fmt(t?.fans[i]?.rpm) }} rpm</div>
        </div>
      </div>

      <div class="mt-5 flex flex-wrap gap-2">
        <button class="btn btn-primary" @click="apply">{{ active ? 'Apply' : 'Take manual control' }}</button>
        <button v-if="active" class="btn" @click="leave">Leave manual</button>
        <span class="self-center text-xs text-muted">Floor {{ minPct }}% and slew limits still apply. Safety overrides always win.</span>
      </div>
    </Card>

    <Card title="Live feedback">
      <table class="w-full text-sm">
        <thead><tr class="text-left text-xs text-muted"><th>Fan</th><th class="text-right">Cmd</th><th class="text-right">RPM</th></tr></thead>
        <tbody>
          <tr v-for="(f, i) in t?.fans ?? []" :key="i" class="border-t border-line">
            <td class="py-1">Fan {{ i + 1 }}</td>
            <td class="num text-right">{{ f.cmd_pct === null ? 'auto' : `${f.cmd_pct}%` }}</td>
            <td class="num text-right" :class="f.rpm < 500 ? 'text-hot' : ''">{{ fmt(f.rpm) }}</td>
          </tr>
        </tbody>
      </table>
      <div class="mt-3 space-y-1 text-sm">
        <div v-for="(c, s) in t?.cpu ?? []" :key="s" class="flex justify-between">
          <span class="text-muted">CPU{{ s + 1 }}</span><span class="num">{{ fmt(c.temp) }}°C · {{ fmt(c.load) }}%</span>
        </div>
        <div class="flex justify-between"><span class="text-muted">Noise</span><span class="num">{{ fmt(t?.noise_db, 1) }} dB</span></div>
      </div>
    </Card>

    <Card v-if="live.status?.is_mock" title="Simulator workload" subtitle="Mock backend only: hold CPU load fixed" class="lg:col-span-3">
      <div class="grid gap-4 sm:grid-cols-2">
        <div v-for="s in live.socketCount" :key="s">
          <div class="flex items-center justify-between text-sm">
            <span>CPU{{ s }} load</span>
            <span class="num">{{ simLoad[s - 1] === null ? 'synthetic' : `${simLoad[s - 1]}%` }}</span>
          </div>
          <input type="range" min="0" max="100" step="5" class="w-full" :value="simLoad[s - 1] ?? 30"
            @change="setSim(s - 1, Number(($event.target as HTMLInputElement).value))" />
          <button class="btn mt-1 text-xs" @click="setSim(s - 1, null)">Release</button>
        </div>
      </div>
    </Card>
  </div>
</template>
