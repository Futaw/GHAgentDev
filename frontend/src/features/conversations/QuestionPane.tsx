import { useInfiniteQuery, useQuery, useQueryClient } from '@tanstack/react-query'
import { useCallback, useEffect, useRef, useState } from 'react'
import { ApiError } from '../../lib/api'
import { isSendKey } from '../../lib/composer'
import type { SourceSelection } from '../sources/sourceApi'
import type { Viewer } from '../viewers/viewerTypes'
import { cancelTurn, getConversations, getMessages, getTurn, isActive, retryTurn, sendQuestion, type ViewerTurn } from './conversationApi'
import { useAnswerStream } from './useAnswerStream'

const phases: Record<string, string> = {
  queued: '受付済み', preparing_snapshot: '生成元コードを準備しています',
  checking_safety: '安全設定を確認しています', answering: '回答を作成しています',
  validating_answer: '参照を検証しています', saving_answer: '回答を保存しています',
}

function RequestError({ error }: { error: unknown }) {
  return <p role="alert">{error instanceof ApiError ? error.message : '通信に失敗しました。再試行してください。'}
    {error instanceof ApiError && error.problem.trace_id && <small> ({error.problem.trace_id})</small>}</p>
}

function ActiveAnswer({ turn, refresh }: { turn: ViewerTurn; refresh: () => void }) {
  const preview = useAnswerStream(turn.id, true, refresh)
  const [now, setNow] = useState(Date.now)
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 1000)
    return () => window.clearInterval(timer)
  }, [])
  const seconds = Math.max(0, Math.floor((now - Date.parse(turn.created_at)) / 1000))
  return <>
    <p role="status">{turn.cancel_requested_at ? '中止を待っています' :
      phases[preview.phase || turn.current_phase] ?? '処理中'}
      {preview.mode === 'reconnecting' && ' · 再接続中'}
      {preview.mode === 'polling' && ' · 状態を確認中'}
    </p>
    <small>{seconds}秒経過{seconds >= 30 && ' · 処理を続けています'}</small>
    {preview.body && <><p>回答中・参照未検証</p><p className="qa-text">{preview.body}</p></>}
  </>
}

