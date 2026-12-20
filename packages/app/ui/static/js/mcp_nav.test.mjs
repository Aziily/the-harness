// Global MCP setup, Bot Access pills, directory browsing in Settings › Global › MCP,
// and inline ACP management in Settings › Global › Models & Agents.
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import test from 'node:test'
import { fileURLToPath } from 'node:url'

const store = new Map()
class El {
    constructor() { this.dataset = {}; this.classList = { toggle() {}, add() {}, remove() {}, contains: () => false } }
    querySelector() { return null }
    querySelectorAll() { return [] }
    addEventListener() {}
}
globalThis.window = globalThis
globalThis.location = { search: '', href: 'http://localhost/' }
globalThis.history = { replaceState() {} }
globalThis.localStorage = {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => { store.set(k, String(v)) },
    removeItem: (k) => { store.delete(k) },
}
globalThis.document = { body: new El(), createElement: () => new El(), querySelector: () => null, querySelectorAll: () => [], addEventListener() {} }

const ANSWERS = {
    '/api/app/mcp': { servers: [] },
    '/api/app/acp': { agents: [] },
    '/api/app/mcp_directory': {
        categories: [{ id: 'work', en: 'Work', zh: '工作' }], registry: [], problem: '',
        chosen: [{ name: 'linear', title: 'Linear', by: 'Linear', category: 'work', about: 'Issues', about_zh: 'Issue', url: 'https://mcp.linear.app/mcp', auth: 'oauth', featured: true, inputs: [], installed: null, source: 'chosen' }],
    },
}
const WEATHER = { name: 'weather', title: 'Weather Now', by: 'someone', about: 'Forecasts', url: 'https://weather.example/mcp', inputs: [], installed: null, source: 'registry' }
globalThis.fetch = async (url) => {
    const [where, query] = String(url).split('?')
    const payload = where === '/api/app/mcp_directory' && query ? { ...ANSWERS[where], chosen: [], registry: [WEATHER] } : ANSWERS[where] || {}
    return { ok: true, status: 200, statusText: 'OK', json: async () => payload, text: async () => JSON.stringify(payload) }
}

const connectors = await import('./pages/connectors.js')
const { ALL_PAGE_IDS, resolveSection } = await import('./settings_logic.js')
const ui = await import('./ui.js')

test('Settings › Global › MCP renders installed servers and browses the MCP directory in place', async () => {
    let reloads = 0
    const ctxInstalled = {
        id: 'default',
        section: 'mcp',
        get: async (p) => ({
            ...ANSWERS,
            '/api/app/mcp': {
                servers: [
                    { name: 'linear', title: 'Linear', transport: 'http', url: 'https://mcp.linear.app/mcp', enabled: true, state: 'ready', tools_all: 3, tools_on: 3 },
                ],
            },
        }[p] || null),
        reload: async () => { reloads += 1 },
        app: { openSettings: () => {} },
    }
    const installedHtml = await connectors.draw(ctxInstalled)
    assert.match(installedHtml, /data-mcp="linear"/)
    assert.match(installedHtml, /data-act="mcp-enable" data-arg="linear"/)

    const ctxEmpty = {
        id: 'default',
        section: 'mcp',
        get: async (p) => ANSWERS[p] || null,
        reload: async () => { reloads += 1 },
        app: { openSettings: () => {} },
    }
    let html = await connectors.draw(ctxEmpty)
    assert.match(html, /data-mcp-q/, 'the search of the MCP block')
    assert.match(html, /data-mcp-view="browse"/, 'the Installed / Directory switch')
    assert.match(html, /data-act="mcp-browse"/, 'an empty list offers the directory')
    connectors.actions()
    let click = null
    ui.wireActions({ addEventListener: (type, run) => { click = run }, contains: () => true })
    const node = { dataset: { act: 'mcp-browse' }, disabled: false, getAttribute: () => null, setAttribute() {}, removeAttribute() {} }
    click({ target: { closest: () => node }, preventDefault() {} })
    await new Promise((resolve) => setImmediate(resolve))
    assert.equal(reloads, 1)
    html = await connectors.draw(ctxEmpty)
    assert.match(html, /class="mcp-grid"/, 'the directory, where the list was')
    assert.match(html, /Linear/)
})

test('a search shows the registry in the MCP block it was typed in, not in one behind it', async () => {
    const ctx = { id: 'gemini', get: async (p) => ANSWERS[p] || null, reload: async () => {}, app: {} }
    await connectors.draw(ctx)
    const block = () => {
        const q = { value: '', focus() {}, setSelectionRange() {} }, list = { innerHTML: '' }
        const browse = { dataset: { mcpView: 'browse' }, onclick: null }
        const pane = { querySelector: (sel) => ({ '[data-mcp-q]': q, '[data-mcp-list]': list })[sel] || null,
            querySelectorAll: (sel) => (sel === '[data-mcp-view]' ? [browse] : []) }
        return { q, list, browse, pane }
    }
    const behind = block(), front = block()
    connectors.wire(ctx, behind.pane)
    connectors.wire(ctx, front.pane)
    front.browse.onclick()
    front.q.value = 'weather'
    front.q.oninput()
    await new Promise((resolve) => setTimeout(resolve, 500))
    assert.match(front.list.innerHTML, /Weather Now/, 'the results are where the search was typed')
    assert.doesNotMatch(behind.list.innerHTML, /Weather Now/)
})

test('every openSettings call names a valid canonical or aliased page, and drawAcpSection / drawChannelsPage work standalone', async () => {
    const js = path.dirname(fileURLToPath(import.meta.url))
    const sources = fs.readdirSync(js, { recursive: true }).filter((f) => f.endsWith('.js')).map((f) => fs.readFileSync(path.join(js, f), 'utf8'))
    const asked = [...new Set(sources.flatMap((s) => [...s.matchAll(/openSettings\(\s*'([^']+)'/g)].map((m) => m[1])))]
    for (const sec of asked) {
        assert.ok(ALL_PAGE_IDS.includes(resolveSection(sec)), `openSettings('${sec}') must resolve to a valid page`)
    }

    const ctx = {
        id: 'gemini',
        get: async (p) => ({
            ...ANSWERS,
            '/api/agent/channels': { channels: [], kinds: [], problems: {}, from: { zh: '说明', en: 'explanation' } },
        }[p] || null),
        reload: async () => {},
        app: { identities: [{ id: 'gemini' }] },
    }
    const acpHtml = await connectors.drawAcpSection(ctx)
    assert.match(acpHtml, /data-act="acp-add"/)

    const chHtml = await connectors.drawChannelsPage(ctx)
    assert.doesNotMatch(chHtml, /explanation|说明/, 'Channels empty state carries no explanatory prose')
    assert.match(chHtml, /data-act="settings-jump" data-arg="packages"/, 'Channels empty state links directly to Settings › Packages')

    const cssPath = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', 'app.css')
    const css = fs.readFileSync(cssPath, 'utf8')
    assert.match(css, /\.pg-settings \.pane,\s*\.cu-page\s*\{/, '.cu-page shares .pg-settings .pane container geometry')
    assert.match(css, /\.pg-settings \.pane > \*,\s*\.cu-page > \*\s*\{\s*max-width:\s*980px;/, '.cu-page children share 980px max-width')
    assert.doesNotMatch(css, /\.cu-page\s*\{[^}]*max-width:\s*860px/, 'no stale 860px override on .cu-page')
})
