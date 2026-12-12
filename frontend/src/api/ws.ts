// Live WebSocket with exponential-backoff reconnect.
import type { EventMsg, Tick } from './types'

type TickMsg = Tick & { type: 'tick' }
export type WsMessage = TickMsg | EventMsg

export interface LiveSocket {
  close(): void
}

export function connectLive(
  onMessage: (m: WsMessage) => void,
  onState: (connected: boolean) => void,
): LiveSocket {
  let ws: WebSocket | null = null
  let delay = 500
  let closed = false
  let timer: number | undefined

  const open = () => {
    const proto = location.protocol === 'https:' ? 'wss' : 'ws'
    ws = new WebSocket(`${proto}://${location.host}/ws`)
    ws.onopen = () => {
      delay = 500
      onState(true)
    }
    ws.onmessage = (ev) => {
      try {
        onMessage(JSON.parse(ev.data) as WsMessage)
      } catch {
        /* ignore malformed frame */
      }
    }
    ws.onclose = () => {
      onState(false)
      if (!closed) {
        timer = window.setTimeout(open, delay)
        delay = Math.min(delay * 2, 10_000)
      }
    }
    ws.onerror = () => ws?.close()
  }
  open()

  return {
    close() {
      closed = true
      window.clearTimeout(timer)
      ws?.close()
    },
  }
}
