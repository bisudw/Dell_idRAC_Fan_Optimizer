<script setup lang="ts">
// Zoomable multi-series time chart with a crosshair shared across charts (chartSync).
// Brush to zoom, double-click to reset. Timestamps are unix seconds.
import * as d3 from 'd3'
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { hoverTs, zoomRange } from '@/composables/chartSync'
import { useSize } from '@/composables/useSize'

export interface Series {
  key: string
  label: string
  color: string
  points: [number, number][]
  dashed?: boolean
  step?: boolean
  width?: number
}
export interface Annotation { ts: number; label: string; color: string }

const props = withDefaults(defineProps<{
  series: Series[]
  height?: number
  unit?: string
  decimals?: number
  yDomain?: [number, number] | null
  /** Default x-range when not zoomed. */
  xDomain?: [number, number] | null
  annotations?: Annotation[]
  /** Horizontal reference lines (e.g. auto_at). */
  refLines?: { y: number; label: string; color: string }[]
  sync?: boolean
  /** Points are seconds since a common start; label the axis as elapsed minutes. */
  relative?: boolean
}>(), { height: 200, unit: '', decimals: 1, yDomain: null, xDomain: null, annotations: () => [], refLines: () => [], sync: true, relative: false })

const M = { t: 10, r: 14, b: 22, l: 42 }
const wrap = ref<HTMLElement | null>(null)
const svgEl = ref<SVGSVGElement | null>(null)
const { width } = useSize(wrap)
const localHover = ref<number | null>(null)
const hover = computed(() => (props.sync ? hoverTs.value : localHover.value))
let xs: d3.ScaleTime<number, number> | null = null
let cross: d3.Selection<SVGLineElement, unknown, null, undefined> | null = null

/** Hover only moves the crosshair; a full redraw per mouse move would lag. */
function moveCross() {
  if (!cross || !xs) return
  const h = hover.value
  const [x0, x1] = xs.domain().map((d) => d.getTime() / 1000)
  if (h === null || h < x0 || h > x1) {
    cross.style('display', 'none')
    return
  }
  const hx = xs(new Date(h * 1000))
  cross.attr('x1', hx).attr('x2', hx).style('display', null)
}

const innerW = computed(() => Math.max(10, width.value - M.l - M.r))
const innerH = computed(() => props.height - M.t - M.b)

function xDomain(): [number, number] {
  if (props.sync && zoomRange.value) return zoomRange.value
  if (props.xDomain) return props.xDomain
  const all = props.series.flatMap((s) => s.points.map((p) => p[0]))
  const ext = d3.extent(all) as [number, number] | [undefined, undefined]
  return ext[0] === undefined ? [Date.now() / 1000 - 300, Date.now() / 1000] : [ext[0], ext[1] as number]
}

