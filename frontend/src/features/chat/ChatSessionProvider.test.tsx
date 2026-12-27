import { StrictMode, useState } from 'react'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ChatPage } from './ChatPage'
import { ChatSessionProvider } from './ChatSessionProvider'

const session = {
  id: 'session-1',
  status: 'idle',
  created_at: '2026-10-18T00:00:00Z',
}

const turn = {
  turn_id: 'turn-1',
  status: 'queued',
  events_url: '/api/turns/turn-1/events',
}

class ControllableEventSource {
  static instances: ControllableEventSource[] = []
  onopen: ((event: Event) => void) | null = null
  onerror: ((event: Event) => void) | null = null
  listeners = new Map<string, (event: Event) => void>()
  close = vi.fn()
  sequence = 0
  static CLOSED = 2
  readyState = 1

  constructor(readonly url: string) {
    ControllableEventSource.instances.push(this)
  }

  addEventListener(type: string, listener: EventListenerOrEventListenerObject) {
    this.listeners.set(type, listener as (event: Event) => void)
  }

  emit(type: string, data: object = {}) {
    this.listeners.get(type)?.(new MessageEvent(type, { data: JSON.stringify({ turn_id: turn.turn_id, sequence: ++this.sequence, ...data }) }))
  }
}

function response(body: object, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': status >= 400 ? 'application/problem+json' : 'application/json' },
  })
}

function Harness() {
  const [page, setPage] = useState<'chat' | 'repositories'>('chat')
  return (
    <>
      <button onClick={() => setPage('chat')}>Chatへ</button>
      <button onClick={() => setPage('repositories')}>Repositoriesへ</button>
      {page === 'chat' ? <ChatPage /> : <main>Repository一覧</main>}
    </>
  )
}

beforeEach(() => {
  sessionStorage.clear()
  ControllableEventSource.instances = []
  vi.stubGlobal('EventSource', ControllableEventSource)
  Object.defineProperty(Element.prototype, 'scrollIntoView', {
    configurable: true,
    value: vi.fn(),
  })
})

