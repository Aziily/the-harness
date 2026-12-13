import assert from 'node:assert/strict'
import test from 'node:test'

// Minimal browser globals for Node 24+ (never assign globalThis.navigator)
const store = new Map()
globalThis.localStorage = {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => { store.set(k, String(v)) },
    removeItem: (k) => { store.delete(k) },
}
globalThis.location = { href: 'http://localhost/', search: '', pathname: '/', origin: 'http://localhost' }
globalThis.history = { replaceState() {} }
globalThis.window = { location: globalThis.location, addEventListener() {}, removeEventListener() {} }
globalThis.document = {
    documentElement: { lang: 'zh-CN', dataset: { theme: 'dark' } },
    querySelector: () => null,
    querySelectorAll: () => [],
}

const i18n = await import('./i18n.js')
i18n.setLanguage('zh')
const chat = await import('./chat.js')
const models = await import('./models.js')

test('formatErrorCopy prefers failing record model/provider over currently selected model', () => {
    const rec = {
        seq: 4,
        event: 'error',
        time: 1796785441.062,
        job: 'wake-1796785441056070000',
        error: 'Set OPENROUTER_API_KEY before selecting the openrouter backend',
        code: 'ValueError',
        model: 'deepseek/deepseek-v4.1-flash',
        provider: 'openrouter',
    }
    const text = chat.formatErrorCopy(rec, {
        chat: 'main',
        fallbackModel: { id: 'gemini-4-neon', source: 'Google · Antigravity CLI' },
        formatProvider: (p) => models.providerDisplay(p).title || p,
    })
    assert.match(text, /模型: deepseek\/deepseek-v4\.1-flash \(OpenRouter · API Key\)/)
    assert.doesNotMatch(text, /gemini-4-neon/)
    assert.match(text, /code: ValueError/)
    assert.match(text, /对话: main/)
})

test('formatErrorCopy prints provider alone when model is absent instead of borrowing switched model', () => {
    const rec = {
        seq: 4,
        event: 'error',
        time: 1796785441.062,
        job: 'wake-1',
        error: 'missing key',
        provider: 'openrouter',
    }
    const text = chat.formatErrorCopy(rec, {
        chat: 'main',
        fallbackModel: { id: 'gemini-4-neon', source: 'Google · Antigravity CLI' },
        formatProvider: (p) => models.providerDisplay(p).title || p,
    })
    assert.match(text, /模型提供方: OpenRouter · API Key/)
    assert.doesNotMatch(text, /gemini-4-neon/)
})

test('formatErrorCopy labels composer fallback explicitly as current model on legacy records', () => {
    const rec = {
        seq: 2,
        event: 'error',
        time: 1796785441.062,
        job: 'owner-1',
        error: 'network timeout',
        code: 'TimeoutError',
    }
    const text = chat.formatErrorCopy(rec, {
        chat: 'main',
        fallbackModel: { id: 'gemini-4-neon', source: 'Google · Antigravity CLI' },
        formatProvider: (p) => models.providerDisplay(p).title || p,
    })
    assert.match(text, /当前模型: gemini-4-neon \(Google · Antigravity CLI\)/)
})

test('inspectErrorTurn and renderFeed hide broken Retry button for autonomous wake failures', () => {
    const records = [
        { seq: 1, event: 'life', time: 1000, state: 'started', paused: false },
        { seq: 2, event: 'wake_queued', time: 1000.01, job: 'wake-1' },
        { seq: 3, event: 'error', time: 1000.02, job: 'wake-1', job_kind: 'wake', error: 'Set OPENROUTER_API_KEY', code: 'ValueError' },
    ]
    const info = chat.inspectErrorTurn(records, 2)
    assert.equal(info.hadActions, false)
    assert.equal(info.canRetry, false)
    assert.equal(info.userIdx, -1)

    const html = chat.renderFeed(records, { name: 'default' }).join('')
    assert.doesNotMatch(html, /data-act="turn-retry"/)
    assert.doesNotMatch(html, /data-act="turn-continue"/)
    assert.match(html, /data-act="turn-model"/)
    assert.match(html, /data-act="turn-copy"/)
})