function draw() {
  const svg = svgEl.value
  if (!svg || width.value < 20) return
  const [x0, x1] = xDomain()
  const x = d3.scaleTime().domain([new Date(x0 * 1000), new Date(x1 * 1000)]).range([0, innerW.value])
  xs = x
  const visible = props.series.flatMap((s) => s.points.filter((p) => p[0] >= x0 && p[0] <= x1).map((p) => p[1]))
  let [y0, y1] = props.yDomain ?? (d3.extent(visible) as [number, number])
  if (y0 === undefined || y1 === undefined) [y0, y1] = [0, 1]
  if (!props.yDomain) {
    const pad = Math.max((y1 - y0) * 0.1, 0.5)
    y0 -= pad
    y1 += pad
    for (const r of props.refLines) {
      if (r.y > y1 && r.y - y1 < (y1 - y0)) y1 = r.y + pad / 2
    }
  }
  const y = d3.scaleLinear().domain([y0, y1]).nice().range([innerH.value, 0])

  const root = d3.select(svg)
  root.selectAll('*').remove()
  const g = root.append('g').attr('transform', `translate(${M.l},${M.t})`)

  g.append('g').attr('class', 'grid').call(d3.axisLeft(y).ticks(4).tickSize(-innerW.value).tickFormat(() => ''))
  const xAxis = d3.axisBottom(x).ticks(Math.max(2, Math.floor(innerW.value / 90))).tickSizeOuter(0)
  if (props.relative) xAxis.tickFormat((d) => `${Math.round((d as Date).getTime() / 60000)}m`)
  else {
    const span = x1 - x0
    const f = d3.timeFormat(span > 2 * 86400 ? '%d %b' : span > 86400 ? '%d %H:%M' : '%H:%M')
    xAxis.tickFormat((d) => f(d as Date))
  }
  g.append('g').attr('transform', `translate(0,${innerH.value})`).call(xAxis)
  g.append('g').call(d3.axisLeft(y).ticks(4).tickSizeOuter(0))

  const clipId = `clip-${Math.random().toString(36).slice(2)}`
  g.append('clipPath').attr('id', clipId).append('rect').attr('width', innerW.value).attr('height', innerH.value)
  const plot = g.append('g').attr('clip-path', `url(#${clipId})`)

  for (const r of props.refLines) {
    plot.append('line').attr('x1', 0).attr('x2', innerW.value).attr('y1', y(r.y)).attr('y2', y(r.y))
      .attr('stroke', r.color).attr('stroke-dasharray', '4 3').attr('opacity', 0.8)
    plot.append('text').attr('x', innerW.value - 4).attr('y', y(r.y) - 3).attr('text-anchor', 'end')
      .style('fill', r.color).text(r.label)
  }

  for (const a of props.annotations) {
    if (a.ts < x0 || a.ts > x1) continue
    const ax = x(new Date(a.ts * 1000))
    plot.append('line').attr('x1', ax).attr('x2', ax).attr('y1', 0).attr('y2', innerH.value)
      .attr('stroke', a.color).attr('stroke-width', 1).attr('opacity', 0.7)
    plot.append('text').attr('x', ax + 3).attr('y', 9).style('fill', a.color).text(a.label)
  }

  for (const s of props.series) {
    const line = d3.line<[number, number]>()
      .defined((p) => p[1] !== null && Number.isFinite(p[1]))
      .x((p) => x(new Date(p[0] * 1000))).y((p) => y(p[1]))
      .curve(s.step ? d3.curveStepAfter : d3.curveMonotoneX)
    plot.append('path').datum(s.points).attr('fill', 'none').attr('stroke', s.color)
      .attr('stroke-width', s.width ?? 1.6).attr('stroke-dasharray', s.dashed ? '5 3' : null).attr('d', line)
  }

  cross = plot.append('line').attr('y1', 0).attr('y2', innerH.value)
    .attr('stroke', 'rgb(var(--fg))').attr('stroke-opacity', 0.35).style('display', 'none')
  moveCross()

  // Brush (zoom) + hover tracking on the same overlay.
  const brush = d3.brushX().extent([[0, 0], [innerW.value, innerH.value]])
    .on('end', (ev: d3.D3BrushEvent<unknown>) => {
      if (!ev.selection) return
      const [a, b] = ev.selection as [number, number]
      if (b - a < 5) return
      const r: [number, number] = [x.invert(a).getTime() / 1000, x.invert(b).getTime() / 1000]
      if (props.sync) zoomRange.value = r
    })
  const bg = g.append('g').call(brush)
  bg.select('.selection').attr('fill', 'rgb(var(--info))').attr('fill-opacity', 0.15).attr('stroke', 'none')
  bg.on('mousemove', (ev: MouseEvent) => {
    const [mx] = d3.pointer(ev, g.node())
    const t = x.invert(mx).getTime() / 1000
    if (props.sync) hoverTs.value = t
    else localHover.value = t
  }).on('mouseleave', () => {
    if (props.sync) hoverTs.value = null
    else localHover.value = null
  }).on('dblclick', () => {
    if (props.sync) zoomRange.value = null
  })
}

/** Value of each series nearest to the hovered time, for the tooltip. */
const tip = computed(() => {
  const h = hover.value
  if (h === null || !xs) return null
  const [x0, x1] = xDomain()
  if (h < x0 || h > x1) return null
  const bis = d3.bisector<[number, number], number>((p) => p[0]).center
  const rows = props.series.map((s) => {
    if (!s.points.length) return { label: s.label, color: s.color, v: null as number | null }
    const p = s.points[bis(s.points, h)]
    return { label: s.label, color: s.color, v: Math.abs(p[0] - h) < Math.max(30, (x1 - x0) / 50) ? p[1] : null }
  })
  const px = xs(new Date(h * 1000)) + M.l
  const time = props.relative ? `+${(h / 60).toFixed(1)} min` : new Date(h * 1000).toLocaleTimeString()
  return { rows, left: px > width.value / 2, px, time }
})

watch(() => [props.series, props.annotations, props.refLines, props.xDomain, props.yDomain, width.value, zoomRange.value], draw, { deep: false })
watch(hover, moveCross)
onBeforeUnmount(() => d3.select(svgEl.value).selectAll('*').remove())
</script>

<template>
  <div ref="wrap" class="chart relative w-full" :style="{ height: `${height}px` }">
    <svg ref="svgEl" :width="width" :height="height" class="block" />
    <div v-if="tip" class="pointer-events-none absolute top-1 z-10 rounded-md border border-line bg-panel/95 px-2 py-1 text-[11px] shadow-lg"
      :style="tip.left ? { right: `${width - tip.px + 10}px` } : { left: `${tip.px + 10}px` }">
      <div class="mb-0.5 font-mono text-muted">{{ tip.time }}</div>
      <div v-for="r in tip.rows" :key="r.label" class="flex items-center gap-2 font-mono">
        <span class="inline-block h-2 w-2 rounded-full" :style="{ background: r.color }" />
        <span class="text-muted">{{ r.label }}</span>
        <span class="ml-auto pl-2">{{ r.v === null ? '—' : r.v.toFixed(decimals) }}{{ unit }}</span>
      </div>
    </div>
  </div>
</template>
