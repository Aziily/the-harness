// End-to-end black-box BDD tests for onboarding.js modelDialog():
// adding a provider preserves the existing global default unless opted in,
// avoids mutating global reasoning_effort, and still sets default on first run / fallback.
import test from 'node:test'
import assert from 'node:assert/strict'

const requests = []
const store = new Map()
let onboardResponse = null
let catalogResponse = null

function toCamel(k) {
    return k.replace(/-([a-z])/g, (_, ch) => ch.toUpperCase())
}

class MiniEl {
    constructor(tag = 'div', attrs = {}) {
        this.tagName = tag.toUpperCase()
        this.children = []
        this.parentNode = null
        this.attrs = new Map()
        this.dataset = {}
        this.style = {
            setProperty(k, v) { this[k] = String(v) },
            removeProperty(k) { delete this[k] },
        }
        this.listeners = new Map()
        this.className = ''
        this.value = ''
        this.checked = false
        this.hidden = false
        this.disabled = false
        this.textContent = ''
        this.offsetWidth = 180
        this.offsetHeight = 34
        this.onclick = null
        this.oninput = null
        this.onchange = null
        this.onkeydown = null
        this._innerHTML = ''
        this.classList = {
            add: (...cls) => {
                const cur = new Set(this.className.split(/\s+/).filter(Boolean))
                cls.forEach((c) => cur.add(c))
                this.className = [...cur].join(' ')
            },
            remove: (...cls) => {
                const cur = new Set(this.className.split(/\s+/).filter(Boolean))
                cls.forEach((c) => cur.delete(c))
                this.className = [...cur].join(' ')
            },
            toggle: (c, force) => {
                const cur = new Set(this.className.split(/\s+/).filter(Boolean))
                const on = force === undefined ? !cur.has(c) : !!force
                if (on) cur.add(c); else cur.delete(c)
                this.className = [...cur].join(' ')
                return on
            },
            contains: (c) => this.className.split(/\s+/).includes(c),
        }
        for (const [k, v] of Object.entries(attrs)) this.setAttribute(k, v)
    }
    get parentElement() { return this.parentNode }
    get firstElementChild() { return this.children[0] || null }
    get isConnected() { return true }
    setAttribute(k, v) {
        const val = String(v ?? '')
        this.attrs.set(k, val)
        if (k === 'class') this.className = val
        else if (k === 'value') this.value = val
        else if (k === 'checked') this.checked = true
        else if (k === 'hidden') this.hidden = true
        else if (k === 'disabled') this.disabled = true
        else if (k.startsWith('data-')) this.dataset[toCamel(k.slice(5))] = val
    }
    getAttribute(k) { return this.attrs.has(k) ? this.attrs.get(k) : null }
    removeAttribute(k) {
        this.attrs.delete(k)
        if (k === 'hidden') this.hidden = false
        if (k === 'disabled') this.disabled = false
        if (k === 'checked') this.checked = false
    }
    append(...nodes) {
        for (const n of nodes) {
            if (!n || typeof n === 'string') continue
            n.parentNode = this
            this.children.push(n)
        }
    }
    appendChild(n) { this.append(n); return n }
    remove() {
        if (!this.parentNode) return
        const idx = this.parentNode.children.indexOf(this)
        if (idx >= 0) this.parentNode.children.splice(idx, 1)
        this.parentNode = null
    }
    contains(other) {
        let cur = other
        while (cur) {
            if (cur === this) return true
            cur = cur.parentNode
        }
        return false
    }
    focus() { doc.activeElement = this }
    select() {}
    scrollIntoView() {}
    getBoundingClientRect() { return { left: 20, right: 200, top: 80, bottom: 114, width: 180, height: 34 } }
    addEventListener(type, fn) {
        if (!this.listeners.has(type)) this.listeners.set(type, new Set())
        this.listeners.get(type).add(fn)
    }
    removeEventListener(type, fn) { this.listeners.get(type)?.delete(fn) }
    dispatchEvent(ev) {
        const type = ev.type
        if (type === 'change' && typeof this.onchange === 'function') this.onchange(ev)
        if (type === 'input' && typeof this.oninput === 'function') this.oninput(ev)
        if (type === 'keydown' && typeof this.onkeydown === 'function') this.onkeydown(ev)
        for (const fn of [...(this.listeners.get(type) || [])]) fn(ev)
    }
    async click() {
        const ev = { target: this, preventDefault() {}, stopPropagation() {} }
        let cur = this
        while (cur) {
            if (typeof cur.onclick === 'function') await cur.onclick(ev)
            for (const fn of [...(cur.listeners.get('click') || [])]) await fn(ev)
            cur = cur.parentNode
        }
    }
    get innerHTML() { return this._innerHTML }
    set innerHTML(html) {
        this._innerHTML = String(html ?? '')
        this.children = []
        parseInto(this, this._innerHTML)
    }
    matches(sel) {
        sel = sel.trim()
        // Support simple compound selectors like 'button[data-try]' or '[data-x="y"]'
        const parts = sel.match(/([a-zA-Z0-9_-]+|\.[a-zA-Z0-9_-]+|\[[^\]]+\])/g)
        if (!parts || !parts.length) return false
        for (const p of parts) {
            if (p.startsWith('.')) {
                if (!this.classList.contains(p.slice(1))) return false
            } else if (p.startsWith('[')) {
                const m = p.match(/^\[([a-zA-Z0-9_-]+)(?:="([^"]*)")?\]$/)
                if (!m) return false
                const [, k, val] = m
                if (k === 'hidden') {
                    if (!this.hidden && !this.attrs.has('hidden')) return false
                } else {
                    if (!this.attrs.has(k)) return false
                    if (val !== undefined && this.attrs.get(k) !== val) return false
                }
            } else {
                if (this.tagName !== p.toUpperCase()) return false
            }
        }
        return true
    }
    closest(sel) {
        const parts = sel.split(',').map((s) => s.trim()).filter(Boolean)
        let cur = this
        while (cur) {
            if (typeof cur.matches === 'function' && parts.some((p) => cur.matches(p))) return cur
            cur = cur.parentNode
        }
        return null
    }
    querySelectorAll(sel) {
        const parts = sel.split(',').map((s) => s.trim()).filter(Boolean)
        const out = []
        const walk = (node) => {
            for (const c of node.children) {
                if (parts.some((p) => c.matches(p))) out.push(c)
                walk(c)
            }
        }
        walk(this)
        return out
    }
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null }
}

