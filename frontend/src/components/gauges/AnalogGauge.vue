<script setup lang="ts">
// Instrument-cluster analog gauge. D3 builds the scale/arcs and animates the needle;
// Vue owns the DOM. 270° sweep, 0 at lower-left like a Porsche tachometer.
import * as d3 from 'd3'
import { computed, onMounted, ref, watch } from 'vue'

export interface Zone { from: number; to: number; color: string }

const props = withDefaults(defineProps<{
  value: number | null
  min?: number
  max?: number
  label?: string
  unit?: string
  decimals?: number
  zones?: Zone[]
  /** Small red marker on the rim (e.g. optimizer target). */
  marker?: number | null
  /** Faint second needle (e.g. predicted steady-state temperature). */
  ghost?: number | null
  /** Outer progress ring 0..1 (e.g. commanded duty). */
  ring?: number | null
  ringLabel?: string
  majorStep?: number
  minorPerMajor?: number
  /** Divide tick labels (e.g. 1000 for "x1000 rpm"). */
  labelDiv?: number
  sub?: string
  alert?: boolean
}>(), {
  min: 0, max: 100, label: '', unit: '', decimals: 0, zones: () => [], marker: null, ghost: null,
  ring: null, ringLabel: '', majorStep: 10, minorPerMajor: 5, labelDiv: 1, sub: '', alert: false,
})

const START = -135
const END = 135
const R = 84

const angle = d3.scaleLinear().clamp(true)
const scale = computed(() => angle.copy().domain([props.min, props.max]).range([START, END]))
const rad = (deg: number) => ((deg - 90) * Math.PI) / 180
const polar = (deg: number, r: number) => [100 + r * Math.cos(rad(deg)), 100 + r * Math.sin(rad(deg))]

const majors = computed(() => d3.range(props.min, props.max + 1e-9, props.majorStep))
const minors = computed(() => {
  const step = props.majorStep / props.minorPerMajor
  return d3.range(props.min, props.max + 1e-9, step).filter((v) => Math.abs(v / props.majorStep - Math.round(v / props.majorStep)) > 1e-6)
})

const arc = d3.arc<{ a0: number; a1: number; r0: number; r1: number }>()
  .innerRadius((d) => d.r0).outerRadius((d) => d.r1)
  .startAngle((d) => (d.a0 * Math.PI) / 180).endAngle((d) => (d.a1 * Math.PI) / 180)
  .cornerRadius(1)

const zonePaths = computed(() => props.zones.map((z) => ({
  d: arc({ a0: scale.value(z.from), a1: scale.value(z.to), r0: R - 7, r1: R - 2 }) ?? '',
  color: z.color,
})))

const trackPath = arc({ a0: START, a1: END, r0: R + 3, r1: R + 6 }) ?? ''
const ringPath = computed(() => props.ring === null || props.ring === undefined ? ''
  : arc({ a0: START, a1: START + (END - START) * Math.max(0, Math.min(1, props.ring)), r0: R + 3, r1: R + 6 }) ?? '')

const markerPts = computed(() => {
  if (props.marker === null || props.marker === undefined) return ''
  const a = scale.value(props.marker)
  const [x1, y1] = polar(a - 3, R + 1)
  const [x2, y2] = polar(a + 3, R + 1)
  const [x3, y3] = polar(a, R - 9)
  return `${x1},${y1} ${x2},${y2} ${x3},${y3}`
})

const ghostAngle = computed(() => props.ghost === null || props.ghost === undefined ? null : scale.value(props.ghost))

const display = computed(() => props.value === null || props.value === undefined ? '—' : props.value.toFixed(props.decimals))
// Long readouts (e.g. 5-digit RPM) must stay clear of the end-of-scale tick labels.
const readoutSize = computed(() => (display.value.length <= 3 ? 24 : display.value.length === 4 ? 19 : 16))

// Needle animation: interpolate the angle with D3 so long swings look mechanical.
const needle = ref<SVGGElement | null>(null)
let current = START
function moveNeedle(animate: boolean) {
  if (!needle.value) return
  const target = props.value === null || props.value === undefined ? START : scale.value(props.value)
  const sel = d3.select(needle.value)
  if (!animate) {
    sel.attr('transform', `rotate(${target} 100 100)`)
    current = target
    return
  }
  const from = current
  sel.interrupt().transition().duration(800).ease(d3.easeCubicOut)
    .attrTween('transform', () => {
      const i = d3.interpolateNumber(from, target)
      return (t) => {
        current = i(t)
        return `rotate(${current} 100 100)`
      }
    })
}
onMounted(() => moveNeedle(false))
watch(() => [props.value, props.min, props.max], () => moveNeedle(true))

const uid = Math.random().toString(36).slice(2, 8)
</script>