test('inspectErrorTurn never resends previous turn after interrupted + queued failure and survives interleaved wake_queued', () => {
    // user(A) -> interrupted(A) -> queued(B) -> error(B) must NOT resend A.
    const afterInterrupt = [
        { seq: 1, event: 'queued', time: 1000, job: 'owner-A' },
        { seq: 2, event: 'turn_started', time: 1000.1, job: 'owner-A', whose: 'owner' },
        { seq: 3, event: 'user', time: 1000.2, job: 'owner-A', from_owner: true, text: 'message A' },
        { seq: 4, event: 'interrupted', time: 1001, reason: 'stopped' },
        { seq: 5, event: 'queued', time: 1002, job: 'owner-B' },
        { seq: 6, event: 'error', time: 1002.1, job: 'owner-B', job_kind: 'owner', error: 'init failed' },
    ]
    const infoB = chat.inspectErrorTurn(afterInterrupt, 5)
    assert.equal(infoB.canRetry, false)
    assert.equal(infoB.userIdx, -1)

    // Interleaved wake_queued(wake-X) during owner-A must NOT hide owner-A retry.
    const interleaved = [
        { seq: 1, event: 'queued', time: 1000, job: 'owner-A' },
        { seq: 2, event: 'turn_started', time: 1000.1, job: 'owner-A', whose: 'owner' },
        { seq: 3, event: 'user', time: 1000.2, job: 'owner-A', from_owner: true, text: 'message A' },
        { seq: 4, event: 'wake_queued', time: 1000.5, job: 'wake-X' },
        { seq: 5, event: 'error', time: 1001.0, job: 'owner-A', job_kind: 'owner', error: 'timeout' },
    ]
    const infoA = chat.inspectErrorTurn(interleaved, 4)
    assert.equal(infoA.canRetry, true)
    assert.equal(infoA.userIdx, 2)
    assert.equal(infoA.retryText, 'message A')
})

test('inspectErrorTurn blocks Retry on delegated non-owner turns so composer never escalates authority', () => {
    const delegated = [
        { seq: 1, event: 'wake_queued', time: 1000, job: 'delegated-1' },
        { seq: 2, event: 'turn_started', time: 1000.1, job: 'delegated-1', whose: 'own' },
        { seq: 3, event: 'user', time: 1000.2, job: 'delegated-1', from_owner: false, delegated: true, text: 'peer task' },
        { seq: 4, event: 'error', time: 1001, job: 'delegated-1', job_kind: 'delegated', error: 'failed' },
    ]
    const info = chat.inspectErrorTurn(delegated, 3)
    assert.equal(info.canRetry, false)
    assert.equal(info.userIdx, -1)
    const html = chat.renderFeed(delegated, { name: 'default' }).join('')
    assert.doesNotMatch(html, /data-act="turn-retry"/)
})

test('inspectErrorTurn treats executed task_step (skill/cell) as hadActions -> Continue instead of Retry', () => {
    const records = [
        { seq: 1, event: 'turn_started', time: 1000, job: 'owner-1', whose: 'owner' },
        { seq: 2, event: 'user', time: 1000.1, job: 'owner-1', from_owner: true, text: 'write the file' },
        { seq: 3, event: 'task_step', time: 1001, kind: 'skill', skill: 'write_file', ok: true },
        { seq: 4, event: 'error', time: 1002, job: 'owner-1', job_kind: 'owner', error: 'stream dropped' },
    ]
    const info = chat.inspectErrorTurn(records, 3)
    assert.equal(info.hadActions, true)
    const html = chat.renderFeed(records, { name: 'default' }).join('')
    assert.match(html, /data-act="turn-continue"/)
    assert.doesNotMatch(html, /data-act="turn-retry"/)

    // Pure thought task_step without skill/cell execution still allows Retry.
    const thoughtOnly = [
        { seq: 1, event: 'turn_started', time: 1000, job: 'owner-2', whose: 'owner' },
        { seq: 2, event: 'user', time: 1000.1, job: 'owner-2', from_owner: true, text: 'explain this' },
        { seq: 3, event: 'task_step', time: 1001, kind: 'thought', text: 'thinking...' },
        { seq: 4, event: 'error', time: 1002, job: 'owner-2', job_kind: 'owner', error: 'timeout' },
    ]
    const infoThought = chat.inspectErrorTurn(thoughtOnly, 3)
    assert.equal(infoThought.hadActions, false)
    assert.equal(infoThought.canRetry, true)
})

test('formatErrorCopy omits model line when no real model is selected (ignores placeholder name)', () => {
    const rec = {
        seq: 2,
        event: 'error',
        time: 1796785441.062,
        job: 'wake-1',
        error: 'Set OPENROUTER_API_KEY before selecting the openrouter backend',
    }
    const text = chat.formatErrorCopy(rec, {
        chat: 'main',
        fallbackModel: { id: '', name: '选择模型', usable: false },
        formatProvider: (p) => models.providerDisplay(p).title || p,
    })
    assert.doesNotMatch(text, /选择模型/)
    assert.doesNotMatch(text, /当前模型:/)
})

