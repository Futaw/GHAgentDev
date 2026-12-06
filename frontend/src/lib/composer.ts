import type { KeyboardEvent } from 'react'

export function isSendKey(event: KeyboardEvent<HTMLTextAreaElement>, composing: boolean) {
  return event.key === 'Enter' && !event.shiftKey && !composing &&
    !event.nativeEvent.isComposing && event.nativeEvent.keyCode !== 229
}
