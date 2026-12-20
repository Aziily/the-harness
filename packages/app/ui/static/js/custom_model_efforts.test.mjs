import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const __dirname = path.dirname(fileURLToPath(import.meta.url))

function installDomStubs() {
    globalThis.window = {
        location: { origin: 'http://127.0.0.1:8765', pathname: '/', search: '' },
        navigator: { language: 'en-US' },
        matchMedia: () => ({ matches: false, addEventListener() {} }),
        localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
        addEventListener() {},
        removeEventListener() {},
    }
    globalThis.location = globalThis.window.location
    globalThis.localStorage = globalThis.window.localStorage
    globalThis.document = {
        documentElement: { lang: 'en', dataset: {}, style: { setProperty() {} } },
        querySelector: () => null,
        querySelectorAll: () => [],
        createElement: () => ({
            className: '',
            innerHTML: '',
            textContent: '',
            dataset: {},
            style: {},
            setAttribute() {},
            getAttribute: () => null,
            querySelector: () => null,
            querySelectorAll: () => [],
            appendChild() {},
            remove() {},
        }),
        body: { appendChild() {} },
        addEventListener() {},
    }
}

installDomStubs()
const models = await import('./models.js')

test('splitCustomEfforts separates standard presets and custom provider IDs', () => {
    const out = models.splitCustomEfforts(['low', 'deep_think', 'high', 'low', 'fast-v2'])
    assert.deepEqual(out.presets, ['low', 'high'])
    assert.deepEqual(out.custom, ['deep_think', 'fast-v2'])
})

test('parseEffortsInput merges presets and custom tokens across separators and deduplicates', () => {
    const res = models.parseEffortsInput(['low', 'high'], 'fast, deep_think，low、ultra-2; extra_1；high')
    assert.equal(res.ok, true)
    assert.deepEqual(res.invalid, [])
    assert.deepEqual(res.efforts, ['low', 'high', 'fast', 'deep_think', 'ultra-2', 'extra_1'])
})

test('parseEffortsInput allows clearing all efforts to empty list', () => {
    const res = models.parseEffortsInput([], '   , ， ')
    assert.equal(res.ok, true)
    assert.deepEqual(res.efforts, [])
})

test('parseEffortsInput rejects invalid characters, overly long IDs, and reserved default', () => {
    const badChars = models.parseEffortsInput(['low'], 'good_1, bad/id, nope!')
    assert.equal(badChars.ok, false)
    assert.deepEqual(badChars.invalid, ['bad/id', 'nope!'])

    const tooLong = models.parseEffortsInput([], 'a'.repeat(65))
    assert.equal(tooLong.ok, false)
    assert.equal(tooLong.invalid.length, 1)

    const reserved = models.parseEffortsInput(['high'], 'default')
    assert.equal(reserved.ok, false)
    assert.deepEqual(reserved.invalid, ['default'])
})

test('buildEffortSavePayload preserves entry fields, prunes stale effort_default, and omits efforts_manual', () => {
    const entry = {
        id: 'abc123',
        provider: 'custom',
        model: 'my-gateway-model',
        base_url: 'https://gw.example/v1',
        name: 'My Gateway',
        enabled: true,
        images: false,
        context_window: 131072,
        efforts: ['low', 'high'],
        effort_default: 'high',
    }
    const pruned = models.buildEffortSavePayload(entry, ['low', 'deep_think'])
    assert.equal(pruned.action, 'save')
    assert.deepEqual(pruned.efforts, ['low', 'deep_think'])
    assert.equal(pruned.base_url, 'https://gw.example/v1')
    assert.equal(pruned.images, false)
    assert.equal(pruned.context_window, 131072)
    assert.equal('effort_default' in pruned, false)
    assert.equal('efforts_manual' in pruned, false)

    const kept = models.buildEffortSavePayload(entry, ['low', 'high', 'deep_think'])
    assert.equal(kept.effort_default, 'high')
    assert.equal('efforts_manual' in kept, false)
})

test('pages/model.js gates model-efforts editor to custom provider and posts action save', () => {
    const src = readFileSync(path.join(__dirname, 'pages', 'model.js'), 'utf8')
    assert.match(src, /m\.provider === 'custom'\s*\?\s*act\(tt\('思考强度', 'Efforts'\), 'model-efforts', m\.id\)/)
    assert.match(src, /on\('model-efforts'/)
    assert.match(src, /models\.buildEffortSavePayload\(/)
    assert.doesNotMatch(src, /efforts_manual/)
})
