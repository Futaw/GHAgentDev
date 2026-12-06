import { useQuery } from '@tanstack/react-query'
import { useEffect, useId, useRef, useState } from 'react'
import { ApiError } from '../../lib/api'
import { readSource, sourceKey, type ReferenceSource, type SourceSelection } from './sourceApi'
import type { highlight } from './highlight'

const colors: Record<string, string> = {
  '#d73a49': 'keyword', '#6f42c1': 'function', '#032f62': 'string',
  '#005cc5': 'constant', '#6a737d': 'comment', '#e36209': 'variable',
}

function CodeLines({ source }: { source: ReferenceSource }) {
  const [result, setResult] = useState<{
    source: ReferenceSource
    tokens: Awaited<ReturnType<typeof highlight>>
  }>()
  const first = useRef<HTMLDivElement>(null)
  useEffect(() => {
    let current = true
    void import('./highlight').then(module => module.highlight(
      source.lines.map(line => line.text), source.language,
    )).then(tokens => { if (current) setResult({ source, tokens }) }).catch(() => {})
    return () => { current = false }
  }, [source])
  useEffect(() => {
    const row = first.current
    const code = row?.parentElement
    if (row && code) code.scrollTop = row.offsetTop
  }, [source])
  const tokens = result?.source === source ? result.tokens : undefined
  const firstLine = source.lines.find(line => line.number >= source.reference_start_line)?.number
  return <div className="source-code" role="region" aria-label="ソースコード" tabIndex={0}>
    {source.lines.map((line, index) => <div key={line.number}
      ref={line.number === firstLine ? first : undefined}
      className={line.number >= source.reference_start_line && line.number <= source.reference_end_line ? 'source-line cited' : 'source-line'}>
      <span className="source-line-number">{line.number}</span>
      <code>{tokens?.[index]?.map((token, i) => {
        const color = colors[token.color?.toLowerCase() ?? '']
        return <span key={i} className={color ? `source-token-${color}` : undefined}>{token.content}</span>
      }) ?? line.text}</code>
    </div>)}
  </div>
}

export function SourceCodeDialog({ selection, onClose, onViewerChanged }: {
  selection: SourceSelection
  onClose: () => void
  onViewerChanged: () => void
}) {
  const dialog = useRef<HTMLDialogElement>(null)
  const title = useId()
  const [page, setPage] = useState(0)
  const source = useQuery({
    queryKey: sourceKey(selection, page), retry: false, gcTime: 0,
    queryFn: ({ signal }) => readSource(selection, page, signal),
  })
  const callbacks = useRef({ onClose, onViewerChanged })
  useEffect(() => { callbacks.current = { onClose, onViewerChanged } }, [onClose, onViewerChanged])
  useEffect(() => {
    const element = dialog.current!
    const trigger = document.activeElement
    element.showModal()
    element.querySelector('button')?.focus()
    return () => {
      element.close()
      if (trigger instanceof HTMLElement && trigger.isConnected) trigger.focus()
    }
  }, [])
  useEffect(() => {
    if (source.error instanceof ApiError && source.error.problem.code === 'VIEWER_CHANGED') {
      callbacks.current.onViewerChanged()
    }
  }, [source.error])
  const data = source.data
  return <dialog ref={dialog} className="source-dialog" aria-labelledby={title}
    onCancel={event => { event.preventDefault(); onClose() }}
    onKeyDown={event => {
      if (event.key !== 'Tab') return
      const stops = [...event.currentTarget.querySelectorAll<HTMLElement>(
        'button:not(:disabled), a[href], [tabindex="0"]',
      )]
      const first = stops[0]
      const last = stops.at(-1)
      if (event.shiftKey && document.activeElement === first && last) {
        event.preventDefault()
        last.focus()
      } else if (!event.shiftKey && document.activeElement === last && first) {
        event.preventDefault()
        first.focus()
      }
    }}>
    <header><h2 id={title}>{data?.path ?? selection.reference.path}</h2>
      <button className="secondary" onClick={onClose}>閉じる</button></header>
    <p>{selection.reference.description}</p>
    <p>版 {selection.revision} · {selection.reference.start_line}–{selection.reference.end_line}行</p>
    {source.isPending && <p role="status">ソースを読み込んでいます…</p>}
    {source.isError && <div role="alert">
      <p>{source.error instanceof ApiError ? source.error.message : 'ソースを取得できませんでした。'}</p>
      <button className="secondary" onClick={() => void source.refetch()}>再試行</button>
      {page > 0 && <button className="secondary" onClick={() => setPage(page - 1)}>前の範囲</button>}
    </div>}
    {data && <>
      <p className="mono break-all">Commit {data.commit_sha}</p>
      {data.github_url.startsWith('https://github.com/') &&
        <a href={data.github_url} target="_blank" rel="noopener noreferrer">GitHubで開く ↗</a>}
      <CodeLines source={data} />
      {data.page_count > 1 && <nav aria-label="ソースの表示範囲" className="source-pages">
        <button className="secondary" disabled={page === 0} onClick={() => setPage(page - 1)}>前の範囲</button>
        <span>{page + 1} / {data.page_count}</span>
        <button className="secondary" disabled={page + 1 >= data.page_count} onClick={() => setPage(page + 1)}>次の範囲</button>
      </nav>}
    </>}
  </dialog>
}
