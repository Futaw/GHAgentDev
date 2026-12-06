import { api } from '../../lib/api'
import type { SourceReference } from '../viewers/viewerTypes'

export type SourceSelection = {
  viewerId: string
  revision: number
  reference: SourceReference
  messageId?: string
}

export type ReferenceSource = {
  reference_id: string
  commit_sha: string
  path: string
  reference_start_line: number
  reference_end_line: number
  page: number
  page_count: number
  lines: { number: number; text: string }[]
  language: string
  github_url: string
}

export function sourceKey(source: SourceSelection, page: number) {
  const id = source.reference.id
  return source.messageId
    ? ['referenceSource', 'message', source.messageId, id, page]
    : ['referenceSource', 'viewer', source.viewerId, source.revision, id, page]
}

export function readSource(source: SourceSelection, page: number, signal: AbortSignal) {
  const origin = source.messageId
    ? `messages/${encodeURIComponent(source.messageId)}`
    : `viewers/${encodeURIComponent(source.viewerId)}`
  const query = new URLSearchParams({ page: String(page) })
  if (!source.messageId) query.set('expected_viewer_revision', String(source.revision))
  return api<ReferenceSource>(
    `/api/${origin}/sources/${encodeURIComponent(source.reference.id)}?${query}`,
    { signal, cache: 'no-store' },
  )
}
