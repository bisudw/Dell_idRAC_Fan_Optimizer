<script setup lang="ts">
// Fan tachometer: RPM needle plus outer ring showing the commanded duty.
import { computed } from 'vue'
import AnalogGauge from './AnalogGauge.vue'

const props = withDefaults(defineProps<{
  rpm: number | null
  cmdPct: number | null
  label: string
  maxRpm?: number
  failed?: boolean
}>(), { maxRpm: 16000, failed: false })

const zones = computed(() => [
  { from: 0, to: 1000, color: 'rgb(var(--hot))' }, // stalled / failed
  { from: props.maxRpm * 0.8, to: props.maxRpm, color: 'rgb(var(--accent))' },
])
</script>

<template>
  <AnalogGauge
    :value="rpm" :min="0" :max="maxRpm" :major-step="2000" :minor-per-major="4" :label-div="1000"
    :label="label" unit="RPM" :zones="zones" :ring="cmdPct === null ? null : cmdPct / 100"
    :ring-label="cmdPct === null ? 'iDRAC' : `${cmdPct}% duty`" :alert="failed" />
</template>
