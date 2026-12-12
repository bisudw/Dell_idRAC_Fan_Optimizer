<script setup lang="ts">
// Noise vs temperature trade-off from the fan contribution model: for every fan at
// the same duty, the predicted steady CPU temperatures (left axis, at the current
// load and inlet) and the noise proxy (right axis). The flattening temperature lines
// at high duty are the diminishing returns that make high RPM pointless.
import * as d3 from 'd3'
import { ref, watch } from 'vue'
import type { TradeoffPoint } from '@/api/types'
import { useSize } from '@/composables/useSize'
import { SERIES } from '@/utils/format'

const props = withDefaults(defineProps<{
  points: TradeoffPoint[]
  /** Current CPU target (dashed line), if known. */
  target?: number | null
  /** Current average duty (vertical marker), if known. */
  currentPct?: number | null
  height?: number
}>(), { target: null, currentPct: null, height: 280 })

const M = { t: 14, r: 52, b: 34, l: 48 }
const wrap = ref<HTMLElement | null>(null)
const svgEl = ref<SVGSVGElement | null>(null)
const { width } = useSize(wrap)

function draw() {
  const svg = svgEl.value
  if (!svg || width.value < 50) return
  const W = width.value - M.l - M.r
  const H = props.height - M.t - M.b
  const root = d3.select(svg)
  root.selectAll('*').remove()
  const g = root.append('g').attr('transform', `translate(${M.l},${M.t})`)
  const pts = props.points
  if (!pts.length) {
    g.append('text').attr('x', W / 2).attr('y', H / 2).attr('text-anchor', 'middle')
      .text('Needs a fitted model and live fan control')
    return
  }
  const sockets = pts[0].temps.length
  const temps = pts.flatMap((p) => p.temps).concat(props.target != null ? [props.target] : [])
  const x = d3.scaleLinear().domain([d3.min(pts, (p) => p.pct) ?? 15, 100]).range([0, W])
  const y = d3.scaleLinear().domain([Math.floor((d3.min(temps) ?? 30) - 2), Math.ceil((d3.max(temps) ?? 80) + 2)]).nice().range([H, 0])
  const yn = d3.scaleLinear().domain(d3.extent(pts, (p) => p.noise_db) as [number, number]).nice().range([H, 0])

  g.append('g').attr('class', 'grid').call(d3.axisLeft(y).ticks(5).tickSize(-W).tickFormat(() => ''))
  g.append('g').attr('transform', `translate(0,${H})`).call(d3.axisBottom(x).ticks(8).tickFormat((d) => `${d}%`))
  g.append('g').call(d3.axisLeft(y).ticks(5).tickFormat((d) => `${d}°`))
  g.append('g').attr('transform', `translate(${W},0)`).call(d3.axisRight(yn).ticks(5).tickFormat((d) => `${d} dB`))
  g.append('text').attr('x', W).attr('y', H + 30).attr('text-anchor', 'end').text('all fans at duty')

  if (props.target != null) {
    g.append('line').attr('x1', 0).attr('x2', W).attr('y1', y(props.target)).attr('y2', y(props.target))
      .attr('stroke', 'rgb(var(--warn))').attr('stroke-dasharray', '5 4')
    g.append('text').attr('x', 4).attr('y', y(props.target) - 4).style('fill', 'rgb(var(--warn))')
      .attr('font-size', 10).text(`target ${props.target.toFixed(1)}°`)
  }
  if (props.currentPct != null) {
    const cx = x(Math.max(x.domain()[0], Math.min(100, props.currentPct)))
    g.append('line').attr('x1', cx).attr('x2', cx).attr('y1', 0).attr('y2', H)
      .attr('stroke', 'rgb(var(--muted))').attr('stroke-dasharray', '2 3')
    g.append('text').attr('x', cx + 4).attr('y', 10).attr('font-size', 10).style('fill', 'rgb(var(--muted))').text('now')
  }

  // Noise (right axis) as a filled area, temperatures as lines.
  g.append('path').datum(pts).attr('fill', 'rgb(var(--hot) / 0.10)').attr('stroke', 'rgb(var(--hot))').attr('stroke-width', 1.5)
    .attr('d', d3.area<TradeoffPoint>().x((p) => x(p.pct)).y0(H).y1((p) => yn(p.noise_db)))
  for (let s = 0; s < sockets; s++) {
    g.append('path').datum(pts).attr('fill', 'none').attr('stroke', SERIES[s]).attr('stroke-width', 2.2)
      .attr('d', d3.line<TradeoffPoint>().x((p) => x(p.pct)).y((p) => y(p.temps[s])))
    const last = pts[pts.length - 1]
    g.append('text').attr('x', x(last.pct) - 4).attr('y', y(last.temps[s]) - 6).attr('text-anchor', 'end')
      .style('fill', SERIES[s]).attr('font-size', 11).attr('font-weight', 600).text(`CPU${s + 1}`)
  }
  g.append('text').attr('x', W - 4).attr('y', yn(pts[pts.length - 1].noise_db) + 14).attr('text-anchor', 'end')
    .style('fill', 'rgb(var(--hot))').attr('font-size', 11).text('noise')
}

watch(() => [props.points, props.target, props.currentPct, width.value], draw)
</script>

<template>
  <div ref="wrap" class="chart w-full" :style="{ height: `${height}px` }">
    <svg ref="svgEl" :width="width" :height="height" />
  </div>
</template>
