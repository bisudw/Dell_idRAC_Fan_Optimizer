<script setup lang="ts">
// Segmented mode selector. Learn and Manual have their own pages with parameters,
// so they navigate there instead of switching blindly.
import { useRouter } from 'vue-router'
import { useLive } from '@/stores/live'
import { MODES } from '@/utils/format'

withDefaults(defineProps<{ compact?: boolean }>(), { compact: false })
const live = useLive()
const router = useRouter()

async function pick(id: (typeof MODES)[number]['id']) {
  if (id === 'learn') return router.push('/learn')
  if (id === 'manual' && live.mode !== 'manual') return router.push('/manual')
  if (live.mode === 'learn' && !confirm('Learning is running. Switching mode aborts it. Continue?')) return
  await live.setMode(id)
}
</script>

<template>
  <div class="inline-flex flex-wrap gap-1 rounded-xl border border-line bg-panel2 p-1">
    <button v-for="m in MODES" :key="m.id" :title="m.hint" @click="pick(m.id)"
      class="rounded-lg px-3 py-1.5 text-xs font-semibold uppercase tracking-wider transition"
      :class="[live.mode === m.id ? 'bg-fg text-bg shadow' : 'text-muted hover:text-fg', compact ? 'px-2' : '']">
      {{ m.label }}
    </button>
  </div>
</template>
