<script setup lang="ts">
// Noise-vs-cooling priority for Optimized mode. Each preset sets the CPU targets
// (idle / under load); higher targets let the governor run the fans slower.
import { computed, ref } from 'vue'
import type { Priority } from '@/api/types'
import { useLive } from '@/stores/live'

withDefaults(defineProps<{ compact?: boolean }>(), { compact: false })

const live = useLive()
const busy = ref(false)

/** Mirrors backend PRIORITY_PRESETS (config.py). */
const PRESETS: { id: Priority; label: string; idle?: number; load?: number; hint: string }[] = [
  { id: 'quiet', label: 'Quiet', idle: 65, load: 70, hint: 'Lowest noise; CPUs run warmer (still below iDRAC hand-over).' },
  { id: 'balanced', label: 'Balanced', idle: 60, load: 68, hint: 'Moderate noise and temperatures.' },
  { id: 'performance', label: 'Performance', idle: 52, load: 65, hint: 'Coolest CPUs; fans louder.' },
  { id: 'custom', label: 'Custom', hint: 'Targets from Settings → Optimizer.' },
]
const current = computed<Priority>(() => live.config?.optimizer.priority ?? 'custom')
const targetsOf = (p: (typeof PRESETS)[number]) =>
  p.id === 'custom' ? [live.config?.optimizer.target_idle, live.config?.optimizer.target_load] : [p.idle, p.load]

async function pick(p: Priority) {
  if (p === current.value || busy.value) return
  busy.value = true
  try {
    await live.patchSettings('optimizer', { priority: p }, `Priority: ${p}`)
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <div>
    <div class="grid grid-cols-4 gap-1 rounded-lg border border-line bg-panel2 p-1" role="radiogroup" aria-label="Optimizer priority">
      <button v-for="p in PRESETS" :key="p.id" role="radio" :aria-checked="current === p.id" :disabled="busy" :title="p.hint"
        class="rounded-md px-2 py-1.5 text-xs font-semibold uppercase tracking-wider transition"
        :class="current === p.id ? 'bg-accent text-white shadow' : 'text-muted hover:text-fg'"
        @click="pick(p.id)">
        <div>{{ p.label }}</div>
        <div v-if="!compact" class="num text-[10px] font-normal normal-case opacity-80">{{ targetsOf(p)[0] ?? '—' }}° / {{ targetsOf(p)[1] ?? '—' }}°</div>
      </button>
    </div>
    <p v-if="!compact" class="mt-1 text-[11px] text-muted">CPU target at idle / under load. Used in Optimized mode; safety limits always apply.</p>
  </div>
</template>
