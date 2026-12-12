// Shared crosshair and zoom for all TimeSeries charts on a page.
import { ref } from 'vue'

/** Timestamp (s) under the mouse in any synced chart, or null. */
export const hoverTs = ref<number | null>(null)
/** Brushed x-range [from, to] in seconds, or null for the page's default range. */
export const zoomRange = ref<[number, number] | null>(null)
