import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect, useState } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import { ApiError } from '../../lib/api'
import { deleteRepository, getRepository, syncRepository } from './repositoryApi'
import { RepositoryDeleteDialog } from './RepositoryDeleteDialog'
import { RepositoryStatusBadge } from './RepositoryStatusBadge'
import { isRepositoryProcessing } from './repositoryTypes'
import { listViewers } from '../viewers/viewerApi'
import { freshnessLabel } from '../viewers/viewerTypes'

const displayDate = (value: string | null) => value
  ? new Intl.DateTimeFormat('ja-JP', { dateStyle: 'long', timeStyle: 'medium' }).format(new Date(value))
  : 'まだ成功していません'

export function RepositoryDetailPage() {
  const { repositoryId = '' } = useParams()
  const [deleteOpen, setDeleteOpen] = useState(false)
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const repository = useQuery({
    queryKey: ['repositories', repositoryId],
    queryFn: () => getRepository(repositoryId),
    retry: false,
    refetchOnMount: 'always',
    refetchOnWindowFocus: 'always',
    refetchInterval: (query) => query.state.data && isRepositoryProcessing(query.state.data) ? 2_000 : false,
  })
  const sync = useMutation({
    mutationFn: () => syncRepository(repositoryId),
    onSuccess: (updated) => {
      queryClient.setQueryData(['repositories', repositoryId], updated)
      void queryClient.invalidateQueries({ queryKey: ['repositories'] })
    },
    onError: (error) => {
      if (error instanceof ApiError && error.problem.code === 'REPOSITORY_BUSY') void repository.refetch()
    },
  })
  const viewers = useQuery({
    queryKey: ['repositories', repositoryId, 'viewers'],
    queryFn: () => listViewers(repositoryId),
    enabled: (repository.data?.viewer_count ?? 0) > 0,
    refetchOnMount: 'always',
    refetchOnWindowFocus: 'always',
    retry: false,
  })
  const repositoryStatus = repository.data?.status
  const repositoryCommit = repository.data?.latest_commit_sha
  const lastSyncedAt = repository.data?.last_synced_at
  useEffect(() => {
    if (!repositoryStatus) return
    void queryClient.invalidateQueries({ queryKey: ['repositories'], exact: true })
    void queryClient.invalidateQueries({ queryKey: ['repositories', repositoryId, 'viewers'] })
    void queryClient.invalidateQueries({ queryKey: ['viewers'] })
  }, [repositoryStatus, repositoryCommit, lastSyncedAt, repositoryId, queryClient])
  const remove = useMutation({
    mutationFn: () => deleteRepository(repositoryId),
    onSuccess: () => {
      queryClient.removeQueries({ queryKey: ['repositories', repositoryId] })
      void queryClient.invalidateQueries({ queryKey: ['repositories'] })
      navigate('/repositories')
    },
  })

  if (repository.isPending) return <main className="page-shell"><div className="panel muted">Repositoryを読み込んでいます…</div></main>
  if (repository.isError) {
    const notFound = repository.error instanceof ApiError && repository.error.problem.code === 'REPOSITORY_NOT_FOUND'
    return <main className="page-shell"><div className="error-card" role="alert"><h1>{notFound ? 'Repositoryが見つかりません' : 'Repositoryを取得できませんでした'}</h1>{notFound ? <Link to="/repositories">一覧へ戻る</Link> : <button onClick={() => void repository.refetch()}>再試行</button>}</div></main>
  }
  const item = repository.data
  const processing = isRepositoryProcessing(item)
  const deleteDisabled = processing || item.viewer_count > 0
  const deleteDisabledReason = processing
    ? 'Cloneまたは同期の完了後に削除できます。'
    : item.viewer_count > 0
      ? '関連するViewerを先に削除してください。'
      : null

  return (
    <main className="page-shell">
      <Link className="back-link" to="/repositories">← Repository一覧</Link>
      <div className="page-heading repository-title"><div><span className="eyebrow">REPOSITORY DASHBOARD</span><h1>{item.full_name}</h1><a href={item.github_url} target="_blank" rel="noreferrer">GitHubで開く ↗</a></div><RepositoryStatusBadge status={item.status} /></div>
      <section className="status-panel" aria-live="polite" aria-busy={processing}>
        <div><h2>{processing ? 'Repositoryを準備しています' : item.status === 'failed' ? '処理に失敗しました' : 'Repositoryは利用可能です'}</h2><p className="muted">{processing ? '完了するまでこの画面を自動更新します。' : item.last_error?.message ?? 'Viewer生成の準備ができています。'}</p></div>
        <button className="primary" onClick={() => sync.mutate()} disabled={processing || sync.isPending}>{item.status === 'failed' ? '再試行' : '最新コードを取得'}</button>
      </section>
      {sync.isError && !(sync.error instanceof ApiError && sync.error.problem.code === 'REPOSITORY_BUSY') && <div className="error-card" role="alert"><p>同期を開始できませんでした。もう一度お試しください。</p></div>}
      <section className="detail-grid">
        <div className="panel"><h2>Repository情報</h2><dl className="detail-list"><div><dt>Default Branch</dt><dd>{item.default_branch ?? '確認中'}</dd></div><div><dt>最後に取得したCommit</dt><dd className="mono break-all">{item.latest_commit_sha ?? '確認中'}</dd></div><div><dt>最終同期日時</dt><dd>{displayDate(item.last_synced_at)}</dd></div><div><dt>登録日時</dt><dd>{displayDate(item.created_at)}</dd></div></dl></div>
        <div className="panel">
          <div className="panel-heading"><h2>Viewers</h2>{item.status === 'ready' ? <Link className="secondary button" to={`/repositories/${item.id}/viewers/new`}>Viewerを作成</Link> : <button className="secondary" disabled>Viewerを作成</button>}</div>
          {item.viewer_count === 0 ? <div className="viewer-placeholder"><p>Viewerはまだありません</p><small>Repositoryのソースを調査してViewerを生成できます。</small></div>
            : viewers.isError ? <div role="alert"><p>Viewer一覧を取得できませんでした。</p><button onClick={() => void viewers.refetch()}>再試行</button></div>
            : viewers.isPending ? <p>Viewer一覧を読み込んでいます…</p>
            : <ul className="viewer-list">{viewers.data.items.map((viewer) => <li key={viewer.id}>
              <Link to={`/viewers/${viewer.id}`}>
                <strong>{viewer.title}</strong><span>{viewer.summary}</span>
                <small>{viewer.document_type}</small>
                <small className="mono break-all">生成元: {viewer.commit_sha}</small>
                <small className="mono break-all">取得済み: {viewer.latest_commit_sha ?? '不明'}</small>
                <small>最終同期: {displayDate(viewer.last_synced_at)}</small>
                <strong className={viewer.freshness === 'current' ? 'freshness-current' : 'freshness-warning'}>{freshnessLabel(viewer.freshness)}</strong>
              </Link>
            </li>)}</ul>}
        </div>
      </section>
      <section className="danger-zone">
        <div><h2>Repositoryを削除</h2><p>RepoSpec Viewerの登録情報とローカルWorkspaceを削除します。GitHub上のRepositoryは変更しません。</p>{deleteDisabledReason && <small>{deleteDisabledReason}</small>}</div>
        <button className="danger-outline" disabled={deleteDisabled} onClick={() => {
          remove.reset()
          setDeleteOpen(true)
        }}>Repositoryを削除</button>
      </section>
      <RepositoryDeleteDialog
        fullName={item.full_name}
        isOpen={deleteOpen}
        isPending={remove.isPending}
        error={remove.error}
        onCancel={() => {
          if (!remove.isPending) {
            remove.reset()
            setDeleteOpen(false)
          }
        }}
        onConfirm={() => remove.mutate()}
      />
    </main>
  )
}
