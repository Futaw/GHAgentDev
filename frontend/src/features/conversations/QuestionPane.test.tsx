import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, expect, it, vi } from 'vitest'
import { QuestionPane } from './QuestionPane'
import type { Viewer } from '../viewers/viewerTypes'
import type { ViewerTurn } from './conversationApi'

const viewer = { id: 'v', content_revision: 2, commit_sha: 'a'.repeat(40), repository: {}, qa_enabled: true } as Viewer
const turn: ViewerTurn = {
  id: 'turn', conversation_id: 'conversation', turn_number: 1, status: 'running', current_phase: 'answering',
  user_message: { id: 'q', content: '質問です', source_references: [], limitations: [] },
  assistant_message: null, history_truncated_pairs: 0, error: null,
  created_at: new Date().toISOString(), cancel_requested_at: null,
}
const older = { id: 'old', viewer_revision: 1, commit_sha: 'b'.repeat(40), read_only: true }
const saved = { ...turn, status: 'completed', assistant_message: {
  id: 'a', content: '<script>保存本文</script>', limitations: [], source_references: [],
} } as const

class FakeStream extends EventTarget {
  static last: FakeStream
  static CLOSED = 2
  readyState = 1
  close = vi.fn()
  constructor() { super(); FakeStream.last = this }
  emit(type: string, data: object) {
    this.dispatchEvent(new MessageEvent(type, { data: JSON.stringify({ turn_id: turn.id, ...data }) }))
  }
}

function setup(enabled = true) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(<QueryClientProvider client={client}><QuestionPane viewer={{ ...viewer, qa_enabled: enabled }} openSource={vi.fn()} /></QueryClientProvider>)
}

afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals() })

it('retains the draft and key after a lost response, and respects IME Enter', async () => {
  const user = userEvent.setup()
  let attempts = 0
  const request = vi.spyOn(globalThis, 'fetch').mockImplementation(async (path, init) => {
    if (init?.method === 'POST') {
      if (++attempts === 1) throw new TypeError('network')
      return Response.json(saved)
    }
    if (String(path).endsWith('/conversations')) return Response.json({ items: [] })
    return Response.json({ viewer_revision: 2, turns: [], active_turn: null })
  })
  setup()
  const composer = screen.getByRole('textbox')
  await waitFor(() => expect(composer).toBeEnabled())
  await user.type(composer, '質問です')
  fireEvent.compositionStart(composer)
  fireEvent.keyDown(composer, { key: 'Enter' })
  fireEvent.compositionEnd(composer)
  fireEvent.keyDown(composer, { key: 'Enter', keyCode: 229 })
  expect(attempts).toBe(0)
  await user.click(screen.getByRole('button', { name: '送信' }))
  expect(await screen.findByRole('alert')).toHaveTextContent('接続')
  expect(composer).toHaveValue('質問です')
  await user.click(screen.getByRole('button', { name: '送信' }))
  expect(await screen.findByText('<script>保存本文</script>')).toBeInTheDocument()
  expect(composer).toHaveValue('')
  const posts = request.mock.calls.filter(([, init]) => init?.method === 'POST')
  expect(posts).toHaveLength(2)
  expect(posts[0][1]?.headers).toEqual(posts[1][1]?.headers)
  expect(posts[0][1]?.body).toBe(posts[1][1]?.body)
})

it('recovers an active Turn, drops duplicated deltas, and restores the saved answer after reset', async () => {
  vi.stubGlobal('EventSource', FakeStream)
  let done = false
  vi.spyOn(globalThis, 'fetch').mockImplementation(async path => {
    if (String(path).endsWith('/conversations')) return Response.json({ items: [] })
    if (String(path).endsWith('/viewer-turns/turn')) return Response.json(done ? saved : turn)
    return Response.json({ viewer_revision: 2, turns: [done ? saved : turn], active_turn: done ? null : turn })
  })
  setup()
  expect(await screen.findByText('回答を作成しています')).toBeInTheDocument()
  const stream = FakeStream.last
  act(() => {
    stream.emit('message.delta', { sequence: 1, delta: '暫定回答', assistant_message_id: 'a' })
    stream.emit('message.delta', { sequence: 1, delta: '重複', assistant_message_id: 'a' })
  })
  expect(screen.getByText('暫定回答')).toBeInTheDocument()
  expect(screen.queryByText(/重複/)).toBeNull()
  done = true
  act(() => stream.emit('stream.reset', { reason: 'missing' }))
  expect(await screen.findByText('<script>保存本文</script>')).toBeInTheDocument()
  expect(screen.queryByText('暫定回答')).toBeNull()
  expect(stream.close).toHaveBeenCalled()
})

it('keeps previous histories readable when new questions are disabled', async () => {
  const user = userEvent.setup()
  vi.spyOn(globalThis, 'fetch').mockImplementation(async path => {
    const url = String(path)
    if (url.endsWith('/conversations')) return Response.json({ items: [older] })
    if (url.includes('conversation_id=old')) return Response.json({
      viewer_revision: 1, turns: [saved], conversation: older, active_turn: null,
    })
    return Response.json({ viewer_revision: 2, turns: [], active_turn: null })
  })
  setup(false)
  expect(screen.getByRole('textbox')).toBeDisabled()
  await screen.findByRole('option', { name: /版 1/ })
  await user.selectOptions(screen.getByLabelText('質問履歴'), 'old')
  expect(await screen.findByText('本文は現在版、質問履歴は版1（閲覧のみ）')).toBeInTheDocument()
  expect(screen.getByText('<script>保存本文</script>')).toBeInTheDocument()
  expect(screen.getByRole('textbox')).toBeDisabled()
})

it('waits for confirmed cancellation and clears the temporary reply on the terminal event', async () => {
  vi.stubGlobal('EventSource', FakeStream)
  const user = userEvent.setup()
  let current = turn
  const request = vi.spyOn(globalThis, 'fetch').mockImplementation(async path => {
    const url = String(path)
    if (url.endsWith('/conversations')) return Response.json({ items: [] })
    if (url.endsWith('/cancel')) {
      current = { ...turn, cancel_requested_at: new Date().toISOString() }
      return Response.json(current, { status: 202 })
    }
    if (url.endsWith('/viewer-turns/turn')) return Response.json(current)
    return Response.json({
      viewer_revision: 2, turns: [current], active_turn: current.status === 'running' ? current : null,
    })
  })
  setup()
  const cancel = await screen.findByRole('button', { name: '中止' })
  act(() => FakeStream.last.emit('message.delta', { sequence: 1, assistant_message_id: 'a', delta: '暫定回答' }))
  await user.click(cancel)
  expect(await screen.findByText('中止を待っています')).toBeInTheDocument()
  expect(cancel).toBeDisabled()
  expect(screen.queryByText('中止しました。')).toBeNull()
  current = { ...current, status: 'cancelled' }
  act(() => FakeStream.last.emit('turn.cancelled', { sequence: 2 }))
  expect(await screen.findByText('中止しました。')).toBeInTheDocument()
  expect(screen.queryByText('暫定回答')).toBeNull()
  expect(request.mock.calls.filter(([url]) => String(url).endsWith('/cancel'))).toHaveLength(1)
  expect(screen.getByRole('button', { name: '再試行' })).toBeEnabled()
})