const VOID_TAGS = new Set(['input', 'img', 'br', 'hr', 'meta', 'link', 'path', 'circle', 'rect', 'line', 'polyline', 'polygon'])

function parseInto(root, html) {
    const stack = [root]
    const tokenRe = /<(\/?)([a-zA-Z0-9-]+)([^>]*)>|([^<]+)/g
    let m
    while ((m = tokenRe.exec(html))) {
        if (m[4] !== undefined) {
            const top = stack[stack.length - 1]
            if (top) top.textContent += m[4]
            continue
        }
        const [, closing, rawTag, rawAttrs] = m
        const tag = rawTag.toLowerCase()
        if (closing) {
            for (let i = stack.length - 1; i > 0; i--) {
                if (stack[i].tagName.toLowerCase() === tag) {
                    stack.length = i
                    break
                }
            }
            continue
        }
        const attrs = {}
        for (const am of rawAttrs.matchAll(/([a-zA-Z0-9_:-]+)(?:="([^"]*)")?/g)) {
            attrs[am[1]] = am[2] !== undefined ? am[2] : ''
        }
        const el = new MiniEl(tag, attrs)
        stack[stack.length - 1].append(el)
        if (!VOID_TAGS.has(tag) && !rawAttrs.trim().endsWith('/')) {
            stack.push(el)
        }
    }
}

const doc = {
    documentElement: new MiniEl('html'),
    body: new MiniEl('body'),
    activeElement: null,
    createElement(tag) { return new MiniEl(tag) },
    querySelector(sel) { return this.body.querySelector(sel) },
    querySelectorAll(sel) { return this.body.querySelectorAll(sel) },
    addEventListener() {},
    removeEventListener() {},
}

globalThis.document = doc
globalThis.location = { origin: 'http://127.0.0.1:8787', pathname: '/', search: '' }
globalThis.history = { replaceState() {} }
globalThis.innerWidth = 1280
globalThis.innerHeight = 800
globalThis.addEventListener = () => {}
globalThis.removeEventListener = () => {}
globalThis.window = {
    innerWidth: 1280,
    innerHeight: 800,
    location: globalThis.location,
    addEventListener() {},
    removeEventListener() {},
    matchMedia: () => ({ matches: false, addEventListener() {} }),
}
Object.defineProperty(globalThis, 'navigator', { value: { language: 'en-US' }, configurable: true })
globalThis.localStorage = {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => { store.set(k, String(v)) },
    removeItem: (k) => { store.delete(k) },
}
globalThis.requestAnimationFrame = (fn) => { fn(); return 1 }
globalThis.getComputedStyle = () => ({})
globalThis.fetch = async (url, init = {}) => {
    const method = (init.method || 'GET').toUpperCase()
    const body = init.body ? JSON.parse(init.body) : null
    requests.push({ url: String(url), method, body })
    const jsonResp = (data) => ({
        ok: true,
        status: 200,
        json: async () => data,
        text: async () => JSON.stringify(data),
    })
    if (String(url).startsWith('/api/app/found')) {
        return jsonResp({
            agents: [],
            keys: [{ provider: 'openai', name: 'OpenAI', model: 'gpt-5', kept: true, key_env: 'OPENAI_API_KEY' }],
            local: [],
            elsewhere: [],
            providers: [
                { id: 'openai', name: 'OpenAI', key_env: 'OPENAI_API_KEY', default_model: 'gpt-5' },
                { id: 'openrouter', name: 'OpenRouter', key_env: 'OPENROUTER_API_KEY', default_model: 'deepseek/deepseek-v4.1-flash' },
            ],
        })
    }
    if (String(url).startsWith('/api/app/models/catalog') || String(url).startsWith('/api/app/offered')) {
        const models = catalogResponse || [
            { id: 'gpt-5', name: 'GPT-5', efforts: ['low', 'high'] },
            { id: 'gpt-5-mini', name: 'GPT-5 Mini', efforts: ['low', 'high'] },
        ]
        return jsonResp({ ok: true, models })
    }
    if (String(url).startsWith('/api/app/onboard')) {
        const resp = typeof onboardResponse === 'function' ? onboardResponse(body) : onboardResponse
        return jsonResp(resp)
    }
    return jsonResp({ ok: true })
}

