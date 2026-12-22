import { Link } from 'react-router-dom'
import { freshnessLabel, type ViewerSummary } from './viewerTypes'

export function ViewerFreshnessNotice({ viewer }: { viewer: ViewerSummary }) {
  const syncing = ['pending', 'cloning', 'syncing'].includes(viewer.repository_status)
  const failed = viewer.repository_status === 'failed'
  if (viewer.freshness === 'current' && !syncing && !failed) return null

  return <aside className="viewer-freshness freshness-warning" role="status">
    <strong>{freshnessLabel(viewer.freshness)}</strong>
    {syncing && <p>Repositoryを同期中です。最後に取得できたCommitで比較しています。</p>}
    {failed && <p>Repositoryの取得に失敗しました。最後に取得できたCommitで比較しています。</p>}
    <dl>
      <div><dt>Viewer生成元</dt><dd className="mono break-all">{viewer.commit_sha}</dd></div>
      <div><dt>最後に取得したCommit</dt><dd className="mono break-all">{viewer.latest_commit_sha ?? '不明'}</dd></div>
    </dl>
    <p><Link to={`/repositories/${viewer.repository_id}`}>Repository Dashboard</Link>で同期状況を確認できます。Viewerを更新するには「再生成」を使用してください。</p>
  </aside>
}
