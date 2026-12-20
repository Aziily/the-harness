import assert from 'node:assert/strict'
import test from 'node:test'

const requests = []
const store = new Map()

class MockEl {
    constructor(tag = 'div') {
        this.tagName = tag.toUpperCase()
        this.className = ''
        this.innerHTML = ''
        this.hidden = false
        this.disabled = false
        this.value = ''
        this.dataset = {}
        this.attributes = {}
        this.parts = {}
        this.onclick = null
        this.oninput = null
        this.classList = { toggle() {}, add() {}, remove() {}, contains: () => false }
    }
    querySelector(sel) {
        if (this.parts[sel]) return this.parts[sel]
        if (sel === '.cu-body') return this._body || (this._body = new MockEl('div'))
        if (sel === '[data-mem-list]') return this._list || (this._list = new MockEl('div'))
        if (sel === '[data-mem-detail]') return this._detail || (this._detail = new MockEl('div'))
        return null
    }
    querySelectorAll() { return [] }
    setAttribute(name, value) { this.attributes[name] = value }
    setCustomValidity(message) { this.validationMessage = message }
    reportValidity() {}
}

const reflex = { name: 'mute_folder', kind: 'leaf', do: { nothing: true } }
const context = { name: 'folder_hint', kind: 'leaf', do: { inject: { text: 'Hint' } } }
const reflexPath = ['root', 'dispatch', 'folders', reflex.name]
const contextPath = ['root', 'context_assembly', context.name]
const treeNodes = [{ name: 'root', kind: 'parallel', children: [
    { name: 'dispatch', kind: 'selector', children: [{ name: 'folders', kind: 'selector', children: [reflex] }] },
    { name: 'context_assembly', kind: 'parallel', children: [context] },
] }]

const hostEl = new MockEl('section')
const updEl = new MockEl('div')

globalThis.window = globalThis
globalThis.location = { search: '', href: 'http://localhost/' }
globalThis.history = { replaceState() {} }
globalThis.localStorage = {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => { store.set(k, String(v)) },
    removeItem: (k) => { store.delete(k) },
}
globalThis.document = {
    body: new MockEl('body'),
    createElement: (t) => new MockEl(t),
    querySelector: (sel) => {
        if (sel === '.pg-custom') return hostEl
        if (sel === '.pg-upd') return updEl
        return null
    },
    querySelectorAll: () => [],
}
const realSetTimeout = globalThis.setTimeout
globalThis.setTimeout = (...args) => {
    const t = realSetTimeout(...args)
    if (t && typeof t.unref === 'function') t.unref()
    return t
}

globalThis.fetch = async (url, init = {}) => {
    const body = init.body ? JSON.parse(init.body) : null
    requests.push({ url: String(url), method: init.method || 'GET', body })
    let payload = String(url).startsWith('/api/app/rules')
        ? { identity: 'gemini', project: null, place: null, files: [{ scope: 'global', name: 'AGENTS.md', path: '/AGENTS.md', exists: true, text: '' }] }
        : { version: '0.87.0', mode: 'auto', installer: 'desktop', shell: { phase: 'idle' } }
    if (String(url).startsWith('/api/agent/tree')) {
        payload = body?.action === 'simulate'
            ? { zero_llm: true, wakes_llm: false, duration_ms: 1.25, primary: reflex, contexts: [context], lit_paths: [reflexPath, contextPath] }
            : { nodes: treeNodes }
    } else if (String(url).startsWith('/api/agent/state')) {
        payload = {
            health: { wake_value_ratio: 0.75, valuable_wakes: 3, wasted_wakes: 1, zero_llm_ratio: 0.5 },
            maintenance: { blank_maintenance_runs: 2, oneshot_solidified: 1, counterexample_splits: 0 },
            body: { mood: 'calm', activity: 'idle' },
            world: { version: 3, entity_count: 2, recent_collisions: [] },
        }
    }
    return {
        ok: true,
        status: 200,
        statusText: 'OK',
        json: async () => payload,
        text: async () => JSON.stringify(payload),
    }
}

const customizations = await import('./customizations.js')
const rulesPage = await import('./pages/rules.js')
const learnedPage = await import('./pages/learned.js')
const update = await import('./update.js')

function makeApp({ chat = 'main', draft = null } = {}) {
    const app = {
        identity: { id: 'gemini', name: 'gemini' },
        identities: [{ id: 'gemini', name: 'gemini' }],
        chat,
        draft,
        view: 'chat',
        section: null,
        isDraft: (c = app.chat) => c === '__draft__',
        chatScope: (c = app.chat) => (
            app.isDraft(c)
                ? (app.draft && app.draft.place ? { place: app.draft.place } : {})
                : { chat: c }
        ),
    }
    return app
}

