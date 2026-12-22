const sessionKey = 'repospec.chat.session'
const pendingKey = 'repospec.chat.pending'

function read(key: string) {
  try { return sessionStorage.getItem(key) } catch { return null }
}
function write(key: string, value: string | null) {
  try {
    if (value === null) sessionStorage.removeItem(key)
    else sessionStorage.setItem(key, value)
  } catch { /* Chat remains usable when browser storage is disabled. */ }
}
export const readSession = () => read(sessionKey)
export const saveSession = (id: string | null) => write(sessionKey, id)
export const readPending = () => read(pendingKey)
export const savePending = (key: string | null) => write(pendingKey, key)
export function clearChatStorage() {
  saveSession(null)
  savePending(null)
}
