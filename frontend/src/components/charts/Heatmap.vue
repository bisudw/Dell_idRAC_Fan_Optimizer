<script setup lang="ts">
// Fan → socket influence matrix. Cell = °C change per 1 % duty (negative = cools).
// Darker/stronger blue = that fan cools that socket more.
import * as d3 from 'd3'
import { computed } from 'vue'

const props = withDefaults(defineProps<{
  /** [socket][fan], null = not measured yet. */
  matrix: (number | null)[][]
  rowLabel?: (i: number) => string
  colLabel?: (i: number) => string
  /** Highlight this fan column (e.g. currently stepped during Learn). */
  activeCol?: number | null
}>(), { rowLabel: (i: number) => `CPU${i + 1}`, colLabel: (i: number) => `Fan ${i + 1}`, activeCol: null })

const maxAbs = computed(() => Math.max(0.02, ...props.matrix.flat().filter((v): v is number => v !== null).map(Math.abs)))
const color = computed(() => d3.scaleSequential(d3.interpolateBlues).domain([0, maxAbs.value]))
const cols = computed(() => props.matrix[0]?.length ?? 0)

/** Share of each fan's cooling going to each socket (row-normalised per column). */
function share(r: number, c: number): number | null {
  const col = props.matrix.map((row) => row[c])
  if (col.some((v) => v === null)) return null
  const tot = (col as number[]).reduce((a, v) => a + Math.abs(v), 0)
  return tot ? Math.abs(props.matrix[r][c] as number) / tot : null
}
const textColor = (v: number | null) => (v !== null && Math.abs(v) > maxAbs.value * 0.55 ? 'white' : 'rgb(var(--fg))')
</script>

<template>
  <div class="overflow-x-auto">
    <table class="w-full border-separate border-spacing-1 text-center text-xs">
      <thead>
        <tr>
          <th />
          <th v-for="c in cols" :key="c" class="pb-1 font-semibold" :class="activeCol === c - 1 ? 'text-warn' : 'text-muted'">
            {{ colLabel(c - 1) }}
          </th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="(row, r) in matrix" :key="r">
          <th class="pr-2 text-right font-semibold text-muted">{{ rowLabel(r) }}</th>
          <td v-for="(v, c) in row" :key="c" class="rounded-md px-1 py-3 font-mono transition-colors duration-700"
            :class="activeCol === c ? 'ring-2 ring-warn' : ''"
            :style="{ background: v === null ? 'rgb(var(--panel2))' : color(Math.abs(v)), color: textColor(v) }">
            <div class="text-sm font-semibold">{{ v === null ? '…' : v.toFixed(3) }}</div>
            <div v-if="share(r, c) !== null" class="text-[10px] opacity-80">{{ Math.round(share(r, c)! * 100) }}%</div>
          </td>
        </tr>
      </tbody>
    </table>
    <p class="mt-2 text-[11px] text-muted">°C per 1 % duty (negative = cools). Percent = share of that fan's cooling going to each CPU.</p>
  </div>
</template>