const { modelDialog } = await import('./onboarding.js')
const { closeDialog } = await import('./ui.js')

const flush = () => new Promise((r) => setTimeout(r, 10))

function resetState() {
    requests.length = 0
    doc.body.children = []
    const layer = new MiniEl('div', { class: 'pg-layer' })
    doc.body.append(layer)
    closeDialog()
    onboardResponse = null
    catalogResponse = null
}

test('BDD: Add provider (first=false) defaults checkbox unchecked, sends set_default=false, and never mutates global reasoning_effort', async () => {
    resetState()
    onboardResponse = (body) => ({
        ok: true,
        provider: body.provider,
        model: body.model,
        source: 'OpenAI',
        seconds: 0.3,
        efforts: ['low', 'high'],
        is_default: !!body.set_default,
        default_updated: !!body.set_default,
    })

    const d = await modelDialog({}, { first: false })
    await flush()

    const cb = d.querySelector('[data-set-default]')
    assert.ok(cb, 'Add provider dialog must render [data-set-default] checkbox')
    assert.equal(cb.checked, false, '[data-set-default] checkbox must be unchecked by default')

    // Click "Test connection"
    const tryBtn = d.querySelector('[data-try]')
    await tryBtn.click()
    await flush()

    const onboardReqs = requests.filter((r) => r.url === '/api/app/onboard')
    assert.equal(onboardReqs.length, 1)
    assert.equal(onboardReqs[0].body.set_default, false)

    const settingsReqs = requests.filter((r) => r.url === '/api/app/settings')
    assert.equal(settingsReqs.length, 0, 'Adding a non-default provider must not write global settings')
    assert.equal(d.querySelector('[data-ke]'), null, 'Global reasoning effort control must be hidden when not setting default')

    // Switch to second model inside keptBox combobox -> must still send set_default=false and not touch /api/app/settings
    const input = d.querySelector('.mcb-in')
    assert.ok(input, 'API provider keptBox must render model combobox')
    await input.click()
    await flush()
    const items = doc.body.querySelectorAll('.mi')
    const miniItem = items.find((el) => el.dataset.mcbId === 'gpt-5-mini')
    assert.ok(miniItem, 'Catalog dropdown must list gpt-5-mini')
    await miniItem.click()
    await flush()

    const onboardReqsAfter = requests.filter((r) => r.url === '/api/app/onboard')
    assert.equal(onboardReqsAfter.length, 2)
    assert.equal(onboardReqsAfter[1].body.model, 'gpt-5-mini')
    assert.equal(onboardReqsAfter[1].body.set_default, false, 'Switching model inside non-default keptBox must keep set_default=false')
    assert.equal(requests.filter((r) => r.url === '/api/app/settings').length, 0, 'Switching model inside non-default keptBox must never reset global reasoning_effort')
})

test('BDD: Add provider with user checking [data-set-default] sends set_default=true and exposes effort control', async () => {
    resetState()
    onboardResponse = (body) => ({
        ok: true,
        provider: body.provider,
        model: body.model,
        source: 'OpenAI',
        seconds: 0.2,
        efforts: ['low', 'high'],
        is_default: !!body.set_default,
        default_updated: !!body.set_default,
    })

    const d = await modelDialog({}, { first: false })
    await flush()

    const cb = d.querySelector('[data-set-default]')
    assert.ok(cb)
    cb.checked = true

    await d.querySelector('[data-try]').click()
    await flush()

    const onboardReqs = requests.filter((r) => r.url === '/api/app/onboard')
    assert.equal(onboardReqs.length, 1)
    assert.equal(onboardReqs[0].body.set_default, true)
    assert.ok(d.querySelector('[data-ke]'), 'Global reasoning effort control must be shown when set as default')
})

