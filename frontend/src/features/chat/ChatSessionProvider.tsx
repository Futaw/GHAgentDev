import { type ReactNode, useCallback, useEffect, useMemo, useReducer, useRef, useState } from 'react'
import { api, ApiError, type ProblemDetails } from '../../lib/api'
import { EventSequence } from '../../lib/eventSequence'
import type { ChatMessage, ChatSession, ChatSnapshot, TurnAccepted } from '../../lib/types'
import { chatReducer, initialChatState, type ChatState } from './chatReducer'
import { ChatSessionContext, type ChatSessionContextValue, type ProgressStage, type SessionStatus } from './chatSessionContext'
import { clearChatStorage, readPending, readSession, savePending, saveSession } from './chatStorage'

type Subscription = TurnAccepted & { cursor: number }
const active = (status: string) => status === 'queued' || status === 'running'
const newOptimisticMessage = (role: 'user' | 'assistant', content: string): ChatMessage => ({
  id: crypto.randomUUID(), role, content, status: role === 'assistant' ? 'streaming' : 'completed', created_at: new Date().toISOString(),
})
function problemFrom(error: unknown, fallback: string): ProblemDetails {
  if (error instanceof ApiError) return error.problem
  return { title: 'Request failed', detail: fallback, status: 0, code: 'UNKNOWN_ERROR', retryable: true, trace_id: '' }
}
function snapshot(id: string, key: string | null, signal?: AbortSignal) {
  return api<ChatSnapshot>(`/api/chat/sessions/${id}`, {
    cache: 'no-store', signal: signal ? AbortSignal.any([signal, AbortSignal.timeout(10000)]) : AbortSignal.timeout(10000), headers: key ? { 'Idempotency-Key': key } : {},
  })
}

