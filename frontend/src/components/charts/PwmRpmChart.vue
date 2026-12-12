<script setup lang="ts">
// Duty % → RPM per fan: fitted quadratic from Learn (lines) and live readings (dots).
import * as d3 from 'd3'
import { ref, watch } from 'vue'
import { useSize } from '@/composables/useSize'
import { SERIES } from '@/utils/format'

const props = withDefaults(defineProps<{
  /** Per fan [a, b, c]: rpm = a + b*pct + c*pct² (null = no model). */
  fits: number[][] | null
  /** Live samples per fan: [pct, rpm]. */
  live?: [number, number][][]
  height?: number
}>(), { live: () => [], height: 280 })

const M = { t: 12, r: 16, b: 34, l: 52 }
const wrap = ref<HTMLElement | null>(null)
const svgEl = ref<SVGSVGElement | null>(null)
const { width } = useSize(wrap)

function draw() {
  const svg = svgEl.value
  if (!svg || width.value < 50) return
  const W = width.value - M.l - M.r
  const H = props.height - M.t - M.b
  const curves = (props.fits ?? []).map((f) => d3.range(0, 101, 2).map((p) => [p, Math.max(0, f[0] + f[1] * p + f[2] * p * p)] as [number, number]))
  const ymax = d3.max([...curves.flat(), ...props.live.flat()], (d) => d[1]) ?? 15000
  const x = d3.scaleLinear().domain([0, 100]).range([0, W])
  const y = d3.scaleLinear().domain([0, ymax * 1.05]).nice().range([H, 0])

  const root = d3.select(svg)
  root.selectAll('*').remove()
  const g = root.append('g').attr('transform', `translate(${M.l},${M.t})`)
  g.append('g').attr('class', 'grid').call(d3.axisLeft(y).ticks(5).tickSize(-W).tickFormat(() => ''))
  g.append('g').attr('transform', `translate(0,${H})`).call(d3.axisBottom(x).ticks(10).tickFormat((d) => `${d}%`))
  g.append('g').call(d3.axisLeft(y).ticks(5))
  g.append('text').attr('x', W).attr('y', H + 30).attr('text-anchor', 'end').text('commanded duty')
  g.append('text').attr('transform', 'rotate(-90)').attr('y', -40).attr('text-anchor', 'end').text('RPM')

  curves.forEach((c, i) => {
    g.append('path').datum(c).attr('fill', 'none').attr('stroke', SERIES[i % SERIES.length]).attr('stroke-width', 2)
      .attr('d', d3.line<[number, number]>().x((p) => x(p[0])).y((p) => y(p[1])))
  })
  props.live.forEach((pts, i) => {
    g.append('g').selectAll('circle').data(pts).join('circle').attr('cx', (p) => x(p[0])).attr('cy', (p) => y(p[1]))
      .attr('r', 2.5).attr('fill', SERIES[i % SERIES.length]).attr('fill-opacity', 0.5)
  })
  if (!curves.length && !props.live.some((l) => l.length)) {
    g.append('text').attr('x', W / 2).attr('y', H / 2).attr('text-anchor', 'middle').text('Run Learn to fit PWM → RPM curves')
  }
}

watch(() => [props.fits, props.live, width.value], draw)
</script>

<template>
  <div ref="wrap" class="chart w-full" :style="{ height: `${height}px` }">
    <svg ref="svgEl" :width="width" :height="height" />
  </div>
</template>