test('BDD: First-run onboarding (first=true) hides checkbox and always sends set_default=true', async () => {
    resetState()
    onboardResponse = (body) => ({
        ok: true,
        provider: body.provider,
        model: body.model,
        source: 'OpenAI',
        seconds: 0.2,
        efforts: ['low', 'high'],
        is_default: true,
        default_updated: true,
    })

    const d = await modelDialog({}, { first: true })
    await flush()

    assert.equal(d.querySelector('[data-set-default]'), null, 'First-run onboarding must not render optional default checkbox')
    await d.querySelector('[data-try]').click()
    await flush()

    const onboardReqs = requests.filter((r) => r.url === '/api/app/onboard')
    assert.equal(onboardReqs.length, 1)
    assert.equal(onboardReqs[0].body.set_default, true)
    assert.ok(d.querySelector('[data-ke]'))
})

test('BDD: Backend auto-fallback (default_updated=true when unchecked) unlocks effort control and preserves default on model switch', async () => {
    resetState()
    onboardResponse = (body) => ({
        ok: true,
        provider: body.provider,
        model: body.model,
        source: 'OpenAI',
        seconds: 0.2,
        efforts: ['low', 'high'],
        is_default: true,
        default_updated: true, // Backend auto-promoted because no ready default existed
    })

    const d = await modelDialog({}, { first: false })
    await flush()

    await d.querySelector('[data-try]').click()
    await flush()

    assert.equal(requests.filter((r) => r.url === '/api/app/onboard')[0].body.set_default, false)
    assert.ok(d.querySelector('[data-ke]'), 'Effort control must show when backend promoted provider to default')

    // Switching model inside keptBox should now keep it as default (set_default: true)
    const input = d.querySelector('.mcb-in')
    await input.click()
    await flush()
    const miniItem = doc.body.querySelectorAll('.mi').find((el) => el.dataset.mcbId === 'gpt-5-mini')
    assert.ok(miniItem)
    await miniItem.click()
    await flush()

    const onboardReqs = requests.filter((r) => r.url === '/api/app/onboard')
    assert.equal(onboardReqs.length, 2)
    assert.equal(onboardReqs[1].body.set_default, true)
})

test('BDD: Explicit setDefault=true with first=false hides checkbox and sends set_default=true', async () => {
    resetState()
    onboardResponse = (body) => ({
        ok: true,
        provider: body.provider,
        model: body.model,
        source: 'OpenAI',
        seconds: 0.2,
        efforts: ['low', 'high'],
        is_default: true,
        default_updated: true,
    })

    const d = await modelDialog({}, { first: false, setDefault: true })
    await flush()

    assert.equal(d.querySelector('[data-set-default]'), null)
    await d.querySelector('[data-try]').click()
    await flush()

    const onboardReqs = requests.filter((r) => r.url === '/api/app/onboard')
    assert.equal(onboardReqs.length, 1)
    assert.equal(onboardReqs[0].body.set_default, true)
    assert.ok(d.querySelector('[data-ke]'))
})

test('BDD: Existing ready default matched by the tested model (default_updated=false) keeps keptBox non-default and never overwrites global default', async () => {
    resetState()
    onboardResponse = (body) => ({
        ok: true,
        provider: body.provider,
        model: body.model,
        source: 'OpenAI',
        seconds: 0.2,
        efforts: ['low', 'high'],
        is_default: body.model === 'gpt-5', // saved entry happens to equal the pre-existing global default openai/gpt-5
        default_updated: false,
    })

    const d = await modelDialog({}, { first: false })
    await flush()

    await d.querySelector('[data-try]').click()
    await flush()

    assert.equal(requests.filter((r) => r.url === '/api/app/onboard')[0].body.set_default, false)
    assert.equal(d.querySelector('[data-ke]'), null, 'Matching the existing default must not unlock global effort control')
    assert.equal(requests.filter((r) => r.url === '/api/app/settings').length, 0)

    // Picking gpt-5-mini in keptBox stays non-default: set_default=false and no /api/app/settings write.
    const input = d.querySelector('.mcb-in')
    assert.ok(input)
    await input.click()
    await flush()
    const miniItem = doc.body.querySelectorAll('.mi').find((el) => el.dataset.mcbId === 'gpt-5-mini')
    assert.ok(miniItem)
    await miniItem.click()
    await flush()

    const onboardReqs = requests.filter((r) => r.url === '/api/app/onboard')
    assert.equal(onboardReqs.length, 2)
    assert.equal(onboardReqs[1].body.model, 'gpt-5-mini')
    assert.equal(onboardReqs[1].body.set_default, false, 'Switching model must keep set_default=false when the default was not updated')
    assert.equal(requests.filter((r) => r.url === '/api/app/settings').length, 0, 'Switching model must not reset global reasoning_effort')
})
