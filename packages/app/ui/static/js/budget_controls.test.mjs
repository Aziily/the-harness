import assert from 'node:assert/strict'
import test from 'node:test'

if (!globalThis.navigator) Object.defineProperty(globalThis, "navigator", { value: { language: "en" } })
globalThis.location = { search: '' }
globalThis.document ??= { createElement: () => ({ setAttribute() {}, remove() {} }), documentElement: {} }
const { draw, wire } = await import('./pages/budget.js')
const ctx = { id: 'default', get: async () => null, setting: () => '', group: () => '' }

// A switch as wire() finds it in its row: enough of an element for lock() and flash().
function control(row, checked) {
    const attrs = new Map([['aria-checked', String(checked)]]), classes = new Set()
    const node = {
        getAttribute: (k) => attrs.get(k) ?? null, setAttribute: (k, v) => attrs.set(k, String(v)), removeAttribute: (k) => attrs.delete(k),
        classList: { toggle: (c, on) => (on ? classes.add(c) : classes.delete(c)), contains: (c) => classes.has(c) },
        closest: (selector) => (selector === `[${row}]` ? node : null),
        parentElement: { querySelector: () => null, append() {} },
    }
    return node
}

// The state of the first switch after a row's marker.
const switchIn = (html, row) => new RegExp(`${row}[^>]*>[\\s\\S]*?aria-checked="(\\w+)"`).exec(html)?.[1]

test('autonomous mode and identity pause show their own values', async () => {
    for (const [paused, pausedOwn] of [[true, false], [false, true]]) {
        globalThis.fetch = async () => new Response(JSON.stringify({ paused, paused_own: pausedOwn }))
        const html = await draw(ctx)
        assert.equal(switchIn(html, 'data-own-mode'), String(!pausedOwn))
        assert.equal(switchIn(html, 'data-life'), String(paused))
    }
})
test('each switch writes its own state and shows the answer', async () => {
    const writes = []
    globalThis.fetch = async (url, init) => {
        writes.push([url, JSON.parse(init.body)])
        return new Response(JSON.stringify({ paused: false, paused_own: true }))
    }
    let refreshed = 0
    const own = control('data-own-mode', true), life = control('data-life', true)
    wire({ id: 'default', app: { refresh: () => { refreshed++ } } }, { querySelectorAll: () => [own, life] })
    await own.onclick()
    assert.deepEqual(writes, [['/api/agent/own', { identity: 'default', on: false }]])
    assert.equal(own.getAttribute('aria-checked'), 'false')
    await life.onclick()
    assert.deepEqual(writes[1], ['/api/agent/resume', { identity: 'default' }])
    assert.equal(life.getAttribute('aria-checked'), 'false')
    assert.equal(refreshed, 2)
})
test('an unavailable life state offers retry instead of an actionable switch', async () => {
    globalThis.fetch = async () => new Response('{}', { status: 503 })
    const html = await draw(ctx)
    assert.doesNotMatch(html, /class="tog/)
    assert.match(html, /data-act="settings" data-arg="budget"/)
})