afterEach(() => {
  vi.useRealTimers()
  cleanup()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe('ChatSessionProvider', () => {
  it('creates only one session under StrictMode', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(response(session))

    render(
      <StrictMode>
        <ChatSessionProvider><ChatPage /></ChatSessionProvider>
      </StrictMode>,
    )

    await waitFor(() => expect(screen.getByLabelText('Codexへの質問')).toBeEnabled())
    expect(fetchMock).toHaveBeenCalledTimes(1)
  })

  it('stops after a session error and retries only when requested', async () => {
    const problem = {
      title: 'Unavailable',
      detail: 'Codex App Serverへ接続できません。',
      status: 503,
      code: 'CODEX_UNAVAILABLE',
      retryable: true,
      trace_id: 'trace-503',
    }
    const fetchMock = vi.spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce(response(problem, 503))
      .mockResolvedValueOnce(response(session))

    render(<ChatSessionProvider><ChatPage /></ChatSessionProvider>)

    expect(await screen.findByText(problem.detail)).toBeInTheDocument()
    expect(screen.getByText('トレースID: trace-503')).toBeInTheDocument()
    await new Promise((resolve) => window.setTimeout(resolve, 20))
    expect(fetchMock).toHaveBeenCalledTimes(1)

    await userEvent.click(screen.getByRole('button', { name: '再試行' }))
    await waitFor(() => expect(screen.getByLabelText('Codexへの質問')).toBeEnabled())
    expect(fetchMock).toHaveBeenCalledTimes(2)
  })

  it('keeps messages and the event stream while navigating between child pages', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce(response(session))
      .mockResolvedValueOnce(response(turn, 202))

    render(<ChatSessionProvider><Harness /></ChatSessionProvider>)
    const input = await screen.findByLabelText('Codexへの質問')
    await waitFor(() => expect(input).toBeEnabled())
    fireEvent.change(input, { target: { value: '登録処理を説明してください' } })
    await userEvent.click(screen.getByRole('button', { name: '送信' }))

    await screen.findByText('質問を受け付けました')
    const stream = ControllableEventSource.instances[0]
    act(() => {
      stream.emit('turn.started')
      stream.emit('message.delta', { delta: '回答の途中' })
    })
    await screen.findByText('回答を作成しています')

    await userEvent.click(screen.getByRole('button', { name: 'Repositoriesへ' }))
    expect(screen.getByText('Repository一覧')).toBeInTheDocument()
    expect(stream.close).not.toHaveBeenCalled()

    await userEvent.click(screen.getByRole('button', { name: 'Chatへ' }))
    expect(screen.getByText('登録処理を説明してください')).toBeInTheDocument()
    expect(screen.getByText('回答の途中')).toBeInTheDocument()
    expect(screen.getByText('回答を作成しています')).toBeInTheDocument()
    expect(fetchMock).toHaveBeenCalledTimes(2)
  })

  it('shows reconnecting state without discarding the active turn', async () => {
    vi.spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce(response(session))
      .mockResolvedValueOnce(response(turn, 202))

    render(<ChatSessionProvider><ChatPage /></ChatSessionProvider>)
    const input = await screen.findByLabelText('Codexへの質問')
    await waitFor(() => expect(input).toBeEnabled())
    fireEvent.change(input, { target: { value: '質問' } })
    await userEvent.click(screen.getByRole('button', { name: '送信' }))
    await waitFor(() => expect(ControllableEventSource.instances).toHaveLength(1))

    act(() => ControllableEventSource.instances[0].onerror?.(new Event('error')))
    expect(await screen.findByText('進捗表示へ再接続しています')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '中止' })).toBeInTheDocument()
  })

  it('shows each progress stage, delayed guidance, and enables input after completion', async () => {
    let resolveTurn!: (value: Response) => void
    const turnResponse = new Promise<Response>((resolve) => {
      resolveTurn = resolve
    })
    vi.spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce(response(session))
      .mockReturnValueOnce(turnResponse)
      .mockResolvedValueOnce(response({ ...session, messages: [{ id: "u", role: "user", content: "進捗を確認する" }, { id: "a", role: "assistant", content: "回答", status: "completed" }], turn: { ...turn, status: "completed" }, sequence: 3, accepted_turn_id: null }))

    render(<ChatSessionProvider><ChatPage /></ChatSessionProvider>)
    const input = await screen.findByLabelText('Codexへの質問')
    await waitFor(() => expect(input).toBeEnabled())

    const startedAt = new Date('2026-10-20T00:00:00Z').getTime()
    vi.useFakeTimers()
    vi.setSystemTime(startedAt)
    fireEvent.change(input, { target: { value: '進捗を確認する' } })
    fireEvent.click(screen.getByRole('button', { name: '送信' }))

    expect(screen.getByText('質問を送信しています')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '中止' })).not.toBeInTheDocument()

    await act(async () => {
      resolveTurn(response(turn, 202))
      await turnResponse
    })
    expect(screen.getByText('質問を受け付けました')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '中止' })).toBeInTheDocument()

    const stream = ControllableEventSource.instances[0]
    act(() => stream.emit('turn.started'))
    expect(screen.getByText('Codexが処理しています')).toBeInTheDocument()
    act(() => stream.emit('message.delta', { delta: '回答' }))
    expect(screen.getByText('回答を作成しています')).toBeInTheDocument()

    vi.setSystemTime(startedAt + 30_000)
    act(() => vi.advanceTimersByTime(1_000))
    expect(screen.getByText('経過時間 00:31')).toBeInTheDocument()
    expect(screen.getByText('通常より時間がかかっています。処理は継続中です。')).toBeInTheDocument()

    await act(async () => stream.emit('turn.completed'))
    expect(input).toBeEnabled()
    expect(screen.queryByLabelText('Codexの処理状況')).not.toBeInTheDocument()
  })
})

const snapshotMessages = [
  { id: 'u', role: 'user', content: '質問', status: 'completed', created_at: session.created_at },
  { id: 'a', role: 'assistant', content: '前半', status: 'streaming', created_at: session.created_at },
]
function snapshotValue(status = 'running', content = '前半', sequence = 4) {
  return { ...session, messages: [snapshotMessages[0], { ...snapshotMessages[1], content }],
    turn: { ...turn, status, started_at: session.created_at, error_message: null }, sequence, accepted_turn_id: null }
}

