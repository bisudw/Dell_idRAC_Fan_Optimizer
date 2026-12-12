<script setup lang="ts">
// Event log: filter by level, source and text. Reloads when a live event arrives.
import { computed, onMounted, ref, watch } from 'vue'
import { api } from '@/api/client'
import type { EventRow } from '@/api/types'
import Card from '@/components/ui/Card.vue'
import { useLive } from '@/stores/live'
import { fmtDateTime } from '@/utils/format'

const live = useLive()
const rows = ref<EventRow[]>([])
const level = ref('')
const source = ref('')
const q = ref('')
const limit = ref(300)

async function load() {
  const r = await live.attempt(() => api.events(level.value || undefined, limit.value))
  if (r) rows.value = r.events
}
onMounted(load)
watch([level, limit], load)
watch(() => live.events.length, load)

const sources = computed(() => [...new Set(rows.value.map((r) => r.source))].sort())
const filtered = computed(() => rows.value.filter((r) =>
  (!source.value || r.source === source.value) && (!q.value || r.message.toLowerCase().includes(q.value.toLowerCase()))))

const LEVEL_CLASS: Record<string, string> = {
  info: 'border-info/50 text-info', warning: 'border-warn/60 text-warn', error: 'border-hot/60 text-hot', critical: 'border-hot bg-hot/15 text-hot',
}

function exportCsv() {
  const esc = (s: string) => `"${s.replace(/"/g, '""')}"`
  const csv = ['time,level,source,message,data', ...filtered.value.map((r) =>
    [new Date(r.ts * 1000).toISOString(), r.level, r.source, esc(r.message), esc(r.data_json ?? '')].join(','))].join('\n')
  const a = document.createElement('a')
  a.href = URL.createObjectURL(new Blob([csv], { type: 'text/csv' }))
  a.download = `fancontrol-events-${Date.now()}.csv`
  a.click()
  URL.revokeObjectURL(a.href)
}
</script>

<template>
  <Card title="Events">
    <template #actions>
      <button class="btn" @click="exportCsv">Export CSV</button>
      <button class="btn" @click="load">Refresh</button>
    </template>
    <div class="mb-3 grid gap-2 sm:grid-cols-4">
      <select v-model="level" class="input">
        <option value="">All levels</option>
        <option value="info">Info</option><option value="warning">Warning</option>
        <option value="error">Error</option><option value="critical">Critical</option>
      </select>
      <select v-model="source" class="input">
        <option value="">All sources</option>
        <option v-for="s in sources" :key="s" :value="s">{{ s }}</option>
      </select>
      <input v-model="q" class="input" placeholder="Search message…" />
      <select v-model.number="limit" class="input">
        <option :value="100">Last 100</option><option :value="300">Last 300</option><option :value="1000">Last 1000</option>
      </select>
    </div>
    <div class="max-h-[70vh] overflow-auto">
      <table class="w-full text-sm">
        <thead class="sticky top-0 bg-panel text-left text-xs text-muted">
          <tr><th class="py-1 pr-3">Time</th><th class="pr-3">Level</th><th class="pr-3">Source</th><th>Message</th></tr>
        </thead>
        <tbody>
          <tr v-for="(r, i) in filtered" :key="`${r.ts}-${i}`" class="border-t border-line align-top">
            <td class="num whitespace-nowrap py-1.5 pr-3 text-xs text-muted">{{ fmtDateTime(r.ts) }}</td>
            <td class="pr-3"><span class="chip" :class="LEVEL_CLASS[r.level] ?? 'border-line text-muted'">{{ r.level }}</span></td>
            <td class="pr-3 font-mono text-xs">{{ r.source }}</td>
            <td>
              {{ r.message }}
              <div v-if="r.data_json && r.data_json !== 'null'" class="mt-0.5 break-all font-mono text-[11px] text-muted">{{ r.data_json }}</div>
            </td>
          </tr>
          <tr v-if="!filtered.length"><td colspan="4" class="py-6 text-center text-muted">No events</td></tr>
        </tbody>
      </table>
    </div>
  </Card>
</template>
