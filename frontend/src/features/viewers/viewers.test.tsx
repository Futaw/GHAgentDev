import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ViewerPage } from './ViewerPage'
import { sanitizeViewerHtml } from './viewerSanitizer'
import type { Viewer } from './viewerTypes'

const viewer: Viewer = {
  id: 'viewer-id', repository_id: 'repository-id', title: 'Viewer title', summary: 'Summary',
  document_type: 'functional_spec', detail_level: 'standard', target_audience: 'engineer',
  theme_slug: 'technical-light', density: 'comfortable', commit_sha: 'a'.repeat(40),
  freshness: 'current', latest_commit_sha: 'a'.repeat(40), last_synced_at: null, repository_status: 'ready',
  content_revision: 1, created_at: '2026-10-25T00:00:00Z', updated_at: '2026-10-25T00:00:00Z',
  content_json: {
    title: 'Viewer title', summary: 'Summary', limitations: [],
    sections: [{ id: 'overview', heading: 'Overview', summary: null, blocks: [] }],
    source_references: [{ id: 'source-main', path: 'src/main.ts', start_line: 2, end_line: 4, description: 'Main source' }],
  },
  sanitized_html: '<article class="viewer-document"><section id="overview"><h2>Overview</h2><button type="button" data-source-reference-id="source-main">Main source</button><script>window.pwned=true</script></section></article>',
  renderer_version: 'viewer-html-v1',
  repository: { id: 'repository-id', full_name: 'example/repo', github_url: 'https://github.com/example/repo', default_branch: 'main' },
}

function json(value: unknown) { return Response.json(value) }

function renderPage() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
  return render(<QueryClientProvider client={client}><MemoryRouter initialEntries={['/viewers/viewer-id']}><Routes><Route path="/viewers/:viewerId" element={<ViewerPage />} /></Routes></MemoryRouter></QueryClientProvider>)
}

afterEach(() => { cleanup(); vi.restoreAllMocks() })

describe('Viewer', () => {
  it('removes active content in the browser sanitizer', () => {
    const result = sanitizeViewerHtml('<img src=x onerror=alert(1)><script>alert(1)</script><p onclick="x">safe</p>')
    expect(result).toBe('<p>safe</p>')
  })

  it('renders sanitized HTML and resolves source clicks from structured data', async () => {
    const user = userEvent.setup()
    vi.spyOn(HTMLDialogElement.prototype, 'showModal').mockImplementation(function (this: HTMLDialogElement) { this.open = true })
    vi.spyOn(HTMLDialogElement.prototype, 'close').mockImplementation(function (this: HTMLDialogElement) { this.open = false })
    const request = vi.spyOn(globalThis, 'fetch').mockImplementation(async path => {
      if (String(path).includes('/sources/')) return json({
        path: 'src/main.ts', commit_sha: viewer.commit_sha, reference_start_line: 2,
        reference_end_line: 4, page: 0, page_count: 1,
        lines: [{ number: 2, text: '<img src=x>' }], language: 'text',
        github_url: 'https://github.com/example/repo/blob/' + viewer.commit_sha + '/src/main.ts#L2-L4',
      })
      if (String(path).endsWith('/conversations')) return json({ items: [] })
      if (String(path).endsWith('/messages')) return json({ turns: [], viewer_revision: 1, commit_sha: viewer.commit_sha })
      return json(viewer)
    })
    renderPage()
    expect(await screen.findByRole('heading', { name: 'Viewer title' })).toBeInTheDocument()
    expect(document.querySelector('script')).toBeNull()
    const trigger = screen.getByRole('button', { name: 'Main source' })
    trigger.focus()
    await user.keyboard('{Enter}')
    expect(await screen.findByText('<img src=x>')).toBeInTheDocument()
    expect(document.querySelector('dialog img')).toBeNull()
    expect(screen.getByRole('dialog')).toHaveAccessibleName('src/main.ts')
    expect(request).toHaveBeenCalledWith(
      '/api/viewers/viewer-id/sources/source-main?page=0&expected_viewer_revision=1',
      expect.objectContaining({ cache: 'no-store', signal: expect.any(AbortSignal) }),
    )
    await user.click(screen.getByRole('button', { name: '閉じる' }))
    await waitFor(() => expect(trigger).toHaveFocus())
  })

  it('changes appearance without regenerating', async () => {
    const user = userEvent.setup()
    let result = viewer
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockImplementation(async (path, init) => {
      if (String(path).endsWith('/conversations')) return json({ items: [] })
      if (String(path).endsWith('/messages')) return json({ turns: [], viewer_revision: 1 })
      if (init?.method === 'PATCH') result = { ...viewer, theme_slug: 'editorial', density: 'compact' }
      return json(result)
    })
    renderPage()
    await screen.findByRole('heading', { name: 'Viewer title' })
    await user.click(screen.getByRole('button', { name: '表示設定' }))
    await user.selectOptions(screen.getByLabelText('Theme'), 'editorial')
    await user.selectOptions(screen.getByLabelText('Density'), 'compact')
    await user.click(screen.getByRole('button', { name: '保存' }))
    expect(fetchMock).toHaveBeenCalledWith('/api/viewers/viewer-id/appearance', expect.objectContaining({ method: 'PATCH' }))
    expect(fetchMock.mock.calls.some(([url]) => String(url).includes('regenerate'))).toBe(false)
  })
})