it('restores the same Chat on reload and recovers a gap without duplicating text', async () => {
  sessionStorage.setItem('repospec.chat.session', session.id)
  const fetchMock = vi.spyOn(globalThis, 'fetch')
    .mockResolvedValueOnce(response(snapshotValue()))
    .mockResolvedValueOnce(response(snapshotValue('running', '前半後半', 7)))
    .mockResolvedValueOnce(response(snapshotValue('completed', '前半後半確定', 9)))
  render(<ChatSessionProvider><ChatPage /></ChatSessionProvider>)
  expect(await screen.findByText('前半')).toBeInTheDocument()
  const stream = ControllableEventSource.instances[0]
  expect(stream.url).toContain('after=4')
  act(() => stream.emit('message.delta', { sequence: 4, delta: '重複' }))
  expect(screen.queryByText(/重複/)).not.toBeInTheDocument()
  act(() => stream.emit('message.delta', { sequence: 6, delta: '欠落' }))
  expect(await screen.findByText('前半後半')).toBeInTheDocument()
  expect(screen.queryByText(/欠落/)).not.toBeInTheDocument()
  const reconnected = ControllableEventSource.instances[1]
  expect(reconnected.url).toContain('after=7')
  act(() => stream.emit('message.delta', { sequence: 5, delta: '古い接続' }))
  expect(screen.queryByText(/古い接続/)).not.toBeInTheDocument()
  act(() => reconnected.emit('turn.completed', { sequence: 8 }))
  expect(await screen.findByText('前半後半確定')).toBeInTheDocument()
  expect(screen.getByLabelText('Codexへの質問')).toBeEnabled()
  expect(fetchMock.mock.calls.every(([, init]) => init?.method !== 'POST')).toBe(true)
  expect(sessionStorage.length).toBe(1)
  expect(sessionStorage.getItem('repospec.chat.session')).toBe(session.id)
})

it('recovers a lost POST response from the accepted idempotency key', async () => {
  let acceptedKey = ''
  const fetchMock = vi.spyOn(globalThis, 'fetch').mockImplementation(async (path, init) => {
    if (String(path).endsWith('/sessions')) return response(session)
    if (init?.method === 'POST') {
      acceptedKey = new Headers(init.headers).get('Idempotency-Key') ?? ''
      throw new Error('response lost')
    }
    expect(new Headers(init?.headers).get('Idempotency-Key')).toBe(acceptedKey)
    return response({ ...snapshotValue('running', '前半'), accepted_turn_id: turn.turn_id })
  })
  render(<ChatSessionProvider><ChatPage /></ChatSessionProvider>)
  const input = await screen.findByLabelText('Codexへの質問')
  await waitFor(() => expect(input).toBeEnabled())
  fireEvent.change(input, { target: { value: '質問' } })
  await userEvent.click(screen.getByRole('button', { name: '送信' }))
  expect(await screen.findByText('前半')).toBeInTheDocument()
  expect(screen.getAllByText('質問')).toHaveLength(1)
  expect(fetchMock.mock.calls.filter(([path]) => String(path).endsWith('/messages'))).toHaveLength(1)
  expect(sessionStorage.getItem('repospec.chat.pending')).toBeNull()
})

it('explains a missing session after Backend restart and waits for an explicit retry', async () => {
  sessionStorage.setItem('repospec.chat.session', session.id)
  const fetchMock = vi.spyOn(globalThis, 'fetch')
    .mockResolvedValueOnce(response({ status: 404, detail: 'missing' }, 404))
    .mockResolvedValueOnce(response({ ...session, id: 'new-session' }, 201))
  render(<ChatSessionProvider><ChatPage /></ChatSessionProvider>)
  expect(await screen.findByText(/以前のChatを復元できません/)).toBeInTheDocument()
  expect(fetchMock).toHaveBeenCalledTimes(1)
  expect(sessionStorage.getItem('repospec.chat.session')).toBeNull()
  await userEvent.click(screen.getByRole('button', { name: '再試行' }))
  await waitFor(() => expect(screen.getByLabelText('Codexへの質問')).toBeEnabled())
  expect(sessionStorage.getItem('repospec.chat.session')).toBe('new-session')
})

it('retains only the pending request key when reloading before acceptance', async () => {
  sessionStorage.setItem('repospec.chat.session', session.id)
  sessionStorage.setItem('repospec.chat.pending', 'pending-key')
  const fetchMock = vi.spyOn(globalThis, 'fetch')
    .mockResolvedValueOnce(response({ ...session, messages: [], turn: null, sequence: 0, accepted_turn_id: null }))
    .mockResolvedValueOnce(response(turn, 202))
  render(<ChatSessionProvider><ChatPage /></ChatSessionProvider>)
  expect(await screen.findByText(/前回の送信を確認できませんでした/)).toBeInTheDocument()
  expect(screen.queryByRole('button', { name: '同じ内容を再送信' })).not.toBeInTheDocument()
  const input = screen.getByLabelText('Codexへの質問')
  fireEvent.change(input, { target: { value: '再入力した質問' } })
  await userEvent.click(screen.getByRole('button', { name: '送信' }))
  await screen.findByText('質問を受け付けました')
  expect(new Headers(fetchMock.mock.calls[1][1]?.headers).get('Idempotency-Key')).toBe('pending-key')
  expect(sessionStorage.getItem('repospec.chat.pending')).toBeNull()
  expect([...Array(sessionStorage.length)].map((_, i) => sessionStorage.getItem(sessionStorage.key(i)!))).toEqual([session.id])
})