test('Settings › Rules and Memory & Learning never send chat=__draft__ and preserve draft place', async () => {
    const makeCtx = (app) => ({
        id: app.identity.id,
        name: app.identity.name,
        app,
        setting: () => '',
        value: () => '',
        spec: () => ({}),
        setDirty() {},
        get: async (path, params) => {
            const qs = params ? new URLSearchParams(Object.entries(params).filter(([, v]) => v !== undefined && v !== null)).toString() : ''
            const url = qs ? `${path}?${qs}` : path
            requests.push({ url, method: 'GET', body: null })
            if (path === '/api/app/rules') {
                return { identity: 'gemini', project: null, place: params?.place || null, files: [{ scope: 'global', name: 'AGENTS.md', path: '/AGENTS.md', exists: true, text: '' }] }
            }
            return { models: [] }
        },
    })

    requests.length = 0
    await rulesPage.draw(makeCtx(makeApp({ chat: '__draft__', draft: { place: null } })))
    assert.equal(requests.length, 1)
    assert.equal(requests[0].url, '/api/app/rules?identity=gemini')

    requests.length = 0
    await rulesPage.draw(makeCtx(makeApp({ chat: '__draft__', draft: { place: 'harness-policy' } })))
    assert.equal(requests.length, 1)
    assert.equal(requests[0].url, '/api/app/rules?identity=gemini&place=harness-policy')

    requests.length = 0
    await learnedPage.draw(makeCtx(makeApp({ chat: '__draft__', draft: { place: 'harness-policy' } })))
    assert.equal(requests[0].url, '/api/app/rules?identity=gemini&place=harness-policy')

    requests.length = 0
    await rulesPage.draw(makeCtx(makeApp({ chat: 'chat-123' })))
    assert.equal(requests.length, 1)
    assert.equal(requests[0].url, '/api/app/rules?identity=gemini&chat=chat-123')

    // Legacy tab deep-links redirect cleanly to Settings
    const opened = []
    const redirApp = { ...makeApp(), openSettings: (sec, opts) => opened.push([sec, opts]) }
    await customizations.open(redirApp, 'skills', { skill: 'demo' })
    await customizations.open(redirApp, 'rules', { rule: 'global:AGENTS.md' })
    await customizations.open(redirApp, 'memory')
    await customizations.open(redirApp, 'connectors')
    await customizations.open(redirApp, 'packages')
    assert.deepEqual(opened, [
        ['skills', { skill: 'demo' }],
        ['rules', { rule: 'global:AGENTS.md' }],
        ['learned', {}],
        ['mcp', {}],
        ['packages', {}],
    ])
})

test('update polling never sends chat=__draft__', async () => {
    requests.length = 0
    await update.refresh(makeApp({ chat: '__draft__', draft: { place: 'harness-policy' } }))
    assert.equal(requests.length, 1)
    assert.equal(requests[0].url, '/api/app/update?chat=main')

    requests.length = 0
    await update.about(makeApp({ chat: '__draft__' }), () => '')
    assert.equal(requests.length, 1)
    assert.equal(requests[0].url, '/api/app/update?chat=main')
})

