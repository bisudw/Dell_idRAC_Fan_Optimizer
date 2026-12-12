<script setup lang="ts">
// Emergency cool: all fans 100 %. Arming takes two clicks (avoid accidental jet-engine);
// disarming is one click.
import { computed, ref } from 'vue'
import { useLive } from '@/stores/live'

withDefaults(defineProps<{ big?: boolean }>(), { big: false })
const live = useLive()
const armed = ref(false)
let timer: number | undefined
const active = computed(() => live.mode === 'emergency')

async function click() {
  if (active.value) {
    await live.setEmergency(false)
    return
  }
  if (!armed.value) {
    armed.value = true
    timer = window.setTimeout(() => (armed.value = false), 3000)
    return
  }
  window.clearTimeout(timer)
  armed.value = false
  await live.setEmergency(true)
}
</script>

<template>
  <button @click="click"
    class="relative overflow-hidden rounded-xl border-2 font-display font-semibold uppercase tracking-widest transition"
    :class="[
      big ? 'w-full px-4 py-4 text-sm' : 'px-3 py-1.5 text-[11px]',
      active ? 'animate-pulse border-hot bg-hot text-white shadow-[0_0_24px_rgb(var(--hot)/0.7)]'
        : armed ? 'border-hot bg-hot/25 text-hot'
          : 'border-hot/60 text-hot hover:bg-hot/10',
    ]">
    <span v-if="active">■ Stop emergency</span>
    <span v-else-if="armed">Click again: 100 %</span>
    <span v-else>⚠ Emergency cool</span>
  </button>
</template>
