import { useEffect, useState } from 'react'
import { EventSequence } from '../../lib/eventSequence'

const initial = { body: '', phase: '', mode: 'connected' as 'connected' | 'reconnecting' | 'polling' }

export function useAnswerStream(id: string, active: boolean, refresh: () => void) {
  const [preview, setPreview] = useState(initial)

  useEffect(() => {
    if (!active || typeof EventSource === 'undefined') return
    let closed = false
    const sequence = new EventSequence()
    let timer: number | undefined
    let watchdog: number | undefined
    let assistant: string | undefined
    const stream = new EventSource(`/api/viewer-turns/${id}/events?after=0`)
    const reset = () => {
      closed = true
      window.clearTimeout(timer)
      window.clearTimeout(watchdog)
      stream.close()
      setPreview({ ...initial, mode: 'polling' })
      refresh()
    }
    const watch = () => {
      window.clearTimeout(watchdog)
      if (!closed) watchdog = window.setTimeout(reset, 75000)
    }
    watch()
    stream.addEventListener('heartbeat', watch)
    const receive = (event: MessageEvent<string>) => {
      if (closed) return
      watch()
      try {
        const data = sequence.accept(event, 'turn_id', id)
        if (!data) return
        if (event.type === 'message.delta') {
          if (typeof data.delta !== 'string' || typeof data.assistant_message_id !== 'string' ||
              (assistant && assistant !== data.assistant_message_id)) { reset(); return }
          assistant = data.assistant_message_id
          setPreview(previous => ({ ...previous, body: previous.body + data.delta }))
        } else if (event.type === 'turn.phase.changed' && typeof data.phase === 'string') {
          setPreview(previous => ({ ...previous, phase: data.phase }))
        } else if (['turn.completed', 'turn.failed', 'turn.cancelled'].includes(event.type)) {
          reset()
        }
      } catch { reset() }
    }
    for (const name of ['turn.started', 'turn.phase.changed', 'message.delta', 'turn.completed', 'turn.failed', 'turn.cancelled', 'stream.reset']) {
      stream.addEventListener(name, receive)
    }
    stream.onopen = () => { if (!closed) { watch(); window.clearTimeout(timer); timer = undefined; setPreview(previous => ({ ...previous, mode: 'connected' })) } }
    stream.onerror = () => {
      if (closed) return
      if (stream.readyState === EventSource.CLOSED) reset()
      else {
        setPreview(previous => ({ ...previous, mode: 'reconnecting' }))
        if (timer === undefined) timer = window.setTimeout(reset, 2000)
      }
    }
    return () => { closed = true; window.clearTimeout(timer); window.clearTimeout(watchdog); stream.close() }
  }, [id, active, refresh])

  return active ? preview : initial
}