export function QuestionPane({ viewer, openSource }: {
  viewer: Viewer
  openSource: (selection: SourceSelection) => void
}) {
  const client = useQueryClient()
  const [selected, select] = useState('current')
  const [draft, setDraft] = useState('')
  const [tracked, setTracked] = useState<ViewerTurn>()
  const [pending, setPending] = useState<'send' | 'retry' | 'cancel' | null>(null)
  const busy = pending !== null
  const [error, setError] = useState<unknown>()
  const submitting = useRef(false)
  const composing = useRef(false)
  const sendAttempt = useRef<{ content: string; key: string; revision: number } | null>(null)
  const retryAttempts = useRef(new Map<string, string>())
  const finalized = useRef(new Set<string>())
  const id = viewer.id
  const enabled = viewer.qa_enabled === true

  const versions = useInfiniteQuery({
    queryKey: ['viewerConversations', id], initialPageParam: null as number | null,
    queryFn: ({ pageParam, signal }) => getConversations(id, pageParam, signal),
    getNextPageParam: page => page.next_before_revision,
    retry: false,
  })
  const history = useInfiniteQuery({
    queryKey: ['viewerMessages', id, selected], initialPageParam: null as number | null,
    queryFn: ({ pageParam, signal }) => getMessages(id, selected, pageParam, signal),
    getNextPageParam: page => page.next_before_turn_number,
    retry: false,
  })
  const latest = history.data?.pages[0]
  const trackedBelongs = selected === 'current' && tracked &&
    (!latest?.conversation || tracked.conversation_id === latest.conversation.id)
  const candidate = latest?.active_turn ?? (trackedBelongs && isActive(tracked) ? tracked : undefined)
  const turnId = candidate?.id
  const status = useQuery({
    queryKey: ['viewerTurns', turnId], enabled: Boolean(turnId),
    queryFn: ({ signal }) => getTurn(turnId!, signal),
    refetchInterval: query => isActive(query.state.data ?? candidate) ? 5000 : false,
    refetchIntervalInBackground: true, retry: 2, retryDelay: attempt => Math.min(1000 * 2 ** attempt, 5000), meta: { viewerId: id },
  })
  const savedTerminal = history.data?.pages.flatMap(page => page.turns ?? [])
    .find(turn => turn.id === turnId && !isActive(turn))
  const active = savedTerminal ?? status.data ?? candidate
  const invalidate = useCallback(() => {
    void client.invalidateQueries({ queryKey: ['viewerMessages', id] })
    void client.invalidateQueries({ queryKey: ['viewerConversations', id] })
  }, [client, id])
  const refresh = useCallback(() => {
    void client.invalidateQueries({ queryKey: ['viewerTurns', turnId] })
  }, [client, turnId])

  useEffect(() => {
    if (active && !isActive(active) && !finalized.current.has(active.id)) {
      finalized.current.add(active.id)
      invalidate()
    }
  }, [active, invalidate])
  const revisionSeen = useRef(viewer.content_revision)
  useEffect(() => {
    if (revisionSeen.current === viewer.content_revision) return
    revisionSeen.current = viewer.content_revision
    invalidate()
  }, [viewer.content_revision, invalidate])

  const rows = new Map(history.data?.pages.flatMap(page => page.turns ?? []).map(turn => [turn.id, turn]))
  if (trackedBelongs &&
      (!rows.has(tracked.id) || isActive(rows.get(tracked.id)))) rows.set(tracked.id, tracked)
  if (active) rows.set(active.id, active)
  const readOnly = selected !== 'current' || latest?.conversation?.read_only
  const ready = Boolean(latest && latest.viewer_revision === viewer.content_revision)
  const question = draft.trim()
  const tooLong = [...question].length > 8000 || new TextEncoder().encode(question).length > 32768
  const canSend = enabled && !readOnly && ready && !history.isError && !busy && !isActive(active)

  async function perform(action: () => Promise<ViewerTurn>, kind: 'send' | 'retry' | 'cancel') {
    if (submitting.current) return
    submitting.current = true
    setPending(kind)
    setError(undefined)
    try {
      const turn = await action()
      await client.cancelQueries({ queryKey: ['viewerTurns', turn.id], exact: true })
      client.setQueryData<ViewerTurn>(['viewerTurns', turn.id], previous =>
        previous && !isActive(previous) ? previous : turn)
      setTracked(turn)
      if (kind === 'send') { sendAttempt.current = null; setDraft('') }
      invalidate()
    } catch (failure) {
      setError(failure)
      if (failure instanceof ApiError && failure.problem.code === 'VIEWER_CHANGED') {
        sendAttempt.current = null
        void client.invalidateQueries({ queryKey: ['viewers', id] })
        invalidate()
      }
    } finally {
      submitting.current = false
      setPending(null)
    }
  }

  function submit() {
    const content = question
    if (!canSend || !content || tooLong || submitting.current) return false
    if (sendAttempt.current?.content !== content) {
      sendAttempt.current = { content, key: crypto.randomUUID(), revision: viewer.content_revision }
    }
    const attempt = sendAttempt.current
    void perform(() => sendQuestion(id, attempt.revision, attempt.content, attempt.key), 'send')
    return true
  }

  const revision = latest?.viewer_revision ?? viewer.content_revision
  const commit = latest?.commit_sha ?? viewer.commit_sha
  return <div className="qa-pane">
    <p className="qa-version">版 {revision} · <span className="mono" title={commit}>{commit.slice(0, 12)}</span></p>
    {readOnly ? <p>本文は現在版、質問履歴は版{revision}（閲覧のみ）</p> :
      viewer.repository.latest_commit_sha && viewer.repository.latest_commit_sha !== commit &&
      <p>この質問はViewer生成時のCommitが対象です。</p>}
    {!enabled && <p>新しい質問と再試行は現在無効です。</p>}
    <label>質問履歴 <select value={selected} disabled={busy} onChange={event => select(event.target.value)}>
      <option value="current">現在版</option>
      {versions.data?.pages.flatMap(page => page.items ?? []).filter(item => item.read_only).map(item =>
        <option key={item.id} value={item.id}>版 {item.viewer_revision} · {item.commit_sha.slice(0, 12)}</option>)}
    </select></label>
    {versions.hasNextPage && <button className="secondary" disabled={versions.isFetchingNextPage}
      onClick={() => void versions.fetchNextPage()}>古い版を読み込む</button>}
    {versions.isError && <div><RequestError error={versions.error} />
      <button className="secondary" onClick={() => void versions.refetch()}>版一覧を再取得</button></div>}
    {history.isPending && <p role="status">履歴を読み込んでいます…</p>}
    {history.isError && <div><RequestError error={history.error} />
      <button className="secondary" onClick={() => void history.refetch()}>履歴を再取得</button></div>}
    {history.isSuccess && !rows.size && <p>質問はまだありません。</p>}
    {history.hasNextPage && <button className="secondary" disabled={history.isFetchingNextPage}
      onClick={() => void history.fetchNextPage()}>以前の質問を読み込む</button>}
    <div className="qa-history">
      {[...rows.values()].sort((a, b) => a.turn_number - b.turn_number).map(turn => <article key={turn.id} className="qa-turn">
        <h3>質問 {turn.turn_number}</h3>
        <p className="qa-text">{turn.user_message.content}</p>
        {turn.history_truncated_pairs > 0 && <small>過去の質問と回答 {turn.history_truncated_pairs} 組を省略しました。</small>}
        {isActive(turn) && turn.id === active?.id && <>
          <ActiveAnswer key={turn.id} turn={turn} refresh={refresh} />
          {status.isError && <div><RequestError error={status.error} /><button className="secondary" onClick={() => void status.refetch()}>状態を再取得</button></div>}
          <button className="secondary" disabled={busy || !!turn.cancel_requested_at}
            onClick={() => void perform(() => cancelTurn(turn.id), 'cancel')}>中止</button>
        </>}
        {turn.status === 'failed' && <p role="alert">{turn.error?.detail ?? '回答の作成に失敗しました。'}
          {turn.error?.trace_id && <small> ({turn.error.trace_id})</small>}</p>}
        {turn.status === 'cancelled' && <p>中止しました。</p>}
        {(turn.status === 'cancelled' || (turn.status === 'failed' && turn.error?.retryable)) && !readOnly &&
          <button className="secondary" disabled={!canSend} onClick={() => {
            const key = retryAttempts.current.get(turn.id) ?? crypto.randomUUID()
            retryAttempts.current.set(turn.id, key)
            void perform(async () => {
              const response = await retryTurn(turn.id, key)
              retryAttempts.current.delete(turn.id)
              return response
            }, 'retry')
          }}>再試行</button>}
        {turn.assistant_message && <>
          <h4>回答</h4><p className="qa-text">{turn.assistant_message.content}</p>
          {turn.assistant_message.source_references.map(reference => <button type="button" className="secondary qa-reference" key={reference.id}
            onClick={() => openSource({ viewerId: id, revision, reference, messageId: turn.assistant_message!.id })}>
            {reference.description} <span className="mono">{reference.path}:{reference.start_line}–{reference.end_line}</span>
          </button>)}
          {!!turn.assistant_message.limitations.length && <><h4>回答の制約</h4>
            <ul>{turn.assistant_message.limitations.map((item, index) => <li key={index}>{item}</li>)}</ul></>}
        </>}
      </article>)}
    </div>
    {!!error && <RequestError error={error} />}
    <form onSubmit={event => { event.preventDefault(); submit() }}>
      <label>Viewerへの質問<textarea value={draft} rows={3}
        disabled={!canSend} onChange={event => setDraft(event.target.value)}
        onCompositionStart={() => { composing.current = true }}
        onCompositionEnd={() => { composing.current = false }}
        onKeyDown={event => {
          if (!isSendKey(event, composing.current)) return
          event.preventDefault()
          submit()
        }} /></label>
      {tooLong && <p role="alert">質問は8,000文字かつ32KiB以内で入力してください。</p>}
      <button type="submit" disabled={!canSend || !question || tooLong}>{pending === 'send' ? '送信中…' : '送信'}</button>
    </form>
  </div>
}
