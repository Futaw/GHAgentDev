import { useEffect, useState } from 'react'

const initial = { body: '', phase: '', mode: 'connected' as 'connected' | 'reconnecting' | 'polling' }

export function useAnswerStream(id: string, active: boolean, refresh: () => void) {
  const [preview, setPreview] = useState(initial)

  useEffect(() => {
    if (!active || typeof EventSource === 'undefined') return
    let closed = false
    let sequence = 0
    let assistant: string | undefined
    const stream = new EventSource(`/api/viewer-turns/${id}/events?after=0`)
    const reset = () => {
      closed = true
      stream.close()
      setPreview({ ...initial, mode: 'polling' })
      refresh()
    }
    const receive = (event: MessageEvent<string>) => {
      if (closed) return
      try {
        const data = JSON.parse(event.data)
        if (data.turn_id !== id) return
        if (event.type === 'stream.reset') { reset(); return }
        if (!Number.isSafeInteger(data.sequence)) { reset(); return }
        if (data.sequence <= sequence) return
        if (data.sequence !== sequence + 1) { reset(); return }
        sequence = data.sequence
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
    stream.onopen = () => setPreview(previous => ({ ...previous, mode: 'connected' }))
    stream.onerror = () => {
      if (stream.readyState === EventSource.CLOSED) reset()
      else setPreview(previous => ({ ...previous, mode: 'reconnecting' }))
    }
    return () => { closed = true; stream.close() }
  }, [id, active, refresh])

  return active ? preview : initial
}