test('inspectErrorTurn ignores steered user records and survives paginated interleaved wake_queued', () => {
    const steeredTurn = [
        { seq: 1, event: 'turn_started', time: 1000, job: 'owner-A', whose: 'owner' },
        { seq: 2, event: 'user', time: 1000.1, job: 'owner-A', from_owner: true, text: 'original prompt', files: [{ id: 'att-1', name: 'a.png' }] },
        { seq: 3, event: 'user', time: 1001, from_owner: true, steered: true, text: 'also check tests' },
        { seq: 4, event: 'error', time: 1002, job: 'owner-A', job_kind: 'owner', error: 'timeout' },
    ]
    const infoS = chat.inspectErrorTurn(steeredTurn, 3)
    assert.equal(infoS.canRetry, true)
    assert.equal(infoS.userIdx, 1)
    assert.equal(infoS.retryText, 'original prompt')
    assert.equal(infoS.retryFiles.length, 1)

    // Paginated slice starting at user(owner-A) with no turn_started/queued for owner-A, plus interleaved wake_queued.
    const paginated = [
        { seq: 10, event: 'user', time: 1000, job: 'owner-A', from_owner: true, text: 'paginated prompt' },
        { seq: 11, event: 'wake_queued', time: 1000.5, job: 'wake-other' },
        { seq: 12, event: 'error', time: 1001, job: 'owner-A', job_kind: 'owner', error: 'timeout' },
    ]
    const infoP = chat.inspectErrorTurn(paginated, 2)
    assert.equal(infoP.canRetry, true)
    assert.equal(infoP.userIdx, 0)
    assert.equal(infoP.retryText, 'paginated prompt')
})

test('inspectErrorTurn blocks both Retry and Continue on non-owner delegated/wake failures with actions', () => {
    const delegatedWithAction = [
        { seq: 1, event: 'turn_started', time: 1000, job: 'delegated-1', whose: 'own' },
        { seq: 2, event: 'user', time: 1000.1, job: 'delegated-1', from_owner: false, delegated: true, text: 'peer task' },
        { seq: 3, event: 'action', time: 1000.5, verb: 'state' },
        { seq: 4, event: 'error', time: 1001, job: 'delegated-1', job_kind: 'delegated', error: 'failed' },
    ]
    const info = chat.inspectErrorTurn(delegatedWithAction, 3)
    assert.equal(info.canRetry, false)
    assert.equal(info.canContinue, false)
    const html = chat.renderFeed(delegatedWithAction, { name: 'default' }).join('')
    assert.doesNotMatch(html, /data-act="turn-retry"/)
    assert.doesNotMatch(html, /data-act="turn-continue"/)
})

test('inspectErrorTurn preserves attachment IDs for image-only retries and hides Retry when IDs are missing', () => {
    const withId = [
        { seq: 1, event: 'turn_started', time: 1000, job: 'owner-img', whose: 'owner' },
        {
            seq: 2,
            event: 'user',
            time: 1000.1,
            job: 'owner-img',
            from_owner: true,
            text: '',
            files: [{ id: 'att-123', name: 'shot.png', mime: 'image/png', size: 42 }],
        },
        { seq: 3, event: 'error', time: 1001, job: 'owner-img', job_kind: 'owner', error: 'timeout' },
    ]
    const okInfo = chat.inspectErrorTurn(withId, 2)
    assert.equal(okInfo.canRetry, true)
    assert.equal(okInfo.retryText, '')
    assert.equal(okInfo.retryFiles.length, 1)
    assert.equal(okInfo.retryFiles[0].id, 'att-123')

    const missingId = [
        { seq: 1, event: 'turn_started', time: 1000, job: 'owner-img2', whose: 'owner' },
        {
            seq: 2,
            event: 'user',
            time: 1000.1,
            job: 'owner-img2',
            from_owner: true,
            text: '',
            files: [{ name: 'lost.png', mime: 'image/png' }],
        },
        { seq: 3, event: 'error', time: 1001, job: 'owner-img2', job_kind: 'owner', error: 'timeout' },
    ]
    const badInfo = chat.inspectErrorTurn(missingId, 2)
    assert.equal(badInfo.canRetry, false)
})

test('formatErrorCopy includes traceback when present without polluting failedCard summary', () => {
    const rec = {
        seq: 5,
        event: 'error',
        time: 1796785441.062,
        job: 'wake-9',
        job_kind: 'wake',
        error: "TypeError: 'NoneType' object is not iterable",
        code: 'RuntimeError',
        model: 'local-llama',
        provider: 'openai_chat',
        traceback: 'Traceback (most recent call last):\n  File "run.py", line 2719, in _summary_request\nTypeError: \'NoneType\' object is not iterable',
    }
    const copied = chat.formatErrorCopy(rec, { chat: 'main' })
    assert.match(copied, /_summary_request/)
    assert.match(copied, /traceback|堆栈/)
    const html = chat.renderFeed([rec], { name: 'default' }).join('')
    assert.match(html, /NoneType/)
    assert.doesNotMatch(html, /_summary_request/)
})
