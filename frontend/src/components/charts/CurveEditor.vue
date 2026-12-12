<script setup lang="ts">
// Draggable fan curve. Constraints mirror backend parse_curve(): integer knots,
// temps strictly increasing within 20..100, duty non-decreasing within 0..100.
// The backend re-validates on save; this only keeps the UI from proposing nonsense.
import * as d3 from 'd3'
import { ref, watch } from 'vue'
import { useSize } from '@/composables/useSize'

const props = withDefaults(defineProps<{
  points: [number, number][]
  /** Live CPU temps drawn as markers on the curve. */
  live?: (number | null)[]
  autoAt?: number
  emergencyAt?: number
  minPct?: number
  height?: number
}>(), { live: () => [], autoAt: 75, emergencyAt: 85, minPct: 15, height: 300 })
const emit = defineEmits<{ 'update:points': [[number, number][]] }>()

const M = { t: 14, r: 18, b: 34, l: 44 }
const wrap = ref<HTMLElement | null>(null)
const svgEl = ref<SVGSVGElement | null>(null)
const { width } = useSize(wrap)

/** Same integer interpolation as the backend/bash curve (below first knot → first duty). */
function dutyAt(t: number, pts: [number, number][]): number {
  if (t <= pts[0][0]) return pts[0][1]
  for (let i = 1; i < pts.length; i++) {
    const [t0, p0] = pts[i - 1]
    const [t1, p1] = pts[i]
    if (t <= t1) return p0 + Math.floor(((t - t0) * (p1 - p0)) / (t1 - t0))
  }
  return pts[pts.length - 1][1]
}

function draw() {
  const svg = svgEl.value
  if (!svg || width.value < 50) return
  const W = width.value - M.l - M.r
  const H = props.height - M.t - M.b
  const x = d3.scaleLinear().domain([30, 95]).range([0, W])
  const y = d3.scaleLinear().domain([0, 100]).range([H, 0])
  const pts = props.points.map((p) => [...p] as [number, number])

  const root = d3.select(svg)
  root.selectAll('*').remove()
  const g = root.append('g').attr('transform', `translate(${M.l},${M.t})`)

  // Zones: iDRAC takeover band and emergency band.
  g.append('rect').attr('x', x(props.autoAt)).attr('width', Math.max(0, x(props.emergencyAt) - x(props.autoAt))).attr('y', 0).attr('height', H)
    .attr('fill', 'rgb(var(--warn))').attr('opacity', 0.08)
  g.append('rect').attr('x', x(props.emergencyAt)).attr('width', Math.max(0, W - x(props.emergencyAt))).attr('y', 0).attr('height', H)
    .attr('fill', 'rgb(var(--hot))').attr('opacity', 0.1)
  g.append('text').attr('x', x(props.autoAt) + 4).attr('y', 12).text('iDRAC auto').style('fill', 'rgb(var(--warn))')
  g.append('text').attr('x', x(props.emergencyAt) + 4).attr('y', 12).text('100 %').style('fill', 'rgb(var(--hot))')
  g.append('rect').attr('x', 0).attr('width', W).attr('y', y(props.minPct)).attr('height', H - y(props.minPct))
    .attr('fill', 'rgb(var(--muted))').attr('opacity', 0.06)

  g.append('g').attr('class', 'grid').call(d3.axisLeft(y).ticks(5).tickSize(-W).tickFormat(() => ''))
  g.append('g').attr('class', 'grid').attr('transform', `translate(0,${H})`).call(d3.axisBottom(x).ticks(13).tickSize(-H).tickFormat(() => ''))
  g.append('g').attr('transform', `translate(0,${H})`).call(d3.axisBottom(x).ticks(13))
  g.append('g').call(d3.axisLeft(y).ticks(5).tickFormat((d) => `${d}%`))
  g.append('text').attr('x', W).attr('y', H + 30).attr('text-anchor', 'end').text('CPU °C')

  // Effective curve sampled per degree (shows the integer stepping).
  const sampled = d3.range(30, 96).map((t) => [t, Math.max(props.minPct, dutyAt(t, pts))] as [number, number])
  g.append('path').datum(sampled).attr('fill', 'none').attr('stroke', 'rgb(var(--info))').attr('stroke-width', 2)
    .attr('d', d3.line<[number, number]>().x((p) => x(p[0])).y((p) => y(p[1])).curve(d3.curveStepAfter))

  for (const t of props.live) {
    if (t === null) continue
    const d = Math.max(props.minPct, dutyAt(Math.floor(t), pts))
    g.append('circle').attr('cx', x(t)).attr('cy', y(d)).attr('r', 5).attr('fill', 'rgb(var(--accent))').attr('stroke', 'white').attr('stroke-width', 1.5)
  }

  const label = g.append('text').attr('class', 'drag-label').style('fill', 'rgb(var(--fg))').style('font-weight', '700')

  const handles = g.append('g').selectAll<SVGCircleElement, [number, number]>('circle').data(pts).join('circle')
    .attr('cx', (p) => x(p[0])).attr('cy', (p) => y(p[1])).attr('r', 7)
    .attr('fill', 'rgb(var(--panel))').attr('stroke', 'rgb(var(--info))').attr('stroke-width', 2.5)
    .style('cursor', 'grab')

  handles.call(d3.drag<SVGCircleElement, [number, number]>()
    .on('drag', function (ev, p) {
      const i = pts.indexOf(p)
      const lo = i > 0 ? pts[i - 1] : null
      const hi = i < pts.length - 1 ? pts[i + 1] : null
      const t = Math.round(Math.max(lo ? lo[0] + 1 : 20, Math.min(hi ? hi[0] - 1 : Math.min(100, props.emergencyAt), x.invert(ev.x))))
      const pc = Math.round(Math.max(lo ? lo[1] : 0, Math.min(hi ? hi[1] : 100, y.invert(ev.y))))
      p[0] = t
      p[1] = pc
      d3.select(this).attr('cx', x(t)).attr('cy', y(pc))
      label.attr('x', x(t) + 10).attr('y', y(pc) - 10).text(`${t}°C → ${pc}%`)
    })
    .on('end', () => emit('update:points', pts.map((p) => [p[0], p[1]] as [number, number]))))
    .on('contextmenu', (ev: MouseEvent, p) => {
      ev.preventDefault()
      if (pts.length <= 2) return
      emit('update:points', pts.filter((q) => q !== p).map((q) => [q[0], q[1]] as [number, number]))
    })

  // Double-click empty space adds a knot on the current curve.
  root.on('dblclick', (ev: MouseEvent) => {
    const [mx] = d3.pointer(ev, g.node())
    const t = Math.round(x.invert(mx))
    if (t < 20 || t > props.emergencyAt || pts.some((p) => p[0] === t)) return
    const next = [...pts.map((p) => [p[0], p[1]] as [number, number]), [t, dutyAt(t, pts)] as [number, number]].sort((a, b) => a[0] - b[0])
    emit('update:points', next)
  })
}

watch(() => [props.points, props.live, width.value, props.autoAt, props.emergencyAt, props.minPct], draw)
</script>

<template>
  <div>
    <div ref="wrap" class="chart w-full" :style="{ height: `${height}px` }">
      <svg ref="svgEl" :width="width" :height="height" />
    </div>
    <p class="mt-1 text-[11px] text-muted">Drag points · double-click to add · right-click a point to remove · red dots = live CPU temps</p>
  </div>
</template>
