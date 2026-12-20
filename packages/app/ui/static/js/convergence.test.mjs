// Unified Settings capabilities, zero-bounce inline pages, and Behavior Tree boundary convergence tests.
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'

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
        if (sel === '[data-skills-wb]' || sel === '[data-rules-wb]' || sel === '[data-mem-wb]') return this
        if (sel === '[data-sk-list]') return this._skList || (this._skList = new MockEl('div'))
        if (sel === '[data-sk-detail]') return this._skDetail || (this._skDetail = new MockEl('div'))
        if (sel === '[data-mem-list]') return this._memList || (this._memList = new MockEl('div'))
        if (sel === '[data-mem-detail]') return this._memDetail || (this._memDetail = new MockEl('div'))
        return null
    }
    querySelectorAll() { return [] }
    setAttribute(name, value) { this.attributes[name] = value }
    getAttribute(name) { return this.attributes[name] ?? null }
    removeAttribute(name) { delete this.attributes[name] }
}

const hostEl = new MockEl('section')
let docClick = null

globalThis.window = globalThis
globalThis.location = { search: '', origin: 'http://localhost', href: 'http://localhost/', pathname: '/' }
if (!globalThis.navigator) Object.defineProperty(globalThis, 'navigator', { value: { language: 'en', platform: 'MacIntel' }, configurable: true })
globalThis.history = { replaceState() {} }
globalThis.localStorage = {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => { store.set(k, String(v)) },
    removeItem: (k) => { store.delete(k) },
}
globalThis.document = {
    documentElement: { lang: 'en' },
    body: new MockEl('body'),
    createElement: (t) => new MockEl(t),
    querySelector: (sel) => (sel === '.pg-custom' ? hostEl : null),
    querySelectorAll: () => [],
    contains: () => true,
    addEventListener(type, fn) { if (type === 'click') docClick = fn },
}

const FETCH_MOCKS = {
    '/api/app/rules': {
        identity: 'default',
        project: 'demo-repo',
        place: 'p1',
        place_title: 'demo-repo',
        memory_stats: { hot_chars: 120, hot_limit: 4000 },
        files: [
            { scope: 'global', name: 'AGENTS.md', path: '~/.harness/AGENTS.md', exists: true, text: '# Global rules' },
            { scope: 'project', place: 'p1', name: 'AGENTS.md', path: '/repo/AGENTS.md', exists: true, text: '# Repo rules' },
            { scope: 'persona', name: 'SOUL.md', path: '~/.harness/agents/default/SOUL.md', exists: true, text: 'Be helpful.' },
            { scope: 'memory', name: 'style.md', title: 'Style', mem_scope: 'private', exists: true, text: 'Be concise', mounted_by: [{ node: 'context_assembly', label: 'Context assembly', enabled: true, active: true }] },
        ],
        projects: [
            {
                place: 'p1',
                title: 'demo-repo',
                active: true,
                files: [
                    { scope: 'project', place: 'p1', name: 'AGENTS.md', path: '/repo/AGENTS.md', exists: true, text: '# Repo rules' },
                ],
            },
            {
                place: 'p2',
                title: 'other-repo',
                active: false,
                files: [
                    { scope: 'project', place: 'p2', name: 'AGENTS.md', path: '/other/AGENTS.md', exists: false, text: '' },
                ],
            },
        ],
    },
    '/api/app/skills': {
        skills: [
            { name: 'checklist', summary: 'Task checklist', source: 'built-in', on: true },
            { name: 'deploy', summary: 'Deploy release', package: 'ops', on: true },
        ],
    },
    '/api/agent/learned': {
        skills: [
            {
                name: 'release_check',
                description: 'Verify PR release notes',
                evidence: 'effective',
                uses: 4,
                waiting: true,
                success_rate: 0.92,
                file: 'skills/release_check/SKILL.md',
                instructions_only: true,
                source: { chat: 'main', time: Math.floor(Date.now() / 1000) - 300 },
            },
        ],
        libraries: [{ name: 'std-skills', folder: '/shared/skills', entries: 12 }],
    },
    '/api/agent/skill_sources': { sources: [{ id: 's1', from: 'github:org/skills', kind: 'git', skills: [{ name: 'release_check' }] }], shared: [{ name: 'std-skills', folder: '/shared/skills', entries: 12 }] },
    '/api/app/skill': { files: [{ name: 'SKILL.md', text: '# Release check' }] },
}

globalThis.fetch = async (url) => {
    const [pathOnly] = String(url).split('?')
    const payload = FETCH_MOCKS[pathOnly] || {}
    return {
        ok: true,
        status: 200,
        statusText: 'OK',
        json: async () => payload,
        text: async () => JSON.stringify(payload),
    }
}

