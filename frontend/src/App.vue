<script setup lang="ts">
import { computed, onMounted } from 'vue'
import { routes } from './router'
import { useLive } from './stores/live'
import EmergencyButton from './components/ui/EmergencyButton.vue'
import { FLAG_LABEL, MODE_COLOR, MODE_LABEL } from './utils/format'

const live = useLive()
onMounted(() => live.start())

const flags = computed(() => live.safety.filter((f) => f !== 'ok'))
const stale = computed(() => live.tick?.stale ?? [])
</script>

<template>
  <div class="flex min-h-screen flex-col">
    <!-- Top bar -->
    <header class="sticky top-0 z-30 border-b border-line bg-bg/85 backdrop-blur">
      <div class="mx-auto flex max-w-[1600px] flex-wrap items-center gap-x-4 gap-y-2 px-4 py-2">
        <RouterLink to="/" class="flex items-center gap-2">
          <svg viewBox="0 0 32 32" class="h-7 w-7"><circle cx="16" cy="16" r="14" fill="#111" stroke="rgb(var(--accent))" stroke-width="3" /><path d="M16 16 L24 9" stroke="white" stroke-width="2.5" stroke-linecap="round" /></svg>
          <div class="leading-tight">
            <div class="font-display text-sm font-semibold tracking-widest">R720 FAN CONTROL</div>
            <div class="text-[10px] uppercase tracking-[0.2em] text-muted">intelligent thermal management</div>
          </div>
        </RouterLink>

        <nav class="order-last -mx-1 flex w-full gap-1 overflow-x-auto lg:order-none lg:w-auto">
          <RouterLink v-for="r in routes" :key="r.path" :to="r.path"
            class="whitespace-nowrap rounded-lg px-3 py-1.5 text-xs font-semibold uppercase tracking-wider text-muted transition hover:text-fg"
            active-class="!text-fg bg-panel2" exact-active-class="!text-fg bg-panel2">{{ r.name }}</RouterLink>
        </nav>

        <div class="ml-auto flex items-center gap-2">
          <span v-if="live.status?.is_mock" class="chip border-warn/60 text-warn" title="Simulated hardware">SIM</span>
          <span v-if="live.mode" class="chip" :style="{ borderColor: MODE_COLOR[live.mode], color: MODE_COLOR[live.mode] }">
            {{ MODE_LABEL[live.mode] }}
          </span>
          <span class="chip" :class="live.connected ? 'border-ok/60 text-ok' : 'border-hot/60 text-hot'">
            <span class="h-1.5 w-1.5 rounded-full" :class="live.connected ? 'bg-ok' : 'animate-pulse bg-hot'" />
            {{ live.connected ? 'Live' : 'Offline' }}
          </span>
          <button class="btn btn-ghost px-2" :title="live.dark ? 'Light theme' : 'Dark theme'" @click="live.toggleTheme()">
            {{ live.dark ? '☀' : '☾' }}
          </button>
          <EmergencyButton />
        </div>
      </div>
    </header>

    <!-- Banners -->
    <div class="mx-auto w-full max-w-[1600px] space-y-2 px-4 pt-3 empty:hidden">
      <div v-if="!live.connected && live.status" class="rounded-lg border border-hot/50 bg-hot/10 px-4 py-2 text-sm text-hot">
        Lost connection to the controller. Readings are frozen. The server keeps controlling fans on its own; reconnecting…
      </div>
      <div v-if="live.status && !live.status.fan_control_supported" class="rounded-lg border border-hot/50 bg-hot/10 px-4 py-2 text-sm text-hot">
        This iDRAC firmware rejects raw fan commands. Only monitoring is possible; iDRAC keeps control.
      </div>
      <div v-if="flags.length" class="flex flex-wrap items-center gap-2 rounded-lg border border-hot/60 bg-hot/10 px-4 py-2 text-sm">
        <span class="font-display text-xs font-semibold tracking-widest text-hot">SAFETY OVERRIDE</span>
        <span v-for="f in flags" :key="f" class="chip border-hot/60 text-hot">{{ FLAG_LABEL[f] ?? f }}</span>
        <span class="text-muted">{{ live.status?.last_trip }}</span>
      </div>
      <div v-else-if="stale.length" class="rounded-lg border border-warn/50 bg-warn/10 px-4 py-1.5 text-xs text-warn">
        Stale readings: {{ stale.join(', ') }}
      </div>
      <div v-if="live.tick?.note" class="rounded-lg border border-info/40 bg-info/10 px-4 py-1.5 text-xs text-info">
        {{ live.tick.note }}
      </div>
    </div>

    <main class="mx-auto w-full max-w-[1600px] flex-1 px-4 py-4">
      <RouterView v-slot="{ Component }">
        <KeepAlive include="Live"><component :is="Component" /></KeepAlive>
      </RouterView>
    </main>

    <!-- Toasts -->
    <div class="pointer-events-none fixed bottom-4 right-4 z-50 flex w-80 flex-col gap-2">
      <TransitionGroup name="toast">
        <div v-for="t in live.toasts" :key="t.id" class="pointer-events-auto rounded-lg border px-3 py-2 text-sm shadow-xl backdrop-blur"
          :class="{ 'border-ok/60 bg-ok/15': t.kind === 'ok', 'border-hot/60 bg-hot/15': t.kind === 'error', 'border-info/60 bg-panel/95': t.kind === 'info' }">
          {{ t.text }}
        </div>
      </TransitionGroup>
    </div>
  </div>
</template>

<style>
.toast-enter-active, .toast-leave-active { transition: all .25s ease; }
.toast-enter-from, .toast-leave-to { opacity: 0; transform: translateX(20px); }
</style>
