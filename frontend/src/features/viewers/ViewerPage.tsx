import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { MouseEvent, useId, useMemo, useState, useSyncExternalStore } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import { deleteViewer, getViewer, regenerateViewer, updateViewerAppearance } from './viewerApi'
import { ViewerAppearanceDialog } from './ViewerAppearanceDialog'
import { ViewerDeleteDialog } from './ViewerDeleteDialog'
import { ViewerFreshnessNotice } from './ViewerFreshness'
import { GenerationError } from '../generation/GenerationError'
import { sanitizeViewerHtml } from './viewerSanitizer'
import { QuestionPane } from '../conversations/QuestionPane'
import { SourceCodeDialog } from '../sources/SourceCodeDialog'
import { sourceKey, type SourceSelection } from '../sources/sourceApi'

const wideViewer = '(min-width: 1280px)'

function subscribeWidth(notify: () => void) {
  const media = window.matchMedia?.(wideViewer)
  media?.addEventListener('change', notify)
  return () => media?.removeEventListener('change', notify)
}

function isWideViewer() {
  return window.matchMedia?.(wideViewer).matches ?? false
}

export function ViewerPage() {
  const { viewerId = '' } = useParams()
  return <ViewerContent key={viewerId} viewerId={viewerId} />
}

function ViewerContent({ viewerId }: { viewerId: string }) {
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const [appearanceOpen, setAppearanceOpen] = useState(false)
  const [deleteOpen, setDeleteOpen] = useState(false)
  const [source, setSource] = useState<SourceSelection | null>(null)
  const [questions, setQuestions] = useState(false)
  const [collapsed, setCollapsed] = useState(false)
  const tabs = useId()
  const wide = useSyncExternalStore(subscribeWidth, isWideViewer)
  const viewer = useQuery({ queryKey: ['viewers', viewerId], queryFn: () => getViewer(viewerId), retry: false, refetchOnMount: 'always', refetchOnWindowFocus: 'always', refetchInterval: query => ['pending', 'cloning', 'syncing'].includes(query.state.data?.repository_status ?? '') ? 2_000 : false })
  const regenerate = useMutation({ retry: false, mutationFn: () => regenerateViewer(viewerId, crypto.randomUUID()), onSuccess: (job) => navigate(`/jobs/${job.id}`) })
  const appearance = useMutation({ mutationFn: (value: { theme_slug: string; density: string }) => updateViewerAppearance(viewerId, value), onSuccess: () => { setAppearanceOpen(false); void queryClient.invalidateQueries({ queryKey: ['viewers', viewerId] }) } })
  const remove = useMutation({ mutationFn: () => deleteViewer(viewerId), onSuccess: () => { queryClient.removeQueries({ predicate: query => {
    const [kind, id] = query.queryKey
    return ((kind === 'viewerMessages' || kind === 'viewerConversations') && id === viewerId) ||
      (kind === 'viewerTurns' && query.meta?.viewerId === viewerId)
  } }); void queryClient.invalidateQueries({ queryKey: ['repositories'] }); if (viewer.data) navigate(`/repositories/${viewer.data.repository_id}`) } })
  const html = useMemo(() => ({ __html: sanitizeViewerHtml(viewer.data?.sanitized_html ?? '') }), [viewer.data?.sanitized_html])
  if (viewer.isPending) return <main className="page-shell"><div className="panel">Viewerを読み込んでいます…</div></main>
  if (!viewer.data) return <main className="page-shell"><div className="error-card">Viewerを取得できませんでした。<button onClick={() => void viewer.refetch()}>再試行</button></div></main>
  const value = viewer.data
  const onDocumentClick = (event: MouseEvent<HTMLDivElement>) => {
    const target = (event.target as HTMLElement).closest<HTMLElement>('[data-source-reference-id]')
    if (!target) return
    const found = value.content_json.source_references.find((item) => item.id === target.dataset.sourceReferenceId)
    if (found) setSource({ viewerId, revision: value.content_revision, reference: found })
  }
  const commitUrl = `${value.repository.github_url}/tree/${value.commit_sha}`
  return <main className={`viewer-page viewer-theme-${value.theme_slug} viewer-density-${value.density}`}>
    <header className="viewer-header"><div><Link to={`/repositories/${value.repository_id}`}>← {value.repository.full_name}</Link><h1>{value.title}</h1><p>{value.summary}</p></div>
      <div className="viewer-actions"><button className="secondary" onClick={() => setAppearanceOpen(true)}>表示設定</button><button className="secondary" disabled={regenerate.isPending} onClick={() => regenerate.mutate()}>再生成</button><button className="danger-outline" onClick={() => setDeleteOpen(true)}>削除</button></div>
      <dl className="viewer-metadata"><div><dt>Branch</dt><dd>{value.repository.default_branch ?? '—'}</dd></div><div><dt>Commit</dt><dd><a className="mono" href={commitUrl} target="_blank" rel="noopener noreferrer">{value.commit_sha.slice(0, 12)} ↗</a></dd></div><div><dt>Type / Detail</dt><dd>{value.document_type} / {value.detail_level}</dd></div><div><dt>Audience</dt><dd>{value.target_audience}</dd></div><div><dt>Theme / Density</dt><dd>{value.theme_slug} / {value.density}</dd></div><div><dt>Updated</dt><dd>{new Date(value.updated_at).toLocaleString()}</dd></div></dl>
    </header>
    <ViewerFreshnessNotice viewer={value} />
    {regenerate.isError && <GenerationError error={regenerate.error} />}
    {!wide && <div className="viewer-mobile-tabs" role="tablist" aria-label="Viewer">
      {[false, true].map(question => <button type="button" className="secondary" key={String(question)}
        role="tab" id={tabs + (question ? '-qa-tab' : '-doc-tab')}
        aria-selected={question === questions} aria-controls={tabs + (question ? '-qa' : '-doc')}
        tabIndex={question === questions ? 0 : -1} onClick={() => setQuestions(question)}
        onKeyDown={event => {
          if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return
          event.preventDefault()
          const next = event.key === 'Home' ? false : event.key === 'End' ? true : !question
          setQuestions(next)
          document.getElementById(tabs + (next ? '-qa-tab' : '-doc-tab'))?.focus()
        }}>{question ? '質問' : '文書'}</button>)}
    </div>}
    <div className={`viewer-shell ${questions ? 'viewer-tab-qa' : 'viewer-tab-doc'} ${collapsed ? 'viewer-qa-collapsed' : ''}`}>
      <section className="viewer-doc-layout" id={tabs + '-doc'}
        role={wide ? undefined : 'tabpanel'} aria-labelledby={wide ? undefined : tabs + '-doc-tab'}>
        <details className="viewer-toc" open={wide}><summary>目次</summary><nav aria-label="目次"><ol>{value.content_json.sections.map((section) => <li key={section.id}><a href={`#${section.id}`}>{section.heading}</a></li>)}</ol></nav></details>
        <div className="viewer-document-container" onClick={onDocumentClick} dangerouslySetInnerHTML={html} />
      </section>
      <section className="viewer-questions" id={tabs + '-qa'} aria-label={wide ? '質問' : undefined}
        role={wide ? undefined : 'tabpanel'} aria-labelledby={wide ? undefined : tabs + '-qa-tab'}>
        <header><h2>質問</h2><button type="button" className="secondary qa-collapse"
          aria-expanded={!collapsed} aria-controls={tabs + '-pane'}
          onClick={() => setCollapsed(!collapsed)}>{collapsed ? '質問を表示' : '折りたたむ'}</button></header>
        <div className="viewer-qa-content" id={tabs + '-pane'}><QuestionPane viewer={value} openSource={setSource} /></div>
      </section>
    </div>
    {source && (source.messageId || source.revision === value.content_revision) &&
      <SourceCodeDialog key={JSON.stringify(sourceKey(source, 0))} selection={source}
        onClose={() => setSource(null)} onViewerChanged={() => { setSource(null); void viewer.refetch() }} />}
    <ViewerAppearanceDialog isOpen={appearanceOpen} theme={value.theme_slug} density={value.density} pending={appearance.isPending} onClose={() => setAppearanceOpen(false)} onSave={(theme_slug, density) => appearance.mutate({ theme_slug, density })} />
    <ViewerDeleteDialog isOpen={deleteOpen} pending={remove.isPending} title={value.title} onCancel={() => setDeleteOpen(false)} onConfirm={() => remove.mutate()} />
  </main>
}