const { setLanguage } = await import('./i18n.js')
setLanguage('en')
const ui = await import('./ui.js')
const customizations = await import('./customizations.js')
const rules = await import('./pages/rules.js')
const skills = await import('./pages/skills.js')
const channels = await import('./pages/channels.js')
const learned = await import('./pages/learned.js')
const profile = await import('./pages/profile.js')

test('Settings › Skills exports formatSkillDiffHtml, skillMetaText, and renders skills, sources, packages, and Open chat', async () => {
    assert.equal(typeof skills.formatSkillDiffHtml, 'function')
    assert.equal(typeof skills.skillMetaText, 'function')

    const diffHtml = skills.formatSkillDiffHtml('--- a/SKILL.md\n+++ b/SKILL.md\n-old line\n+new line\n context')
    assert.match(diffHtml, /--- a\/SKILL\.md/)
    assert.match(diffHtml, /\+\+\+ b\/SKILL\.md/)
    assert.match(diffHtml, /<span class="del">-old line<\/span>/)
    assert.match(diffHtml, /<span class="add">\+new line<\/span>/)

    const app = {
        identity: { id: 'default', name: 'Tester' },
        identities: [{ id: 'default', name: 'Tester' }],
        chats: [{ chat: 'main', kind: 'main', title: 'Main' }],
        chat: 'main',
        isDraft: () => false,
        chatScope: () => ({ chat: 'main' }),
        openedChats: [],
        openChat(cid) { this.openedChats.push(cid) },
    }
    const meta = skills.skillMetaText(app, FETCH_MOCKS['/api/agent/learned'].skills[0])
    assert.match(meta, /Main conversation/)
    assert.match(meta, /92% done/)
    assert.match(meta, /instructions only/)

    const ctx = {
        id: 'default',
        app,
        get: async (p) => FETCH_MOCKS[p] || null,
        reload: async () => {},
    }
    const html = await skills.draw(ctx)
    assert.match(html, /data-skills-wb/)
    const pane = new MockEl('div')
    skills.wire(ctx, pane)
    await new Promise((r) => setImmediate(r))
    const listEl = pane.querySelector('[data-sk-list]')
    const detailEl = pane.querySelector('[data-sk-detail]')
    assert.match(listEl.innerHTML, /release_check/)
    assert.match(listEl.innerHTML, /deploy/)
    assert.match(listEl.innerHTML, /github:org\/skills/)
    assert.match(listEl.innerHTML, /12 entries/)
    assert.match(detailEl.innerHTML, /92% done/)
    assert.match(detailEl.innerHTML, /data-sk-chat="main"/)

    await pane.onclick({ target: { closest: (sel) => (sel === '[data-sk-chat]' ? { dataset: { skChat: 'main' } } : null) } })
    assert.deepEqual(app.openedChats, ['main'])
})

test('customizations-jump routes legacy tabs to Settings and tree to Behavior Tree', async () => {
    const events = []
    const app = {
        identity: { id: 'default', name: 'Tester' },
        identities: [
            { id: 'default', name: 'Tester' },
            { id: 'researcher', name: 'Researcher' },
            { id: 'oldbot', name: 'OldBot', moved: true },
        ],
        chats: [],
        chat: 'main',
        isDraft: () => false,
        chatScope: () => ({ chat: 'main' }),
        async switchIdentity(id) { events.push(['switch', id]); this.identity = { id, name: id } },
        async openCustomizations(tab, opts) { events.push(['open', tab, opts]) },
        async openSettings(sec, opts) { events.push(['settings', sec, opts]) },
    }
    customizations.actions(app)
    ui.wireActions(globalThis.document)

    const fire = async (dataset) => {
        const node = { dataset, disabled: false, getAttribute: () => null, setAttribute() {}, removeAttribute() {} }
        docClick({ target: { closest: () => node }, preventDefault() {} })
        await new Promise((r) => setImmediate(r))
    }

    await fire({ act: 'customizations-jump', arg: 'tree' })
    await fire({ act: 'customizations-jump', arg: 'rules', rule: 'global:AGENTS.md' })
    await fire({ act: 'customizations-jump', arg: 'connectors', identity: 'researcher' })
    await fire({ act: 'customizations-jump', arg: 'skills', identity: 'oldbot' })
    await fire({ act: 'customizations-jump', arg: 'tree', identity: 'researcher' })

    assert.deepEqual(events, [
        ['open', 'tree', {}],
        ['settings', 'rules', { rule: 'global:AGENTS.md' }],
        ['settings', 'mcp', {}],
        ['settings', 'skills', {}],
        ['switch', 'researcher'],
        ['open', 'tree', {}],
    ])
})

