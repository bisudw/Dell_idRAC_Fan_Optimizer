<script setup lang="ts">
// Runtime overrides over the file config. The backend validates the merged result
// (ordering, cross-checks) and rejects bad values without applying anything.
import { computed, onMounted, ref } from 'vue'
import { api } from '@/api/client'
import type { AppConfig, SettingsResponse } from '@/api/types'
import Card from '@/components/ui/Card.vue'
import { useLive } from '@/stores/live'

const live = useLive()
const resp = ref<SettingsResponse | null>(null)
const form = ref<AppConfig | null>(null)
const saving = ref(false)
const error = ref('')

type Section = 'safety' | 'optimizer' | 'manual' | 'intervals' | 'curve'
interface Field { section: Section; key: string; label: string; unit: string; step?: number; help: string }

const FIELDS: Field[] = [
  { section: 'safety', key: 'auto_at', label: 'Hand to iDRAC at', unit: '°C', help: 'Any CPU at or above this: iDRAC auto takes over.' },
  { section: 'safety', key: 'back_at', label: 'Take back below', unit: '°C', help: 'Resume control when all CPUs are below this (hysteresis).' },
  { section: 'safety', key: 'emergency_at', label: 'Emergency at', unit: '°C', help: 'All fans 100 % at or above this.' },
  { section: 'safety', key: 'min_pct', label: 'Minimum duty', unit: '%', help: 'Never command less than this (10–60).' },
  { section: 'safety', key: 'up_step', label: 'Max step up', unit: '%/tick', help: 'Slew limit when speeding up.' },
  { section: 'safety', key: 'down_step', label: 'Max step down', unit: '%/tick', help: 'Slew limit when slowing down.' },
  { section: 'safety', key: 'stale_after_s', label: 'CPU data stale after', unit: 's', help: 'No fresh CPU temperature this long → iDRAC auto.' },
  { section: 'safety', key: 'fan_stale_after_s', label: 'Fan data stale after', unit: 's', help: 'No fresh fan RPM this long while in manual control → iDRAC auto.' },
  { section: 'safety', key: 'ipmi_retry_s', label: 'IPMI failure hold', unit: 's', help: 'After repeated IPMI errors stay in iDRAC auto this long.' },
  { section: 'optimizer', key: 'target_idle', label: 'Target at idle', unit: '°C', help: 'Optimizer target temperature at 0 % load.' },
  { section: 'optimizer', key: 'target_load', label: 'Target under load', unit: '°C', help: 'Optimizer target at 100 % load (≤ auto_at − margin).' },
  { section: 'optimizer', key: 'margin', label: 'Margin to iDRAC', unit: '°C', help: 'Keep targets this far below auto_at.' },
  { section: 'manual', key: 'timeout_min', label: 'Manual timeout', unit: 'min', help: 'Manual mode reverts after this.' },
  { section: 'intervals', key: 'control_s', label: 'Control interval', unit: 's', step: 0.5, help: 'Seconds between fan decisions.' },
  { section: 'intervals', key: 'fast_s', label: 'CPU sample interval', unit: 's', step: 0.5, help: 'coretemp/psutil read interval.' },
  { section: 'intervals', key: 'slow_s', label: 'IPMI sample interval', unit: 's', step: 0.5, help: 'Fan/inlet/power read interval.' },
]
const sections: { id: Section; title: string }[] = [
  { id: 'safety', title: 'Safety' }, { id: 'optimizer', title: 'Optimizer' },
  { id: 'manual', title: 'Manual' }, { id: 'intervals', title: 'Sampling' },
]

async function load() {
  const r = await live.attempt(() => api.settings())
  if (r) {
    resp.value = r
    form.value = JSON.parse(JSON.stringify(r.config))
  }
}
onMounted(load)

const get = (f: Field) => (form.value?.[f.section] as unknown as Record<string, number>)[f.key]
const set = (f: Field, v: number) => ((form.value![f.section] as unknown as Record<string, number>)[f.key] = v)
const baseVal = (f: Field) => (resp.value?.base[f.section] as unknown as Record<string, unknown>)?.[f.key]
const isOverridden = (f: Field) => resp.value?.overrides?.[f.section]?.[f.key] !== undefined

