<script setup lang="ts">
defineProps<{ title?: string; subtitle?: string }>()
</script>

<template>
  <section class="card flex flex-col p-4">
    <header v-if="title || $slots.actions" class="mb-3 flex items-start justify-between gap-3">
      <div>
        <h2 class="card-title">{{ title }}</h2>
        <p v-if="subtitle" class="mt-0.5 text-xs text-muted">{{ subtitle }}</p>
      </div>
      <div class="flex shrink-0 items-center gap-2"><slot name="actions" /></div>
    </header>
    <div class="min-h-0 flex-1"><slot /></div>
  </section>
</template>
