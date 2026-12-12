<script setup lang="ts">
// Small-multiple bar charts: one panel per metric, one bar per mode.
// The best bar per metric is outlined (lower is better for every metric shown).
import { computed } from 'vue'
import { MODE_COLOR, MODE_LABEL } from '@/utils/format'

export interface Metric {
  label: string
  unit: string
  decimals?: number
  values: Record<string, number | null>
}

const props = defineProps<{ metrics: Metric[] }>()

const panels = computed(() => props.metrics.map((m) => {
  const entries = Object.entries(m.values)
  const nums = entries.map(([, v]) => v).filter((v): v is number => v !== null)
  const max = Math.max(...nums, 1e-9)
  const min = Math.min(...nums)
  // dB and °C have large offsets; scale bars from a floor so differences are visible.
  const floor = m.unit === 'dB' || m.unit === '°C' ? Math.max(0, min - (max - min) * 1.5 - 1) : 0
  const best = nums.length ? Math.min(...nums) : null
  return {
    ...m,
    bars: entries.map(([mode, v]) => ({
      mode, v,
      frac: v === null ? 0 : (v - floor) / Math.max(1e-9, max - floor),
      best: v !== null && v === best && nums.length > 1,
    })),
  }
}))
</script>

<template>
  <div class="grid grid-cols-2 gap-3 md:grid-cols-3 xl:grid-cols-6">
    <div v-for="p in panels" :key="p.label" class="rounded-lg border border-line bg-panel2 p-3">
      <div class="card-title mb-2">{{ p.label }}</div>
      <div class="flex h-32 items-end gap-2">
        <div v-for="b in p.bars" :key="b.mode" class="flex flex-1 flex-col items-center justify-end">
          <span class="num mb-1 text-[11px]" :class="b.best ? 'font-bold text-ok' : ''">{{ b.v === null ? '—' : b.v.toFixed(p.decimals ?? 1) }}</span>
          <div class="w-full rounded-t transition-all duration-700"
            :style="{ height: `${Math.max(2, b.frac * 96)}px`, background: MODE_COLOR[b.mode] ?? '#888', outline: b.best ? '2px solid rgb(var(--ok))' : 'none', outlineOffset: '1px' }" />
        </div>
      </div>
      <div class="mt-1 flex gap-2">
        <span v-for="b in p.bars" :key="b.mode" class="flex-1 truncate text-center text-[10px] text-muted">{{ MODE_LABEL[b.mode] ?? b.mode }}</span>
      </div>
      <div class="mt-0.5 text-center text-[10px] text-muted">{{ p.unit }}</div>
    </div>
  </div>
</template>
