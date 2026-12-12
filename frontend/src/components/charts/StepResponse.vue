<script setup lang="ts">
// Fitted first-order-plus-dead-time step responses from Learn, one line per fan,
// for one socket: ΔT(t) = Δ·(1 − e^(−(t−θ)/τ)) for t > θ.
import * as d3 from 'd3'
import { ref, watch } from 'vue'
import type { StepFit } from '@/api/types'
import { useSize } from '@/composables/useSize'
import { SERIES } from '@/utils/format'

const props = withDefaults(defineProps<{
  /** [fan][socket] */
  steps: StepFit[][]
  socket: number
  height?: number
}>(), { height: 260 })

const M = { t: 12, r: 16, b: 34, l: 48 }
const wrap = ref<HTMLElement | null>(null)
const svgEl = ref<SVGSVGElement | null>(null)
const { width } = useSize(wrap)

function draw() {
  const svg = svgEl.value
  if (!svg || width.value < 50) return
  const W = width.value - M.l - M.r
  const H = props.height - M.t - M.b
  const T = 400
  const lines = props.steps.map((perSocket) => {
    const f = perSocket[props.socket]
    if (!f) return []
    const tau = f.tau_s ?? 45
    const dead = f.dead_s ?? 0
    return d3.range(0, T + 1, 4).map((t) => [t, t <= dead ? 0 : f.delta_c * (1 - Math.exp(-(t - dead) / tau))] as [number, number])
  })
  const lo = Math.min(-0.5, d3.min(lines.flat(), (d) => d[1]) ?? -1)
  const x = d3.scaleLinear().domain([0, T]).range([0, W])
  const y = d3.scaleLinear().domain([lo * 1.1, 0.3]).nice().range([H, 0])

  const root = d3.select(svg)
  root.selectAll('*').remove()
  const g = root.append('g').attr('transform', `translate(${M.l},${M.t})`)
  g.append('g').attr('class', 'grid').call(d3.axisLeft(y).ticks(5).tickSize(-W).tickFormat(() => ''))
  g.append('g').attr('transform', `translate(0,${H})`).call(d3.axisBottom(x).ticks(8))
  g.append('g').call(d3.axisLeft(y).ticks(5))
  g.append('text').attr('x', W).attr('y', H + 30).attr('text-anchor', 'end').text('seconds after step')
  g.append('text').attr('transform', 'rotate(-90)').attr('y', -36).attr('text-anchor', 'end').text('ΔT °C')
  lines.forEach((l, i) => {
    g.append('path').datum(l).attr('fill', 'none').attr('stroke', SERIES[i % SERIES.length]).attr('stroke-width', 2)
      .attr('d', d3.line<[number, number]>().x((p) => x(p[0])).y((p) => y(p[1])))
  })
}

watch(() => [props.steps, props.socket, width.value], draw)
</script>

<template>
  <div>
    <div ref="wrap" class="chart w-full" :style="{ height: `${height}px` }">
      <svg ref="svgEl" :width="width" :height="height" />
    </div>
    <div class="mt-1 flex flex-wrap gap-3 text-[11px]">
      <span v-for="(s, i) in steps" :key="i" class="flex items-center gap-1.5 font-mono">
        <span class="inline-block h-2 w-3 rounded" :style="{ background: SERIES[i % SERIES.length] }" />
        Fan {{ i + 1 }}: τ {{ s[socket]?.tau_s?.toFixed(0) ?? '—' }}s
        <span class="text-muted">R² {{ s[socket]?.r2?.toFixed(2) ?? '—' }}</span>
      </span>
    </div>
  </div>
</template>
