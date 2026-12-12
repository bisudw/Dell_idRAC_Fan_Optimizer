<script setup lang="ts">
// Scatter of paired samples (e.g. CPU temp vs fan RPM) with a least-squares line per group.
// A single group can be coloured by a third value (CPU load).
import * as d3 from 'd3'
import { ref, watch } from 'vue'
import { useSize } from '@/composables/useSize'

export interface ScatterGroup {
  label: string
  color: string
  /** [x, y, c?] */
  points: number[][]
}

const props = withDefaults(defineProps<{
  groups: ScatterGroup[]
  xLabel: string
  yLabel: string
  cLabel?: string
  height?: number
  colorByC?: boolean
}>(), { cLabel: '', height: 320, colorByC: false })

const M = { t: 12, r: 16, b: 34, l: 52 }
const wrap = ref<HTMLElement | null>(null)
const svgEl = ref<SVGSVGElement | null>(null)
const { width } = useSize(wrap)
const fits = ref<{ label: string; color: string; slope: number; intercept: number; r2: number; n: number }[]>([])

function linfit(pts: number[][]) {
  const n = pts.length
  if (n < 3) return null
  const mx = d3.mean(pts, (p) => p[0])!
  const my = d3.mean(pts, (p) => p[1])!
  let sxy = 0, sxx = 0, syy = 0
  for (const [x, y] of pts) {
    sxy += (x - mx) * (y - my)
    sxx += (x - mx) ** 2
    syy += (y - my) ** 2
  }
  if (sxx === 0) return null
  const slope = sxy / sxx
  return { slope, intercept: my - slope * mx, r2: syy ? (sxy * sxy) / (sxx * syy) : 0, n }
}

function draw() {
  const svg = svgEl.value
  if (!svg || width.value < 50) return
  const W = width.value - M.l - M.r
  const H = props.height - M.t - M.b
  const all = props.groups.flatMap((g) => g.points)
  const root = d3.select(svg)
  root.selectAll('*').remove()
  const g = root.append('g').attr('transform', `translate(${M.l},${M.t})`)
  if (!all.length) {
    g.append('text').attr('x', W / 2).attr('y', H / 2).attr('text-anchor', 'middle').text('No data in range')
    fits.value = []
    return
  }
  const x = d3.scaleLinear().domain(d3.extent(all, (p) => p[0]) as [number, number]).nice().range([0, W])
  const y = d3.scaleLinear().domain(d3.extent(all, (p) => p[1]) as [number, number]).nice().range([H, 0])
  const c = d3.scaleSequential(d3.interpolateTurbo).domain([0, 100])

  g.append('g').attr('class', 'grid').call(d3.axisLeft(y).ticks(5).tickSize(-W).tickFormat(() => ''))
  g.append('g').attr('class', 'grid').attr('transform', `translate(0,${H})`).call(d3.axisBottom(x).ticks(6).tickSize(-H).tickFormat(() => ''))
  g.append('g').attr('transform', `translate(0,${H})`).call(d3.axisBottom(x).ticks(6))
  g.append('g').call(d3.axisLeft(y).ticks(5))
  g.append('text').attr('x', W).attr('y', H + 30).attr('text-anchor', 'end').text(props.xLabel)
  g.append('text').attr('transform', 'rotate(-90)').attr('x', 0).attr('y', -40).attr('text-anchor', 'end').text(props.yLabel)

  const clipId = `sc-${Math.random().toString(36).slice(2)}`
  g.append('clipPath').attr('id', clipId).append('rect').attr('width', W).attr('height', H)
  const out: typeof fits.value = []
  for (const grp of props.groups) {
    // Thin out very dense clouds: drawing 20k circles makes the page sluggish.
    const step = Math.max(1, Math.floor(grp.points.length / 4000))
    g.append('g').selectAll('circle').data(grp.points.filter((_, i) => i % step === 0)).join('circle')
      .attr('cx', (p) => x(p[0])).attr('cy', (p) => y(p[1])).attr('r', 2.2)
      .attr('fill', (p) => (props.colorByC && p[2] !== undefined && p[2] !== null ? c(p[2]) : grp.color))
      .attr('fill-opacity', 0.45)
    const f = linfit(grp.points)
    if (f) {
      // Draw the fit only over the group's own x-range: extrapolation would mislead.
      const [a, b] = d3.extent(grp.points, (p) => p[0]) as [number, number]
      g.append('line').attr('clip-path', `url(#${clipId})`).attr('x1', x(a)).attr('x2', x(b)).attr('y1', y(f.intercept + f.slope * a)).attr('y2', y(f.intercept + f.slope * b))
        .attr('stroke', grp.color).attr('stroke-width', 2.2).attr('stroke-dasharray', props.colorByC ? '6 3' : null)
      out.push({ label: grp.label, color: grp.color, ...f })
    }
  }
  fits.value = out
}

watch(() => [props.groups, width.value, props.colorByC], draw)
</script>

<template>
  <div>
    <div ref="wrap" class="chart w-full" :style="{ height: `${height}px` }">
      <svg ref="svgEl" :width="width" :height="height" />
    </div>
    <div class="mt-2 flex flex-wrap gap-x-5 gap-y-1 text-xs">
      <div v-for="f in fits" :key="f.label" class="flex items-center gap-2 font-mono">
        <span class="inline-block h-2.5 w-2.5 rounded-full" :style="{ background: f.color }" />
        <span class="font-sans font-semibold">{{ f.label }}</span>
        <span class="text-muted">slope {{ f.slope.toFixed(1) }} · R² {{ f.r2.toFixed(2) }} · n={{ f.n }}</span>
      </div>
      <div v-if="colorByC" class="flex items-center gap-2 text-muted">
        <span>{{ cLabel }}</span>
        <span class="inline-block h-2 w-24 rounded" style="background: linear-gradient(90deg,#23171b,#4a58dd,#2fb5e1,#5ef05f,#f2d33a,#f2632f,#900c00)" />
        <span class="font-mono">0–100%</span>
      </div>
    </div>
  </div>
</template>