/** Overrides = every field that differs from the file config. */
const overrides = computed(() => {
  const out: Record<string, Record<string, unknown>> = {}
  if (!form.value || !resp.value) return out
  for (const s of ['safety', 'optimizer', 'manual', 'intervals', 'curve'] as Section[]) {
    const f = form.value[s] as unknown as Record<string, unknown>
    const b = resp.value.base[s] as unknown as Record<string, unknown>
    for (const k of Object.keys(f)) {
      if (f[k] !== b[k]) (out[s] ??= {})[k] = f[k]
    }
  }
  return out
})
const dirty = computed(() => JSON.stringify(form.value) !== JSON.stringify(resp.value?.config))

async function save() {
  saving.value = true
  error.value = ''
  try {
    const r = await api.putSettings(overrides.value)
    live.toast('Settings saved', 'ok')
    live.config = r.config
    await load()
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e)
  } finally {
    saving.value = false
  }
}

async function resetAll() {
  if (!confirm('Remove all dashboard overrides and use the file config?')) return
  await live.attempt(() => api.putSettings({}), 'Overrides cleared')
  await live.refreshConfig()
  await load()
}
</script>

<template>
  <div v-if="form" class="space-y-4">
    <div class="flex flex-wrap items-center gap-2">
      <button class="btn btn-primary" :disabled="!dirty || saving" @click="save">{{ saving ? 'Saving…' : 'Save' }}</button>
      <button class="btn" :disabled="!dirty" @click="load">Discard</button>
      <button class="btn" @click="resetAll">Reset to file config</button>
      <span class="text-xs text-muted">Values marked ● override the config file. Changes apply immediately.</span>
    </div>
    <div v-if="error" class="rounded-lg border border-hot/60 bg-hot/10 px-4 py-2 text-sm text-hot">Rejected: {{ error }}</div>

    <div class="grid gap-4 lg:grid-cols-2">
      <Card v-for="s in sections" :key="s.id" :title="s.title">
        <div class="space-y-3">
          <div v-for="f in FIELDS.filter((x) => x.section === s.id)" :key="f.key" class="grid grid-cols-[1fr_8rem] items-center gap-3">
            <div>
              <div class="text-sm font-semibold">
                {{ f.label }} <span v-if="isOverridden(f)" class="text-accent" title="Overridden">●</span>
              </div>
              <div class="text-[11px] text-muted">{{ f.help }} <span class="font-mono">(file: {{ baseVal(f) }})</span></div>
            </div>
            <div class="flex items-center gap-1">
              <input class="input text-right" type="number" :step="f.step ?? 1" :value="get(f)" @input="set(f, Number(($event.target as HTMLInputElement).value))" />
              <span class="w-10 text-xs text-muted">{{ f.unit }}</span>
            </div>
          </div>
        </div>
      </Card>

      <Card title="Fan curve" subtitle="TEMP:PCT pairs. Edit graphically on the Analysis page.">
        <input v-model="form.curve.points" class="input" />
        <p class="mt-2 text-[11px] text-muted">File: <span class="font-mono">{{ resp?.base.curve.points }}</span></p>
      </Card>

      <Card title="Read-only (config file)">
        <dl class="grid grid-cols-2 gap-y-1 text-sm">
          <dt class="text-muted">Backend</dt><dd class="font-mono">{{ form.hardware.backend }}</dd>
          <dt class="text-muted">Fans / sockets</dt><dd class="font-mono">{{ form.hardware.fan_count }} / {{ form.hardware.socket_count }}</dd>
          <dt class="text-muted">Database</dt><dd class="break-all font-mono">{{ form.storage.path }}</dd>
          <dt class="text-muted">Webhook</dt><dd class="break-all font-mono">{{ form.alerts.webhook_url || '—' }}</dd>
          <dt class="text-muted">Startup mode</dt><dd class="font-mono">{{ form.startup.mode }}</dd>
          <dt class="text-muted">Listen</dt><dd class="font-mono">{{ form.server.host }}:{{ form.server.port }}</dd>
        </dl>
      </Card>
    </div>
  </div>
</template>
