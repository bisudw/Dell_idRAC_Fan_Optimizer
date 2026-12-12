<script setup lang="ts">
// Compact horizontal gauge for secondary readings (inlet, exhaust, power, noise, load).
import { computed } from 'vue'

const props = withDefaults(defineProps<{
  label: string
  value: number | null
  min?: number
  max?: number
  unit?: string
  decimals?: number
  /** Value where the bar turns amber / red. */
  warnAt?: number | null
  hotAt?: number | null
  stale?: boolean
}>(), { min: 0, max: 100, unit: '', decimals: 0, warnAt: null, hotAt: null, stale: false })

const frac = computed(() => props.value === null ? 0 : Math.max(0, Math.min(1, (props.value - props.min) / (props.max - props.min))))
const color = computed(() => {
  const v = props.value
  if (v === null) return 'bg-muted'
  if (props.hotAt !== null && v >= props.hotAt) return 'bg-hot'
  if (props.warnAt !== null && v >= props.warnAt) return 'bg-warn'
  return 'bg-info'
})
</script>

<template>
  <div :class="{ 'opacity-50': stale }">
    <div class="flex items-baseline justify-between">
      <span class="card-title">{{ label }}</span>
      <span class="num text-lg font-semibold">
        {{ value === null ? '—' : value.toFixed(decimals) }}<span class="ml-0.5 text-xs text-muted">{{ unit }}</span>
        <span v-if="stale" class="ml-1 text-[10px] text-warn">STALE</span>
      </span>
    </div>
    <div class="relative mt-1 h-1.5 overflow-hidden rounded-full bg-line/60">
      <div class="absolute inset-y-0 left-0 rounded-full transition-all duration-700" :class="color" :style="{ width: `${frac * 100}%` }" />
    </div>
  </div>
</template>
