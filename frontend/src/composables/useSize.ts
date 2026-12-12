// Reactive element size via ResizeObserver, so D3 charts redraw on layout changes.
import { onBeforeUnmount, onMounted, ref, type Ref } from 'vue'

export function useSize(el: Ref<HTMLElement | null>) {
  const width = ref(0)
  const height = ref(0)
  let ro: ResizeObserver | null = null
  onMounted(() => {
    if (!el.value) return
    ro = new ResizeObserver(([e]) => {
      width.value = Math.floor(e.contentRect.width)
      height.value = Math.floor(e.contentRect.height)
    })
    ro.observe(el.value)
  })
  onBeforeUnmount(() => ro?.disconnect())
  return { width, height }
}