test('Behavior Tree dry run renders single header, posts the probe, expands and highlights paths, and clears highlights', async () => {
    requests.length = 0
    const explorer = new MockEl()
    const canvas = new MockEl()
    const inspector = new MockEl()
    const panel = new MockEl()
    const toggle = new MockEl('button')
    const form = new MockEl('form')
    const strip = new MockEl()
    hostEl.parts = { '[data-bt-root]': explorer, '[data-bt-canvas]': canvas, '[data-bt-detail]': inspector,
        '[data-bt-sim]': panel, '[data-bt-sim-toggle]': toggle }
    panel.parts = { '[data-bt-sim-form]': form, '[data-bt-sim-result]': strip }
    panel.hidden = true
    form.isConnected = true
    form.elements = Object.fromEntries(['preset', 'event', 'place', 'addressed', 'facts', 'run']
        .map((name) => [`sim_${name}`, new MockEl('input')]))
    const click = (selector, dataset = {}) => hostEl.onclick({ target: { closest: (key) => key === selector ? { dataset } : null } })

    await customizations.open(makeApp(), 'tree')
    assert.deepEqual(
        requests.map((r) => `${r.method} ${r.url}`),
        ['GET /api/agent/tree?identity=gemini&all=1', 'GET /api/agent/state?identity=gemini'],
    )
    assert.match(hostEl.innerHTML, /class="cu-head bt-head"/)
    assert.doesNotMatch(hostEl.innerHTML, /class="cu-tabs"|class="bt-toolbar"/)
    assert.match(hostEl.innerHTML, /class="bt-shell mode-canvas"/)
    assert.match(hostEl.innerHTML, /75% \(3\/4\)/)
    assert.match(hostEl.innerHTML, /50%/)
    assert.match(hostEl.innerHTML, /v3/)
    assert.match(hostEl.innerHTML, /data-bt-view="canvas"/)
    assert.match(hostEl.innerHTML, /data-bt-view="list"/)
    assert.match(canvas.innerHTML, /<svg class="st-svg"/)
    assert.match(canvas.innerHTML, /data-bt-sel="mute_folder"/)
    assert.match(hostEl.innerHTML, /data-bt-sim-toggle aria-pressed="false"/)
    assert.doesNotMatch(explorer.innerHTML, /data-bt-node="mute_folder"/)
    await click('[data-bt-sim-toggle]')
    assert.equal(toggle.attributes['aria-pressed'], 'true')
    assert.equal(panel.hidden, false)

    form.elements.sim_preset.value = 'folder'
    form.elements.sim_preset.onchange()
    form.elements.sim_facts.value = '[15]'
    await form.onsubmit({ preventDefault() {} })
    assert.equal(requests.length, 2)
    assert.ok(form.elements.sim_facts.validationMessage)
    form.elements.sim_facts.value = '{"battery": 15}'
    form.oninput()
    await form.onsubmit({ preventDefault() {} })
    assert.deepEqual(requests[2], { url: '/api/agent/tree', method: 'POST', body: {
        identity: 'gemini', action: 'simulate', event: { kind: 'folder.changed', place: 'repo', addressed: false },
        facts: { battery: 15 },
    } })
    assert.match(explorer.innerHTML, /class="bt-row sim-path"[^>]+data-bt-node="folders"/)
    assert.match(explorer.innerHTML, /class="bt-row on sim-path sim-hit"[^>]+data-bt-node="mute_folder"/)
    assert.match(explorer.innerHTML, /class="bt-row sim-path sim-ctx"[^>]+data-bt-node="folder_hint"/)
    assert.match(canvas.innerHTML, /class="st-node[^"]*sim-hit[^"]*"[^>]+data-bt-sel="mute_folder"/)
    assert.match(canvas.innerHTML, /class="st-node[^"]*sim-ctx[^"]*"[^>]+data-bt-sel="folder_hint"/)
    assert.match(inspector.innerHTML, /data-bt-edit="mute_folder"/)
    assert.match(strip.innerHTML, /0-LLM/)
    assert.match(strip.innerHTML, /1\.25 ms/)
    assert.match(strip.innerHTML, /data-bt-sel="folder_hint"/)

    await click('[data-bt-sel]', { btSel: context.name })
    assert.match(inspector.innerHTML, /data-bt-edit="folder_hint"/)
    await click('[data-bt-sim-clear]')
    assert.equal(strip.innerHTML, '')
    assert.doesNotMatch(explorer.innerHTML, /sim-(?:path|hit|ctx)/)
    assert.doesNotMatch(canvas.innerHTML, /sim-(?:path|hit|ctx)/)

    await click('[data-bt-view]', { btView: 'list' })
    assert.match(hostEl.innerHTML, /class="bt-shell mode-list"/)
    assert.match(hostEl.innerHTML, /<div class="bt-stage">/)
    assert.match(hostEl.innerHTML, /class="cu-right bt-detail-pane" data-bt-drawer/)
    assert.match(canvas.innerHTML, /<svg class="st-svg"/)
    assert.match(canvas.innerHTML, /data-bt-sel="mute_folder"/)
    await click('[data-bt-view]', { btView: 'canvas' })
    assert.match(hostEl.innerHTML, /class="bt-shell mode-canvas"/)
    assert.match(hostEl.innerHTML, /data-bt-layout-toggle/)
    assert.match(hostEl.innerHTML, /data-bt-layout="radial"/)

    // Switch layout projection via bottom-right compact menu and verify persistence in prefs
    await click('[data-bt-layout]', { btLayout: 'radial' })
    const savedRaw = [...store.values()].join(' ')
    assert.match(savedRaw, /radial/)

    // Clicking "+ New" renders an in-place pulsing ghost preview node and clears it on cancel
    await click('[data-bt-new]')
    assert.match(canvas.innerHTML, /st-new-preview/)
    assert.match(canvas.innerHTML, /st-new-edge/)
    assert.match(canvas.innerHTML, /data-bt-preview-new="1"/)
    await click('[data-bt-cancel]')
    assert.doesNotMatch(canvas.innerHTML, /st-new-preview/)
    assert.doesNotMatch(canvas.innerHTML, /st-new-edge/)

    // One-click "Test" button in Inspector derives probe directly from selected node's `when` AST
    const reqBefore = requests.length
    await click('[data-bt-test-node]', { btTestNode: reflex.name })
    assert.equal(requests.length, reqBefore + 1)
    assert.equal(requests.at(-1).body.action, 'simulate')
})
