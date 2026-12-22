import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, render, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { afterEach, expect, it, vi } from 'vitest'
import { GenerationJobPage } from './GenerationJobPage'

class Stream {
  static last: Stream
  listeners = new Map<string, (event: Event) => void>()
  onopen = null
  onerror = null
  close = vi.fn()
  constructor() { Stream.last = this }
  addEventListener(name: string, receive: (event: Event) => void) { this.listeners.set(name, receive) }
  emit(name: string, data: object) { this.listeners.get(name)?.(new MessageEvent(name, { data: JSON.stringify({ job_id: 'job', ...data }) })) }
}
afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals() })

it('restores a completed Job from REST after an SSE gap and ignores an old event', async () => {
  vi.stubGlobal('EventSource', Stream)
  const running = { id: 'job', status: 'running', current_phase: 'analyzing_repository', events_url: '/api/generation-jobs/job/events', viewer_id: null }
  let complete = false
  vi.spyOn(globalThis, 'fetch').mockImplementation(async () => Response.json(complete ? { ...running, status: 'completed', current_phase: 'completed', viewer_id: 'saved-viewer' } : running))
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={client}><MemoryRouter initialEntries={['/jobs/job']}><Routes><Route path="/jobs/:jobId" element={<GenerationJobPage />} /></Routes></MemoryRouter></QueryClientProvider>)
  await screen.findByText('Viewerを生成中')
  const stream = Stream.last
  complete = true
  act(() => stream.emit('job.sources.validated', { sequence: 2, paths: ['untrusted-old-path'] }))
  expect(await screen.findByText('Viewerの生成が完了しました')).toBeInTheDocument()
  expect(screen.getByRole('link', { name: 'Viewerを開く' })).toHaveAttribute('href', '/viewers/saved-viewer')
  expect(stream.close).toHaveBeenCalled()
  act(() => stream.emit('job.sources.validated', { sequence: 1, paths: ['late-path'] }))
  expect(screen.queryByText('late-path')).not.toBeInTheDocument()
  expect(screen.queryByText('untrusted-old-path')).not.toBeInTheDocument()
})
