/* Run against the disposable instance started by backend.scripts.verify_phase3_browser. */
const assert = require('node:assert/strict')
const { chromium } = require(process.env.P305_PLAYWRIGHT_CORE || 'playwright-core')

const viewerId = '10000000-0000-4000-8000-000000000002'
const base = 'http://127.0.0.1:8175'
const disabled = process.argv[2] === '--disabled'
const resumeJob = disabled ? undefined : process.argv[2]
if (resumeJob && !/^[0-9a-f-]{36}$/.test(resumeJob)) throw new Error('expected a fixture job UUID')
const question = '非機密fixtureの読み取り検証です。/bin/cat values.py を login=false で実行し、定数の値を半角数字で説明してください。values.py の1行目を相対パスで参照してください。変更やテストは不要です。'
const historyUrl = `/api/viewers/${viewerId}/messages`
const record = (check, details = {}) => console.log(JSON.stringify({ check, ...details }))

async function main() {
  const browser = await chromium.launch({ executablePath: process.env.P305_CHROME, headless: true })
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 940 } })
    const pageErrors = []
    page.on('pageerror', error => pageErrors.push(error.name))
    await page.goto(`${base}/viewers/${viewerId}`)
    const get = async path => {
      const response = await page.request.get(base + path)
      assert.equal(response.ok(), true, `GET ${path} returned ${response.status()}`)
      return response.json()
    }
    const history = () => get(historyUrl)
    const draft = page.getByRole('textbox', { name: 'Viewerへの質問' })
    const clickSend = async suffix => {
      await draft.fill(question + suffix)
      const accepted = page.waitForResponse(response => response.url() === base + historyUrl &&
        response.request().method() === 'POST')
      await page.getByRole('button', { name: '送信', exact: true }).click()
      const response = await accepted
      assert.equal(response.status(), 202)
      return response.json()
    }
    const waitTurn = async id => {
      const deadline = Date.now() + 180000
      while (Date.now() < deadline) {
        const turn = await get(`/api/viewer-turns/${id}`)
        if (!['queued','running'].includes(turn.status)) return turn
        await new Promise(resolve => setTimeout(resolve, 1000))
      }
      throw new Error('turn_timeout')
    }
    const readSource = async (trigger, value) => {
      await trigger.click()
      const dialog = page.getByRole('dialog')
      await dialog.getByRole('code').filter({ hasText: `FIXTURE_VALUE = ${value}` }).waitFor()
      assert.equal(await dialog.locator('.cited').count(), 1)
      await page.keyboard.press('Escape')
      assert.equal(await trigger.evaluate(node => node === document.activeElement), true)
    }

    await draft.waitFor()
    const original = await get(`/api/viewers/${viewerId}`)
    assert.equal(original.repository_id, '10000000-0000-4000-8000-000000000001')
    if (disabled) {
      assert.equal(original.qa_enabled, false)
      assert.equal(original.content_revision, 2)
      assert.equal(await draft.isDisabled(), true)
      assert.equal(await page.getByRole('button', { name: '送信', exact: true }).isDisabled(), true)
      await readSource(page.locator('.qa-reference').first(), 99)
      const previous = (await get(`/api/viewers/${viewerId}/conversations`))
        .items.find(item => item.viewer_revision === 1)
      assert(previous)
      await page.getByLabel('質問履歴').selectOption(previous.id)
      await page.getByText('本文は現在版、質問履歴は版1（閲覧のみ）').waitFor()
      await readSource(page.locator('.qa-reference').first(), 42)
      assert.deepEqual(pageErrors, [])
      record('restart_and_disabled_history', { previousSource: 42, currentSource: 99 })
      return
    }
    assert.equal(original.qa_enabled, true)
    let previousConversation
    let jobId = resumeJob
    if (!resumeJob) {
      assert.notEqual(original.commit_sha, original.repository.latest_commit_sha)
      await page.getByText('この質問はViewer生成時のCommitが対象です。').waitFor()
      const first = await clickSend('')
      await page.getByRole('button', { name: '中止', exact: true }).waitFor()
      assert.equal(await draft.isDisabled(), true)
      await readSource(page.getByRole('button', { name: '本文の根拠' }), 42)
      const during = await get(`/api/viewer-turns/${first.id}`)
      assert.equal(during.status, 'running')
      assert.equal(during.assistant_message, null)
      record('viewer_source_during_turn', { status: during.status })
      await page.reload()
      await page.getByText(first.user_message.content, { exact: true }).waitFor()
      let sawDelta = false
      const preview = page.getByText('回答中・参照未検証', { exact: true }).waitFor({ timeout: 35000 })
        .then(() => { sawDelta = true }, () => {})
      const completed = await waitTurn(first.id)
      assert.equal(completed.status, 'completed', completed.error?.code)
      assert(completed.assistant_message.content.includes('42'))
      assert(!completed.assistant_message.content.includes('99'))
      await page.getByText(completed.assistant_message.content, { exact: true }).waitFor()
      assert.equal((await history()).turns.length, 1)
      await readSource(page.locator('.qa-reference').first(), 42)
      await preview
      assert.equal(sawDelta, true)
      record('actual_answer_and_reload', { status: completed.status, streamed: sawDelta, references: completed.assistant_message.source_references.length })

      const second = await clickSend('もう一度確認してください。')
      const deadline = Date.now() + 20000
      let running = false
      while (Date.now() < deadline) {
        const turn = await get(`/api/viewer-turns/${second.id}`)
        if (turn.current_phase === 'answering') { running = true; break }
        if (!['queued', 'running'].includes(turn.status)) break
        await new Promise(resolve => setTimeout(resolve, 100))
      }
      assert.equal(running, true)
      await page.getByRole('button', { name: '中止', exact: true }).click()
      const cancelled = await waitTurn(second.id)
      assert.equal(cancelled.status, 'cancelled', cancelled.error?.code)
      assert.equal(cancelled.assistant_message, null)
      await page.getByText('中止しました。').waitFor()
      const acceptedRetry = page.waitForResponse(response => response.url().endsWith(`/viewer-turns/${second.id}/retry`))
      await page.getByRole('button', { name: '再試行', exact: true }).click()
      const retried = await (await acceptedRetry).json()
      assert.notEqual(retried.id, second.id)
      assert.equal(retried.retry_of_turn_id, second.id)
      const retryResult = await waitTurn(retried.id)
      assert.equal(retryResult.status, 'completed', retryResult.error?.code)
      assert.equal(retryResult.conversation_id, first.conversation_id)
      record('running_cancel_and_retry', { stopped: cancelled.status, retry: retryResult.status })

      previousConversation = first.conversation_id
      const acceptedGeneration = page.waitForResponse(response =>
        response.request().method() === 'POST' && response.url().endsWith(`/viewers/${viewerId}/regenerate`))
      await page.getByRole('button', { name: '再生成', exact: true }).click()
      const generation = await acceptedGeneration
      assert.equal(generation.status(), 202)
      jobId = (await generation.json()).id
    }
    const generationDeadline = Date.now() + 180000
    while (true) {
      const job = await get(`/api/generation-jobs/${jobId}`)
      if (job.status === 'completed') break
      assert(['running', 'queued'].includes(job.status), job.error?.code)
      assert(Date.now() < generationDeadline, 'regeneration_timeout')
      await new Promise(resolve => setTimeout(resolve, 1000))
    }
    await page.goto(`${base}/viewers/${viewerId}`)
    const updated = await get(`/api/viewers/${viewerId}`)
    assert.equal(updated.content_revision, 2)
    assert.equal(updated.commit_sha, original.repository.latest_commit_sha)
    assert.equal((await history()).turns.length, 0)
    previousConversation ??= (await get(`/api/viewers/${viewerId}/conversations`))
      .items.find(item => item.viewer_revision === 1)?.id
    assert(previousConversation)
    await page.getByLabel('質問履歴').selectOption(previousConversation)
    await page.getByText('本文は現在版、質問履歴は版1（閲覧のみ）').waitFor()
    assert.equal(await draft.isDisabled(), true)
    await readSource(page.locator('.qa-reference').first(), 42)
    await page.getByLabel('質問履歴').selectOption('current')
    await page.getByText('質問はまだありません。').waitFor()
    const fresh = await clickSend('')
    const freshResult = await waitTurn(fresh.id)
    assert.equal(freshResult.status, 'completed', freshResult.error?.code)
    assert.notEqual(freshResult.conversation_id, previousConversation)
    assert(freshResult.assistant_message.content.includes('99'))
    await readSource(page.locator('.qa-reference').first(), 99)
    assert.deepEqual(pageErrors, [])
    record('regeneration_and_revision_history', { revision: updated.content_revision, previousSource: 42, currentSource: 99 })
  } finally { await browser.close() }
}

main().catch(error => {
  // Avoid logging potentially unsafe provider output or browser request data.
  console.error(JSON.stringify({ failure: error.name, location: error.stack?.split('\n').find(line => line.includes('verify-phase3-browser.cjs:'))?.trim() }))
  process.exitCode = 1
})