it('keeps the existing Viewer and displays a regeneration safety failure', async () => {
  const user = userEvent.setup()
  const fetchMock = vi.spyOn(globalThis, 'fetch').mockImplementation(async (path, init) => {
    if (init?.method === 'POST') return Response.json({ code: 'CODEX_SANDBOX_UNSUPPORTED', detail: '安全な説明', trace_id: 'regenerate-trace' }, { status: 503 })
    if (String(path).endsWith('/conversations')) return json({ items: [] })
    if (String(path).endsWith('/messages')) return json({ turns: [], viewer_revision: 1 })
    return json(viewer)
  })
  renderPage()
  await screen.findByRole('heading', { name: 'Viewer title' })
  await user.click(screen.getByRole('button', { name: '再生成' }))
  expect(await screen.findByText('regenerate-trace')).toBeInTheDocument()
  expect(screen.getByRole('heading', { name: 'Viewer title' })).toBeInTheDocument()
  expect(fetchMock.mock.calls.filter(([, init]) => init?.method === 'POST')).toHaveLength(1)
})

it('aborts a previous source request and ignores its late response', async () => {
  const user = userEvent.setup()
  const other = { id: 'source-other', path: 'other.py', start_line: 1, end_line: 1, description: 'Other source' }
  const fixture = {
    ...viewer,
    content_json: { ...viewer.content_json, source_references: [...viewer.content_json.source_references, other] },
    sanitized_html: viewer.sanitized_html + '<button type="button" data-source-reference-id="source-other">Other source</button>',
  }
  let priorSignal: AbortSignal | null | undefined
  let resolvePrior!: (response: Response) => void
  const prior = new Promise<Response>(resolve => { resolvePrior = resolve })
  vi.spyOn(globalThis, 'fetch').mockImplementation(async (path, init) => {
    const url = String(path)
    if (url.includes('/sources/source-main')) {
      priorSignal = init?.signal
      return prior
    }
    if (url.includes('/sources/source-other')) return json({
      path: other.path, commit_sha: viewer.commit_sha, reference_start_line: 1, reference_end_line: 1,
      page: 0, page_count: 1, lines: [{ number: 1, text: '新しい選択' }], language: 'text',
      github_url: 'https://github.com/example/repo/blob/' + viewer.commit_sha + '/other.py#L1',
    })
    if (url.endsWith('/conversations')) return json({ items: [] })
    if (url.endsWith('/messages')) return json({ turns: [], viewer_revision: 1 })
    return json(fixture)
  })
  renderPage()
  await user.click(await screen.findByRole('button', { name: 'Main source' }))
  await waitFor(() => expect(priorSignal).toBeDefined())
  await user.click(screen.getByRole('button', { name: '閉じる' }))
  expect(priorSignal?.aborted).toBe(true)
  await user.click(screen.getByRole('button', { name: 'Other source' }))
  expect(await screen.findByText('新しい選択')).toBeInTheDocument()
  await act(async () => resolvePrior(json({ path: '古い応答' })))
  expect(screen.getByRole('dialog')).toHaveAccessibleName('other.py')
})

it.each([
  { freshness: 'outdated', latest_commit_sha: 'b'.repeat(40), label: '取得済みCommitと異なります' },
  { freshness: 'unknown', latest_commit_sha: null, label: 'Commitを比較できません' },
])('shows the $freshness comparison without replacing its document', async ({ freshness, latest_commit_sha, label }) => {
  const fixture = { ...viewer, freshness, latest_commit_sha }
  vi.spyOn(globalThis, 'fetch').mockImplementation(async path => {
    if (String(path).endsWith('/conversations')) return json({ items: [] })
    if (String(path).endsWith('/messages')) return json({ turns: [], viewer_revision: 1 })
    return json(fixture)
  })
  renderPage()
  expect(await screen.findByText(label)).toBeInTheDocument()
  expect(screen.getByText(fixture.latest_commit_sha ?? '不明')).toBeInTheDocument()
  expect(screen.getByText(fixture.commit_sha)).toBeInTheDocument()
  expect(screen.getByRole('heading', { name: 'Overview' })).toBeInTheDocument()
  expect(screen.getByRole('button', { name: '再生成' })).toBeEnabled()
})