<template>
  <svg viewBox="0 0 200 200" class="block h-full w-full select-none" role="img" :aria-label="`${label} ${display} ${unit}`">
    <defs>
      <radialGradient :id="`bezel-${uid}`" cx="50%" cy="35%" r="70%">
        <stop offset="0%" stop-color="#5b616b" />
        <stop offset="55%" stop-color="#23272e" />
        <stop offset="100%" stop-color="#0c0e11" />
      </radialGradient>
      <radialGradient :id="`face-${uid}`" cx="50%" cy="40%" r="65%">
        <stop offset="0%" stop-color="rgb(var(--dial))" stop-opacity="0.92" />
        <stop offset="100%" stop-color="rgb(var(--dial))" />
      </radialGradient>
    </defs>

    <circle cx="100" cy="100" r="98" :fill="`url(#bezel-${uid})`" />
    <circle cx="100" cy="100" r="93" :fill="`url(#face-${uid})`" :stroke="alert ? 'rgb(var(--hot))' : 'rgb(var(--line))'" :stroke-width="alert ? 2 : 0.6" :class="{ 'animate-pulse': alert }" />

    <!-- outer ring: commanded duty -->
    <path :d="trackPath" transform="translate(100 100)" fill="rgb(var(--line))" opacity="0.5" />
    <path v-if="ringPath" :d="ringPath" transform="translate(100 100)" fill="rgb(var(--info))" />

    <!-- coloured zones -->
    <path v-for="(z, i) in zonePaths" :key="i" :d="z.d" transform="translate(100 100)" :fill="z.color" opacity="0.9" />

    <!-- ticks -->
    <g stroke="rgb(var(--tick))">
      <line v-for="v in minors" :key="`m${v}`"
        :x1="polar(scale(v), R - 2)[0]" :y1="polar(scale(v), R - 2)[1]"
        :x2="polar(scale(v), R - 7)[0]" :y2="polar(scale(v), R - 7)[1]" stroke-width="0.8" opacity="0.55" />
      <line v-for="v in majors" :key="`M${v}`"
        :x1="polar(scale(v), R - 1)[0]" :y1="polar(scale(v), R - 1)[1]"
        :x2="polar(scale(v), R - 12)[0]" :y2="polar(scale(v), R - 12)[1]" stroke-width="2" />
    </g>
    <text v-for="v in majors" :key="`l${v}`" :x="polar(scale(v), R - 22)[0]" :y="polar(scale(v), R - 22)[1] + 3.5"
      text-anchor="middle" class="font-display" font-size="10" fill="rgb(var(--tick))">{{ Math.round(v / labelDiv) }}</text>

    <polygon v-if="markerPts" :points="markerPts" fill="rgb(var(--accent))" />

    <!-- labels -->
    <text x="100" y="66" text-anchor="middle" font-size="8.5" letter-spacing="2" fill="rgb(var(--muted))" class="font-sans uppercase">{{ label }}</text>
    <text v-if="labelDiv !== 1" x="100" y="76" text-anchor="middle" font-size="6.5" fill="rgb(var(--muted))" class="font-mono">x{{ labelDiv }}</text>

    <!-- ghost needle -->
    <g v-if="ghostAngle !== null" :transform="`rotate(${ghostAngle} 100 100)`" style="transition: transform .8s ease-out">
      <line x1="100" y1="104" x2="100" y2="28" stroke="rgb(var(--info))" stroke-width="1.6" stroke-dasharray="3 2" opacity="0.8" />
    </g>

    <!-- needle -->
    <g ref="needle">
      <polygon points="97.6,112 102.4,112 100.7,22 99.3,22" fill="rgb(var(--accent))" />
      <line x1="100" y1="112" x2="100" y2="22" stroke="white" stroke-width="0.4" opacity="0.4" />
    </g>
    <circle cx="100" cy="100" r="8" fill="#1a1d22" stroke="#4a4f57" stroke-width="1.5" />
    <circle cx="100" cy="100" r="2.5" fill="#6a707a" />

    <!-- digital readout -->
    <text x="100" y="148" text-anchor="middle" class="font-display" :font-size="readoutSize" font-weight="600" fill="rgb(var(--fg))">{{ display }}</text>
    <text x="100" y="160" text-anchor="middle" font-size="8" fill="rgb(var(--muted))" class="font-mono">{{ unit }}</text>
    <text v-if="sub" x="100" y="176" text-anchor="middle" font-size="7.5" fill="rgb(var(--muted))" class="font-mono">{{ sub }}</text>
    <text v-if="ringLabel" x="100" y="190" text-anchor="middle" font-size="7.5" fill="rgb(var(--info))" class="font-mono">{{ ringLabel }}</text>
  </svg>
</template>