test('Settings › Rules, Channels, Memory & Learning, and Profile render inline without Manage bounce stubs', async () => {
    // 1. Rules (multi-project groups + Personality shortcut on persona:SOUL.md)
    rules.onOpen({ rule: 'persona:SOUL.md' })
    const rulesHtml = await rules.draw({
        id: 'default',
        app: { identity: { id: 'default' }, chat: 'main', isDraft: () => false, chatScope: () => ({ chat: 'main' }) },
        setting: (k) => `<div data-key="${k}"></div>`,
        setDirty() {},
        get: async (p) => FETCH_MOCKS[p] || null,
    })
    assert.match(rulesHtml, /data-rules-wb/)
    assert.match(rulesHtml, /data-key="instructions\.load"/)
    assert.match(rulesHtml, /Global/)
    assert.match(rulesHtml, /demo-repo/)
    assert.match(rulesHtml, /other-repo/)
    assert.match(rulesHtml, /data-rl-sel="project:p1:AGENTS\.md"/)
    assert.match(rulesHtml, /data-rl-sel="project:p2:AGENTS\.md"/)
    assert.match(rulesHtml, /data-rl-personality/)

    // 2. Channels inline (no Manage bounce)
    const chAnswers = {
        '/api/agent/channels': { channels: [{ account: 'tg-1', title: 'Telegram', state: 'logged_in', pending: [{ code: '123' }] }], kinds: [{ kind: 'telegram' }] },
    }
    const chActive = await channels.draw({
        id: 'default',
        app: { identity: { id: 'default' }, identities: [{ id: 'default' }] },
        get: async (p) => chAnswers[p] || null,
    })
    assert.match(chActive, /Telegram/)
    assert.match(chActive, /data-act="channel-add"/)
    assert.doesNotMatch(chActive, /data-act="customizations-jump"/)

    const chRetired = await channels.draw({
        id: 'oldbot',
        app: { identity: { id: 'default' }, identities: [{ id: 'oldbot', moved: true }] },
        get: async (p) => chAnswers[p] || null,
    })
    assert.doesNotMatch(chRetired, /data-act="channel-add"/)

    // 3. Memory & Learning inline workbench
    const learnedHtml = await learned.draw({
        id: 'default',
        app: { identity: { id: 'default' }, identities: [{ id: 'default' }], chats: [], chat: 'main', isDraft: () => false, chatScope: () => ({ chat: 'main' }) },
        setting: (k) => `<div data-key="${k}"></div>`,
        value: () => '',
        spec: () => ({ title: { en: 'Review model', zh: '反思模型' } }),
        setDirty() {},
        get: async (p) => ({
            '/api/app/rules': FETCH_MOCKS['/api/app/rules'],
            '/api/app/models': { models: [] },
        }[p] || null),
    })
    assert.match(learnedHtml, /data-key="learning\.mode"/)
    assert.match(learnedHtml, /data-mem-wb/)
    assert.doesNotMatch(learnedHtml, /data-act="customizations-jump" data-arg="memory"/)

    // 4. Profile & Persona (in-place modal edit, MEMORY.md excluded)
    const personaResp = {
        files: [
            { name: 'SOUL.md', text: 'Be helpful.' },
            { name: 'USER.md', text: 'Developer.' },
            { name: 'MEMORY.md', text: 'Auto summary.' },
        ],
    }
    const profHtml = await profile.draw({
        id: 'default',
        name: 'Tester',
        app: { identity: { id: 'default' }, identities: [{ id: 'default', name: 'Tester' }] },
        setting: (k) => `<div data-key="${k}"></div>`,
        value: () => '',
        spec: () => ({}),
        get: async (p) => ({
            '/api/app/persona': personaResp,
            '/api/agent/settings': { values: {}, own: {} },
            '/api/app/models': { models: [] },
            '/api/agent/about': { folder: '/agents/default', fingerprint: 'abc' },
        }[p] || null),
    })
    assert.match(profHtml, /data-act="persona-wizard"/)
    assert.match(profHtml, /data-act="persona-modal-edit" data-arg="SOUL\.md"/)
    assert.doesNotMatch(profHtml, /MEMORY\.md/)

    // 5. No legacy integrations.js stub remains & inspector header wraps cleanly
    const settingsSrc = readFileSync(new URL('./settings.js', import.meta.url), 'utf8')
    assert.doesNotMatch(settingsSrc, /pages\/integrations\.js/)
    const appCss = readFileSync(new URL('../app.css', import.meta.url), 'utf8')
    assert.match(appCss, /\.cu-ins-head\s*\{[^}]*flex-wrap:\s*wrap;/)
    assert.match(appCss, /\.cu-ins-acts\s*\{[^}]*flex-wrap:\s*wrap;/)
})