export function ChatSessionProvider({ children }: { children: ReactNode }) {
  const [sessionStatus, setSessionStatus] = useState<SessionStatus>('uninitialized')
  const [sessionError, setSessionError] = useState<ProblemDetails | null>(null)
  const [sessionId, setSessionId] = useState<string | null>(null)
  const [turn, setTurn] = useState<Subscription | null>(null)
  const [state, dispatch] = useReducer(chatReducer, initialChatState)
  const [progressStage, setProgressStage] = useState<ProgressStage | null>(null)
  const [progressStartedAt, setProgressStartedAt] = useState<number | null>(null)
  const [requestTraceId, setRequestTraceId] = useState('')
  const statusRef = useRef<SessionStatus>('uninitialized')
  const sessionPromiseRef = useRef<Promise<void> | null>(null)
  const lastInputRef = useRef('')
  const pendingKey = useRef<string | null>(null)
  const messageRequestPendingRef = useRef(false)
  const activeStageRef = useRef<ProgressStage>('accepted')
  const recoveryRef = useRef<() => void>(() => {})
  const mounted = useRef(true)
  const recoveryStreak = useRef(0)
  useEffect(() => { mounted.current = true; return () => { mounted.current = false } }, [])

  const applySnapshot = useCallback((value: ChatSnapshot) => {
    if (value.accepted_turn_id) { pendingKey.current = null; savePending(null) }
    const current = value.turn
    const running = current && active(current.status)
    const status: ChatState['status'] = running ? (current.status === 'queued' ? 'queued' : 'running') :
      current?.status === 'failed' ? 'failed' : current?.status === 'cancelled' ? 'cancelled' : 'idle'
    dispatch({ type: 'loaded', messages: value.messages, status, error: current?.error_message ?? null })
    lastInputRef.current = [...value.messages].reverse().find(message => message.role === 'user')?.content ?? ''
    if (running) {
      activeStageRef.current = value.messages.at(-1)?.content ? 'answering' : current.status === 'queued' ? 'accepted' : 'running'
      setProgressStage(activeStageRef.current)
      setProgressStartedAt(Date.parse(current.started_at))
      setTurn({ ...current, cursor: value.sequence })
    } else {
      setTurn(null); setProgressStage(null); setProgressStartedAt(null)
    }
  }, [])

  const expireSession = useCallback(() => {
    clearChatStorage(); pendingKey.current = null
    setSessionId(null); setTurn(null); setProgressStage(null); setProgressStartedAt(null)
    dispatch({ type: 'loaded', messages: [], status: 'idle' })
    statusRef.current = 'failed'; setSessionStatus('failed')
    setSessionError({ title: 'Session expired', detail: '以前のChatを復元できません。Backendの再起動または保存期限切れです。再試行で新しく開始できます。', status: 404, code: 'RESOURCE_NOT_FOUND', retryable: true, trace_id: '' })
  }, [])

  const prepareSession = useCallback(async (allowRetry: boolean) => {
    if (statusRef.current === 'ready' || statusRef.current === 'preparing') return sessionPromiseRef.current ?? Promise.resolve()
    if (statusRef.current === 'failed' && !allowRetry) return
    statusRef.current = 'preparing'; setSessionStatus('preparing'); setSessionError(null)
    const request = (async () => {
      const saved = readSession()
      pendingKey.current = readPending()
      try {
        if (saved) {
          const value = await snapshot(saved, pendingKey.current)
          if (!mounted.current) return
          setSessionId(value.id); applySnapshot(value)
          if (pendingKey.current && !active(value.turn?.status ?? '')) {
            lastInputRef.current = '';
            dispatch({ type: 'failed', message: '前回の送信を確認できませんでした。同じ質問を再入力して送信できます。' })
          }
        } else {
          const value = await api<ChatSession>('/api/chat/sessions', { method: 'POST', signal: AbortSignal.timeout(40000) })
          if (!mounted.current) return
          setSessionId(value.id); saveSession(value.id)
          pendingKey.current = null; savePending(null)
          dispatch({ type: 'loaded', messages: [], status: 'idle' })
        }
        statusRef.current = 'ready'; setSessionStatus('ready')
      } catch (error) {
        if (!mounted.current) return
        if (saved && error instanceof ApiError && error.problem.status === 404) { expireSession(); return }
        statusRef.current = 'failed'; setSessionStatus('failed')
        setSessionError(problemFrom(error, 'セッションを開始できませんでした。'))
      }
    })().finally(() => { sessionPromiseRef.current = null })
    sessionPromiseRef.current = request
    return request
  }, [applySnapshot, expireSession])
  const ensureSession = useCallback(() => prepareSession(false), [prepareSession])
  const retrySession = useCallback(() => prepareSession(true), [prepareSession])
  const newSession = useCallback(async () => {
    if (turn || messageRequestPendingRef.current) return
    clearChatStorage(); pendingKey.current = null; lastInputRef.current = ''
    setSessionId(null); dispatch({ type: 'loaded', messages: [], status: 'idle' })
    statusRef.current = 'uninitialized'
    await prepareSession(true)
  }, [turn, prepareSession])

  useEffect(() => {
    if (!turn || !sessionId) return
    let disposed = false
    let recovering = false
    let streamClosed = false
    let watchdog: number | undefined
    let timer: number | undefined
    let attempts = 0
    const controller = new AbortController()
    const sequence = new EventSequence(turn.cursor)
    const stream = new EventSource(`${turn.events_url}?after=${turn.cursor}`)
    const clearTimer = () => { window.clearTimeout(timer); timer = undefined }
    const recover = async () => {
      if (disposed || recovering) return
      recovering = true; streamClosed = true; clearTimer(); window.clearTimeout(watchdog); stream.close(); setProgressStage('recovering')
      try {
        const value = await snapshot(sessionId, pendingKey.current, controller.signal)
        if (!disposed) {
          if (!active(value.turn?.status ?? '')) recoveryStreak.current = 0
          applySnapshot(value)
        }
      } catch (error) {
        if (disposed) return
        if (error instanceof ApiError && error.problem.status === 404) { expireSession(); return }
        recovering = false
        if (++attempts < 5) timer = window.setTimeout(() => void recover(), 1000 * 2 ** (attempts - 1))
        else setProgressStage('recovery_wait')
      }
    }
    recoveryRef.current = () => { attempts = 0; recoveryStreak.current = 0; void recover() }
    const watch = () => {
      window.clearTimeout(watchdog)
      if (!streamClosed) watchdog = window.setTimeout(() => void recover(), 75000)
    }
    watch()
    stream.addEventListener('heartbeat', watch)
    const receive = (raw: Event) => {
      if (disposed || streamClosed) return
      watch()
      if (raw.type === 'stream.reset') {
        if (++recoveryStreak.current > 5) {
          streamClosed = true; stream.close(); clearTimer(); window.clearTimeout(watchdog); setProgressStage('recovery_wait')
        } else if (recoveryStreak.current > 1) {
          streamClosed = true; stream.close(); setProgressStage('recovering')
          timer = window.setTimeout(() => void recover(), 1000 * 2 ** (recoveryStreak.current - 2))
        } else void recover()
        return
      }
      try {
        const data = sequence.accept(raw as MessageEvent<string>, 'turn_id', turn.turn_id)
        if (!data) return
        recoveryStreak.current = 0
        if (raw.type === 'turn.started') {
          dispatch({ type: 'started' }); activeStageRef.current = 'running'; setProgressStage('running')
        } else if (raw.type === 'message.delta') {
          if (typeof data.delta !== 'string') throw new Error('invalid delta')
          dispatch({ type: 'delta', delta: data.delta }); activeStageRef.current = 'answering'; setProgressStage('answering')
        } else if (['turn.completed', 'turn.failed', 'turn.cancelled'].includes(raw.type)) {
          void recover()
        }
      } catch { void recover() }
    }
    for (const name of ['turn.started', 'message.delta', 'activity.started', 'activity.completed', 'turn.completed', 'turn.failed', 'turn.cancelled', 'stream.reset']) stream.addEventListener(name, receive)
    stream.onopen = () => { if (!disposed && !streamClosed) { watch(); clearTimer(); setProgressStage(activeStageRef.current) } }
    stream.onerror = () => {
      if (disposed || streamClosed) return
      setProgressStage('reconnecting')
      if (stream.readyState === EventSource.CLOSED) void recover()
      else if (timer === undefined) timer = window.setTimeout(() => void recover(), 2000)
    }
    return () => { disposed = true; clearTimer(); window.clearTimeout(watchdog); controller.abort(); stream.close(); recoveryRef.current = () => {} }
  }, [turn, sessionId, applySnapshot, expireSession])

  const submit = useCallback((rawContent: string) => {
    const content = rawContent.trim()
    if (!content || !sessionId || turn || messageRequestPendingRef.current || ['submitting', 'queued', 'running'].includes(state.status)) return false
    messageRequestPendingRef.current = true
    lastInputRef.current = content; setRequestTraceId('')
    recoveryStreak.current = 0
    const key = pendingKey.current ?? crypto.randomUUID()
    pendingKey.current = key; savePending(key)
    dispatch({ type: 'submitted', user: newOptimisticMessage('user', content), assistant: newOptimisticMessage('assistant', '') })
    activeStageRef.current = 'submitting'; setProgressStage('submitting'); setProgressStartedAt(Date.now())
    void (async () => {
      try {
        const accepted = await api<TurnAccepted>(`/api/chat/sessions/${sessionId}/messages`, {
          method: 'POST', signal: AbortSignal.timeout(10000), headers: { 'Idempotency-Key': key }, body: JSON.stringify({ content }),
        })
        if (!mounted.current) return
        pendingKey.current = null; savePending(null)
        if (!active(accepted.status)) {
          const value = await snapshot(sessionId, key)
          if (mounted.current) applySnapshot(value)
          return
        }
        dispatch({ type: 'accepted' }); activeStageRef.current = 'accepted'; setProgressStage('accepted'); setTurn({ ...accepted, cursor: 0 })
      } catch (error) {
        if (!mounted.current) return
        const problem = problemFrom(error, 'メッセージを送信できませんでした。')
        setRequestTraceId(problem.trace_id)
        try {
          const value = await snapshot(sessionId, key)
          if (!mounted.current) return
          applySnapshot(value)
          if (problem.status === 409 && value.accepted_turn_id) {
            dispatch({ type: 'notice', message: problem.detail })
          } else if (!value.accepted_turn_id && !active(value.turn?.status ?? '')) {
            if (problem.status >= 400 && problem.status < 500) { pendingKey.current = null; savePending(null) }
            lastInputRef.current = content
            dispatch({ type: 'failed', message: problem.detail })
          }
        } catch (failure) {
          if (!mounted.current) return
          if (failure instanceof ApiError && failure.problem.status === 404) { expireSession(); return }
          statusRef.current = 'failed'; setSessionStatus('failed')
          setSessionError(problemFrom(failure, '送信結果を確認できませんでした。再試行で状態を取得してください。'))
          setProgressStage(null); setProgressStartedAt(null)
        }
      } finally { messageRequestPendingRef.current = false }
    })()
    return true
  }, [sessionId, state.status, turn, applySnapshot, expireSession])

  const cancel = useCallback(async () => {
    if (!turn) return
    try { await api(`/api/turns/${turn.turn_id}/cancel`, { method: 'POST', signal: AbortSignal.timeout(10000) }) }
    catch { recoveryRef.current() }
  }, [turn])
  const canRetryMessage = Boolean(lastInputRef.current)
  const busy = ['submitting', 'queued', 'running'].includes(state.status)
  const value = useMemo<ChatSessionContextValue>(() => ({
    sessionStatus, sessionError, state, progressStage, progressStartedAt, requestTraceId, busy,
    canCancel: turn !== null, canRetryMessage, ensureSession, retrySession, newSession, recoverNow: () => recoveryRef.current(), submit, cancel,
    retryLastMessage: () => submit(lastInputRef.current),
  }), [busy, canRetryMessage, cancel, ensureSession, progressStage, progressStartedAt, requestTraceId, retrySession, newSession, sessionError, sessionStatus, state, submit, turn])
  return <ChatSessionContext.Provider value={value}>{children}</ChatSessionContext.Provider>
}
