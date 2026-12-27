import { EventSequence } from '../../lib/eventSequence'
import { GenerationError } from './GenerationError'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect, useRef, useState } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import { cancelGenerationJob, getGenerationJob, retryGenerationJob } from '../viewers/viewerApi'

const phases = ['preparing_repository', 'starting_thread', 'analyzing_repository', 'validating_document', 'rendering_html', 'sanitizing_html', 'saving_viewer', 'completed']
const labels: Record<string, string> = {
  queued: '実行待ち', preparing_repository: 'Repositoryを確認', starting_thread: '安全な調査環境を開始',
  analyzing_repository: 'Repositoryを調査', validating_document: '文書と参照を検証',
  rendering_html: 'HTMLを生成', sanitizing_html: 'HTMLをサニタイズ', saving_viewer: 'Viewerを保存', completed: '完了',
}
const titles: Record<string, string> = {
  completed: 'Viewerの生成が完了しました',
  failed: 'Viewerの生成に失敗しました',
  cancelled: 'Viewerの生成を中止しました',
}

export function GenerationJobPage() {
  const { jobId = '' } = useParams()
  return <GenerationJobContent key={jobId} jobId={jobId} />
}

function GenerationJobContent({ jobId }: { jobId: string }) {
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const [connection, setConnection] = useState<'connecting' | 'connected' | 'reconnecting' | 'polling'>('connecting')
  const [paths, setPaths] = useState<string[]>([])
  const key = useRef(crypto.randomUUID())
  const job = useQuery({
    queryKey: ['generation-jobs', jobId], queryFn: ({ signal }) => getGenerationJob(jobId, signal), retry: 2, retryDelay: attempt => Math.min(1000 * 2 ** attempt, 5000),
    refetchIntervalInBackground: true,
    refetchInterval: (query) => query.state.data && ['queued', 'running'].includes(query.state.data.status) ? 5_000 : false,
  })
  const cancel = useMutation({ mutationFn: () => cancelGenerationJob(jobId), onSuccess: async value => {
    const queryKey = ['generation-jobs', jobId]
    await queryClient.cancelQueries({ queryKey, exact: true })
    queryClient.setQueryData(queryKey, (previous: typeof value | undefined) =>
      previous && ['completed', 'failed', 'cancelled'].includes(previous.status) ? previous : value)
    void queryClient.invalidateQueries({ queryKey, exact: true })
  } })
  const retry = useMutation({ retry: false, mutationFn: () => retryGenerationJob(jobId, key.current), onSuccess: (value) => navigate(`/jobs/${value.id}`) })
  const navigateOnCompletion = useRef(false)
  const jobStatus = job.data?.status
  const eventsUrl = job.data?.events_url

  useEffect(() => {
    if (jobStatus === 'completed') {
      void queryClient.invalidateQueries({ queryKey: ['repositories'] })
      void queryClient.invalidateQueries({ queryKey: ['viewers'] })
      if (navigateOnCompletion.current && job.data?.viewer_id) navigate(`/viewers/${job.data.viewer_id}`)
    }
  }, [jobStatus, job.data?.viewer_id, navigate, queryClient])

  const isRunning = jobStatus === 'queued' || jobStatus === 'running'
  useEffect(() => {
    if (!isRunning || !eventsUrl) return
    const source = new EventSource(`${eventsUrl}?after=0`)
    const sequence = new EventSequence()
    let closed = false
    let timer: number | undefined
    let watchdog: number | undefined
    const refresh = () => void queryClient.invalidateQueries({ queryKey: ['generation-jobs', jobId] })
    const reset = () => {
      if (closed) return
      closed = true; window.clearTimeout(timer); window.clearTimeout(watchdog); source.close(); setPaths([]); setConnection('polling'); refresh()
    }
    const watch = () => {
      window.clearTimeout(watchdog)
      if (!closed) watchdog = window.setTimeout(reset, 75000)
    }
    watch()
    source.addEventListener('heartbeat', watch)
    source.onopen = () => { if (!closed) { watch(); window.clearTimeout(timer); timer = undefined; setConnection('connected') } }
    source.onerror = () => {
      if (closed) return
      setConnection('reconnecting')
      if (source.readyState === EventSource.CLOSED) reset()
      else if (timer === undefined) timer = window.setTimeout(reset, 2000)
    }
    const receive = (raw: Event) => {
      if (closed) return
      watch()
      try {
        const data = sequence.accept(raw as MessageEvent<string>, 'job_id', jobId)
        if (!data) return
        if (raw.type === 'job.sources.validated') {
          if (!Array.isArray(data.paths) || !data.paths.every((path: unknown) => typeof path === 'string')) throw new Error('invalid paths')
          setPaths(data.paths)
        } else if (['job.completed', 'job.failed', 'job.cancelled'].includes(raw.type)) {
          if (raw.type === 'job.completed') navigateOnCompletion.current = true
          reset()
        } else refresh()
      } catch { reset() }
    }
    for (const name of ['job.started', 'job.phase.changed', 'job.sources.validated', 'job.completed', 'job.failed', 'job.cancelled', 'stream.reset']) source.addEventListener(name, receive)
    return () => { closed = true; window.clearTimeout(timer); window.clearTimeout(watchdog); source.close() }
  }, [isRunning, eventsUrl, jobId, queryClient])

  if (job.isPending) return <main className="page-shell"><div className="panel">Jobを読み込んでいます…</div></main>
  if (!job.data) return <main className="page-shell"><div className="error-card">Jobを取得できませんでした。<button onClick={() => void job.refetch()}>再試行</button></div></main>
  const value = job.data
  const index = phases.indexOf(value.current_phase)
  return <main className="page-shell narrow-page">
    <span className="eyebrow">GENERATION JOB</span><h1>{titles[value.status] ?? 'Viewerを生成中'}</h1>
    <section className="panel generation-panel" aria-live="polite" aria-busy={['queued', 'running'].includes(value.status)}>
      <div className={`job-status job-status-${value.status}`}>{value.status}</div>
      {['queued', 'running'].includes(value.status) && <p className="muted">SSE: {connection === 'connected' ? '接続中' : connection === 'polling' ? 'RESTで状態復元中' : '再接続中'}。RESTでも5秒ごとに状態を確認しています。</p>}
      {job.isError && <p role="alert">状態を取得できませんでした。<button onClick={() => void job.refetch()}>状態を再取得</button></p>}
      <ol className="phase-list">{phases.map((phase, phaseIndex) => <li key={phase} className={phaseIndex < index ? 'done' : phaseIndex === index ? 'active' : ''}>{labels[phase]}</li>)}</ol>
      {paths.length > 0 && <div><h2>検証済みソース</h2><ul>{paths.map((path) => <li className="mono" key={path}>{path}</li>)}</ul></div>}
      {value.error && <GenerationError failure={value.error} />}
      {retry.isError && <GenerationError error={retry.error} />}
      <div className="form-actions">
        {['queued', 'running'].includes(value.status) && <button className="stop" disabled={cancel.isPending} onClick={() => cancel.mutate()}>中止</button>}
        {['failed', 'cancelled'].includes(value.status) && value.error?.retryable !== false && <button className="primary" disabled={retry.isPending} onClick={() => retry.mutate()}>同じ条件で再試行</button>}
        {value.viewer_id && <Link className="primary button" to={`/viewers/${value.viewer_id}`}>Viewerを開く</Link>}
      </div>
    </section>
  </main>
}
