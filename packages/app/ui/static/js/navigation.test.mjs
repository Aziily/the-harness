// Navigation, Command Palette view/sub-tab SSOT, Commons header parity,
// and narrow-viewport Settings header layout regression tests.
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const uiRoot = path.resolve(__dirname, '..')
const read = (rel) => fs.readFileSync(path.join(uiRoot, rel), 'utf8')

// Minimal Node 24-safe browser global stubs (never assign globalThis.navigator directly).
if (!globalThis.location) globalThis.location = { search: '', origin: 'http://localhost', href: 'http://localhost/', pathname: '/' }
if (!globalThis.navigator) Object.defineProperty(globalThis, 'navigator', { value: { language: 'en', platform: 'MacIntel' }, configurable: true })
if (!globalThis.localStorage) globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }

class MiniEl {
    constructor(tag = 'div') {
        this.tagName = tag.toUpperCase()
        this.className = ''
        this.children = []
        this.parentNode = null
        this.attrs = new Map()
        this.dataset = {}
        this.style = {}
        this.listeners = new Map()
        this._innerHTML = ''
        this.value = ''
    }
    get innerHTML() { return this._innerHTML }
    set innerHTML(v) {
        this._innerHTML = String(v)
        this.children = []
        if (this._innerHTML.includes('class="pal-list"')) {
            const inp = new MiniEl('input')
            inp.parentNode = this
            const list = new MiniEl('div')
            list.className = 'pal-list'
            list.parentNode = this
            this.children.push(inp, list)
        }
    }
    append(...nodes) {
        for (const n of nodes) {
            if (!n) continue
            n.parentNode = this
            this.children.push(n)
        }
    }
    remove() {
        if (!this.parentNode) return
        const i = this.parentNode.children.indexOf(this)
        if (i >= 0) this.parentNode.children.splice(i, 1)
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
    setAttribute(k, v) { this.attrs.set(k, String(v)) }
    getAttribute(k) { return this.attrs.has(k) ? this.attrs.get(k) : null }
    focus() { doc.activeElement = this }
    querySelector(sel) {
        if (sel === 'input') return this.children.find((c) => c.tagName === 'INPUT') || null
        if (sel === '.pal-list') return this.children.find((c) => c.className === 'pal-list') || null
        if (sel === '.po.on') return null
        return null
    }
    querySelectorAll() { return [] }
    addEventListener(type, fn) {
        if (!this.listeners.has(type)) this.listeners.set(type, new Set())
        this.listeners.get(type).add(fn)
    }
    dispatch(type, event = {}) {
        const set = this.listeners.get(type)
        if (!set) return
        for (const fn of set) fn(event)
    }
}

const appBody = new MiniEl('div')
appBody.className = 'app-body'
const doc = {
    body: new MiniEl('body'),
    documentElement: new MiniEl('html'),
    activeElement: null,
    createElement: (tag) => new MiniEl(tag),
    querySelector: (sel) => (sel === '.app-body' ? appBody : null),
    querySelectorAll: () => [],
    contains: (node) => appBody.contains(node),
    addEventListener() {},
}
globalThis.document = doc
globalThis.window = globalThis.window || { addEventListener() {}, removeEventListener() {} }

const commons = await import('./commons.js')
const customizations = await import('./customizations.js')
const palette = await import('./palette.js')
const settings = await import('./settings.js')

test('commons.js and customizations.js export unified SSOT TABS catalogs and Commons header aligns with sidebar', () => {
    assert.deepEqual(commons.TABS, [
        ['commons', '房间', 'Rooms', 'chat'],
        ['showcase', '作品橱窗', 'Showcase', 'model'],
        ['feeds', '世界订阅', 'Feeds', 'browser'],
    ])
    assert.deepEqual(customizations.TABS.map((t) => t[0]), [
        'skills', 'rules', 'memory', 'tree', 'connectors', 'packages',
    ])
    for (const tuple of customizations.TABS) {
        assert.equal(tuple.length, 4)
        assert.ok(tuple[1] && tuple[2] && tuple[3])
    }
})

test('Commons names the page once and keeps the rooms route in both languages', async (t) => {
    const { setLanguage } = await import('./i18n.js')
    const root = new MiniEl()
    t.mock.method(doc, 'querySelector', (sel) => sel === '.pg-commons' ? root : null)
    t.after(() => setLanguage('en'))
    for (const [locale, title, rooms] of [['en', 'Commons', 'Rooms'], ['zh', '公共空间', '房间']]) {
        setLanguage(locale)
        commons.draw({ identity: { id: 'default' } }, { force: true })
        const head = root.innerHTML.split('</header>')[0]
        assert.ok(head.includes(`<h2>${title}</h2>`))
        assert.equal(head.split(`>${title}<`).length - 1, 1)
        assert.match(head, /data-act="commons-tab" data-arg="commons"/)
        assert.ok(head.includes(`<span>${rooms}</span>`))
        assert.doesNotMatch(head, /commons-refresh/)
    }
})

test('Calendar has one sidebar toggle in the shared title bar above the whole stage', async (t) => {
    const { frameHtml } = await import('./calendar.js')
    const { setLanguage } = await import('./i18n.js')
    t.after(() => setLanguage('en'))
    for (const [locale, title] of [['en', 'Calendar'], ['zh', '日历']]) {
        setLanguage(locale)
        const [head, stage] = frameHtml().split('</header>')
        assert.match(head, /<header class="cu-head">/)
        assert.match(head, /data-act="side-toggle"/)
        assert.ok(head.includes(`<h2>${title}</h2>`))
        assert.match(stage, /class="pc-main"[\s\S]*data-act="cal-create"[\s\S]*class="pc-head"/)
        assert.doesNotMatch(stage, /data-act="side-toggle"/)
    }
})

test('Profile shows distinct identity IDs and file status without repeating names', async (t) => {
    const profile = await import('./pages/profile.js')
    t.mock.method(globalThis, 'fetch', async () => ({ ok: true, json: async () => ({}) }))
    const files = [
        { name: 'IDENTITY.md', text: '# Identity\nName' },
        { name: 'SOUL.md', text: '# Soul' },
        { name: 'USER.md', text: '' },
    ]
    const draw = (name) => profile.draw({
        id: 'default', name, app: { identity: { id: 'default' } },
        get: async (path) => path === '/api/app/persona' ? { files } : {},
        setting: () => '', value: () => '',
    })
    const html = await draw('default')
    assert.doesNotMatch(html, /<small>(?:default|Identity|Soul|Empty)<\/small>/)
    assert.match(html, /<b>IDENTITY\.md<\/b>[\s\S]*>2 lines</)
    assert.match(html, /<b>USER\.md<\/b>[\s\S]*>empty</)
    assert.match(html, /data-ws-pick/)
    assert.match(html, /class="lb av-up"/)
    assert.match(await draw('Nova'), /<small>default<\/small>/)
})

test('App README lists the current settings page titles and Commons tabs', async () => {
    const { SECTIONS } = await import('./i18n.js')
    const readme = read('../../README.md')
    for (const [page, entries] of [['Settings', SECTIONS], ['Commons', commons.TABS]]) {
        const row = readme.split('\n').find((line) => line.startsWith(`| ${page} |`))
        assert.ok(row, page)
        for (const [, , title] of entries) assert.ok(row.includes('`' + title + '`'), title)
    }
})

test('palette.buildViewCommands covers Calendar, Commons (+ sub-tabs), Customizations (+ all 6 sub-tabs), and Settings', () => {
    assert.equal(typeof palette.buildViewCommands, 'function', 'palette.js must export buildViewCommands')
    const calls = []
    const cmds = palette.buildViewCommands({
        tt: (_zh, en) => en,
        go: 'Go to',
        commonsTabs: commons.TABS,
        customizationsTabs: customizations.TABS,
        openCalendar: () => calls.push(['calendar']),
        openCommons: (tab) => calls.push(['commons', tab]),
        openCustomizations: (tab) => calls.push(['customizations', tab]),
        openSettings: () => calls.push(['settings']),
        settingsKeys: '⌘,',
    })

    const byTitle = new Map(cmds.map((c) => [c.title, c]))
    assert.ok(byTitle.has('Calendar'))
    assert.ok(byTitle.has('Commons'))
    assert.ok(byTitle.has('Commons › Showcase'))
    assert.ok(byTitle.has('Commons › Feeds'))
    assert.ok(byTitle.has('Customizations'))
    for (const [_id, _zh, en] of customizations.TABS) {
        assert.ok(byTitle.has(`Customizations › ${en}`), `missing Customizations › ${en}`)
    }
    assert.ok(byTitle.has('Settings'))
    assert.equal(byTitle.get('Settings').keys, '⌘,')

    byTitle.get('Commons').run()
    byTitle.get('Commons › Showcase').run()
    byTitle.get('Commons › Feeds').run()
    byTitle.get('Customizations').run()
    byTitle.get('Customizations › Behavior Tree').run()
    byTitle.get('Customizations › MCP & Connectors').run()
    byTitle.get('Settings').run()
    assert.deepEqual(calls, [
        ['commons', 'commons'],
        ['commons', 'showcase'],
        ['commons', 'feeds'],
        ['customizations', undefined],
        ['customizations', 'tree'],
        ['customizations', 'connectors'],
        ['settings'],
    ])

    // Live palette filtering across English & Chinese keywords
    for (const [query, expectedTitle] of [
        ['commons', 'Commons'],
        ['公共空间', 'Commons'],
        ['showcase', 'Commons › Showcase'],
        ['作品橱窗', 'Commons › Showcase'],
        ['feeds', 'Commons › Feeds'],
        ['世界订阅', 'Commons › Feeds'],
        ['行为树', 'Customizations › Behavior Tree'],
        ['mcp', 'Customizations › MCP & Connectors'],
    ]) {
        palette.openPalette(cmds)
        const layer = appBody.children.find((c) => c.className === 'pal-layer')
        assert.ok(layer, 'palette layer should mount in .app-body')
        const inp = layer.querySelector('input')
        const list = layer.querySelector('.pal-list')
        inp.value = query
        inp.dispatch('input', {})
        assert.ok(list.innerHTML.includes(expectedTitle.replaceAll('&', '&amp;')), `query "${query}" should match "${expectedTitle}", got: ${list.innerHTML}`)
        palette.closePalette()
    }

    const appSrc = read('js/app.js')
    assert.match(appSrc, /buildViewCommands\(/, 'app.js commands() must consume palette.buildViewCommands()')
    assert.match(appSrc, /commonsTabs:\s*commons\.TABS/, 'app.js must pass commons.TABS into buildViewCommands')
    assert.match(appSrc, /customizationsTabs:\s*customizations\.TABS/, 'app.js must pass customizations.TABS into buildViewCommands')
})

test('settings.renderNav wraps scrollable sections inside .nav-scroll and narrow <700px CSS uses 2-row Grid with non-wrapping tabs', () => {
    assert.equal(typeof settings.renderNav, 'function', 'settings.js must export renderNav')
    const html = settings.renderNav({
        identity: { id: 'default', name: 'Tester' },
        identities: [{ id: 'default', name: 'Tester' }],
    }, 'budget')

    assert.match(html, /^<div class="nt">[\s\S]*<div class="nav-search">[\s\S]*<div class="nav-scroll">[\s\S]*<div class="nav-grp">[\s\S]*data-arg="general"[\s\S]*class="id-pick-wrap"[\s\S]*data-arg="budget" class="on"[\s\S]*<\/div><div class="nf">/)

    const css = read('app.css')
    assert.match(css, /\.pg-settings nav \.nav-scroll\s*\{[^}]*display:\s*flex;\s*flex-direction:\s*column;[^}]*overflow-y:\s*auto;/, 'desktop .nav-scroll must scroll vertically inside flex rail')

    const narrowStart = css.indexOf('@media (max-width: 699px)')
    assert.ok(narrowStart > 0, 'app.css must define @media (max-width: 699px)')
    const narrowSlice = css.slice(narrowStart, css.indexOf('/* ── Unified 3-page Ghost Bot Wizard', narrowStart))
    assert.match(narrowSlice, /\.pg-settings nav\s*\{[^}]*display:\s*grid;[^}]*grid-template-areas:\s*"back search"\s*"tabs tabs";/, 'narrow .pg-settings nav must use compact 2-row CSS Grid')
    assert.doesNotMatch(narrowSlice, /\.pg-settings nav\s*\{[^}]*flex-wrap:\s*wrap/, 'narrow .pg-settings nav must not wrap items vertically across 5-6 rows')
    assert.match(narrowSlice, /\.pg-settings nav \.nav-scroll\s*\{[^}]*flex-wrap:\s*nowrap;[^}]*overflow-x:\s*auto;/, 'narrow .nav-scroll must scroll horizontally on a single line')
})
