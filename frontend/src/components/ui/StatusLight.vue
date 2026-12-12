<script setup lang="ts">
// Dashboard warning lamp: dark when off, glowing when lit (like a car's tell-tales).
withDefaults(defineProps<{ label: string; on: boolean; color?: 'hot' | 'warn' | 'info' | 'ok'; blink?: boolean }>(),
  { color: 'hot', blink: false })
const glow: Record<string, string> = {
  hot: 'border-hot bg-hot/15 text-hot shadow-[0_0_12px_rgb(var(--hot)/0.6)]',
  warn: 'border-warn bg-warn/15 text-warn shadow-[0_0_12px_rgb(var(--warn)/0.5)]',
  info: 'border-info bg-info/15 text-info shadow-[0_0_12px_rgb(var(--info)/0.5)]',
  ok: 'border-ok bg-ok/15 text-ok shadow-[0_0_12px_rgb(var(--ok)/0.5)]',
}
</script>

<template>
  <div class="rounded-md border px-2 py-1 text-center font-display text-[10px] font-semibold tracking-widest transition-all"
    :class="[on ? glow[color] : 'border-line text-muted/40', on && blink ? 'animate-pulse' : '']">
    {{ label }}
  </div>
</template>
