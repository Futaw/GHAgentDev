import { api } from '../../lib/api'
import type { SourceReference } from '../viewers/viewerTypes'

export type Conversation = {
  id: string
  viewer_revision: number
  commit_sha: string
  read_only: boolean
}

type Message = {
  id: string
  content: string
  source_references: SourceReference[]
  limitations: string[]
}

export type ViewerTurn = {
  id: string
  conversation_id: string
  turn_number: number
  status: 'queued' | 'running' | 'completed' | 'failed' | 'cancelled'
  current_phase: string
  created_at: string
  cancel_requested_at: string | null
  user_message: Message
  assistant_message: Message | null
  history_truncated_pairs: number
  error: { code: string; detail: string; retryable: boolean; trace_id: string } | null
}

type History = {
  viewer_revision: number
  commit_sha: string
  conversation: Conversation | null
  turns: ViewerTurn[]
  active_turn: ViewerTurn | null
  next_before_turn_number: number | null
}
type Conversations = { items: Conversation[]; next_before_revision: number | null }

export const isActive = (turn: ViewerTurn | null | undefined) =>
  turn?.status === 'queued' || turn?.status === 'running'

export function getConversations(viewerId: string, before: number | null, signal: AbortSignal) {
  return api<Conversations>(`/api/viewers/${viewerId}/conversations${before ? `?before_revision=${before}` : ''}`, { signal })
}

export function getMessages(viewerId: string, conversation: string, before: number | null, signal: AbortSignal) {
  const query = new URLSearchParams()
  if (conversation !== 'current') query.set('conversation_id', conversation)
  if (before !== null) query.set('before_turn_number', String(before))
  return api<History>(`/api/viewers/${viewerId}/messages${query.size ? `?${query}` : ''}`, { signal })
}

export const getTurn = (id: string, signal: AbortSignal) =>
  api<ViewerTurn>(`/api/viewer-turns/${id}`, { cache: 'no-store', signal: AbortSignal.any([signal, AbortSignal.timeout(10000)]) })

export const sendQuestion = (viewerId: string, revision: number, content: string, key: string) =>
  api<ViewerTurn>(`/api/viewers/${viewerId}/messages`, {
    method: 'POST',
    headers: { 'Idempotency-Key': key },
    body: JSON.stringify({ expected_viewer_revision: revision, content }),
  })

export const cancelTurn = (id: string) =>
  api<ViewerTurn>(`/api/viewer-turns/${id}/cancel`, { method: 'POST' })

export const retryTurn = (id: string, key: string) =>
  api<ViewerTurn>(`/api/viewer-turns/${id}/retry`, {
    method: 'POST',
    headers: { 'Idempotency-Key': key },
  })
