// Settings vs. Customizations boundary convergence & skill detail parity tests.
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
        if (sel === '.cu-body') return this._body || (this._body = new MockEl('div'))
        if (sel === '[data-sk-list]') return this._skList || (this._skList = new MockEl('div'))
        if (sel === '[data-sk-detail]') return this._skDetail || (this._skDetail = new MockEl('div'))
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
        project: null,
        place: null,
        files: [
            { scope: 'global', name: 'AGENTS.md', path: '~/.harness/AGENTS.md', exists: true, text: '# Global rules' },
            { scope: 'persona', name: 'IDENTITY.md', path: 'agents/default/IDENTITY.md', exists: true, text: '# Identity' },
            { scope: 'persona', name: 'SOUL.md', path: 'agents/default/SOUL.md', exists: true, text: '# Soul rules' },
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
        memory: { pref_theme: { text: 'Prefer dark mode' } },
        shared_libraries: [{ name: 'std-skills', folder: '/shared/skills', entries: 12 }],
    },
    '/api/agent/skill_sources': { sources: [], shared: [{ name: 'std-skills', folder: '/shared/skills', entries: 12 }] },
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

const ui = await import('./ui.js')
const customizations = await import('./customizations.js')
const integrations = await import('./pages/integrations.js')
const channels = await import('./pages/channels.js')
const learned = await import('./pages/learned.js')
const profile = await import('./pages/profile.js')

test('customizations exports formatSkillDiffHtml, skillMetaText, and renders provenance + completion rate + Open chat in Skills', async () => {
    assert.equal(typeof customizations.formatSkillDiffHtml, 'function')
    assert.equal(typeof customizations.skillMetaText, 'function')

    const diffHtml = customizations.formatSkillDiffHtml('--- a/SKILL.md\n+++ b/SKILL.md\n-old line\n+new line\n context')
    assert.match(diffHtml, /--- a\/SKILL\.md/)
    assert.match(diffHtml, /\+\+\+ b\/SKILL\.md/)
    assert.match(diffHtml, /<span class="del">-old line<\/span>/)
    assert.match(diffHtml, /<span class="add">\+new line<\/span>/)
    assert.doesNotMatch(diffHtml, /<span class="del">---/)
    assert.doesNotMatch(diffHtml, /<span class="add">\+\+\+/)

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
    const meta = customizations.skillMetaText(app, FETCH_MOCKS['/api/agent/learned'].skills[0])
    assert.match(meta, /Main conversation/)
    assert.match(meta, /92% done/)
    assert.match(meta, /instructions only/)

    await customizations.open(app, 'skills')
    const body = hostEl.querySelector('.cu-body')
    const listEl = body.querySelector('[data-sk-list]')
    const detailEl = body.querySelector('[data-sk-detail]')
    assert.match(listEl.innerHTML, /pending/)
    assert.match(listEl.innerHTML, /12 entries/)
    assert.match(detailEl.innerHTML, /92% done/)
    assert.match(detailEl.innerHTML, /data-sk-chat="main"/)

    await body.onclick({ target: { closest: (sel) => (sel === '[data-sk-chat]' ? { dataset: { skChat: 'main' } } : null) } })
    assert.deepEqual(app.openedChats, ['main'])
})

test('customizations.open deep-links directly to a persona rule and customizations-jump handles active, non-active, and retired identities', async () => {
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
    }

    await customizations.open(app, 'rules', { rule: 'persona:SOUL.md' })
    const body = hostEl.querySelector('.cu-body')
    assert.match(body.innerHTML, /<h3>SOUL\.md<\/h3>/)
    assert.match(body.innerHTML, /# Soul rules/)

    assert.equal(typeof customizations.actions, 'function')
    customizations.actions(app)
    ui.wireActions(globalThis.document)

    const fire = async (dataset) => {
        const node = { dataset, disabled: false, getAttribute: () => null, setAttribute() {}, removeAttribute() {} }
        docClick({ target: { closest: () => node }, preventDefault() {} })
        await new Promise((r) => setImmediate(r))
    }

    await fire({ act: 'customizations-jump', arg: 'tree' })
    await fire({ act: 'customizations-jump', arg: 'rules', rule: 'persona:USER.md' })
    await fire({ act: 'customizations-jump', arg: 'connectors', identity: 'researcher' })
    await fire({ act: 'customizations-jump', arg: 'skills', identity: 'oldbot' })

    assert.deepEqual(events, [
        ['open', 'tree', {}],
        ['open', 'rules', { rule: 'persona:USER.md' }],
        ['switch', 'researcher'],
        ['open', 'connectors', {}],
    ])
})

test('Settings › Integrations, Channels, Learning, and Profile render policy controls + compact Customizations jumps without duplicate workbenches', async () => {
    // 1. Integrations
    const intCtx = {
        group: (title, names) => `<div class="lg">${title}</div>${names.map((n) => `<div data-key="${n}"></div>`).join('')}`,
        get: async (p) => ({
            '/api/app/mcp': { servers: [{ name: 'linear', title: 'Linear', enabled: true }, { name: 'gh', title: 'GitHub', enabled: false }] },
            '/api/app/acp': { agents: [{ id: 'claude', name: 'Claude Code', state: 'connected', signed_in: true }] },
            '/api/app/packages': { packages: [{ name: 'workspace', version: '1.0' }] },
            '/api/host': { problems: {} },
        }[p] || null),
    }
    const intHtml = await integrations.draw(intCtx)
    assert.match(intHtml, /data-key="packages\.auto_install"/)
    assert.match(intHtml, /data-key="packages\.registry"/)
    assert.match(intHtml, /1\/2 enabled/)
    assert.match(intHtml, /Claude Code/)
    assert.match(intHtml, /data-act="customizations-jump" data-arg="connectors"/)
    assert.match(intHtml, /data-act="customizations-jump" data-arg="packages"/)
    assert.doesNotMatch(intHtml, /class="mcp-bar"|id="pkg-results"/)

    // 2. Channels & Sources (active vs retired)
    const chAnswers = {
        '/api/agent/channels': { channels: [{ account: 'tg-1', title: 'Telegram', state: 'logged_in', pending: [{ code: '123' }] }], kinds: [{ kind: 'telegram' }] },
        '/api/agent/skill_sources': { sources: [{ id: 's1', from: 'github:org/skills' }] },
    }
    const chActive = await channels.draw({
        id: 'default',
        app: { identity: { id: 'default' }, identities: [{ id: 'default' }] },
        get: async (p) => chAnswers[p] || null,
    })
    assert.match(chActive, /1\/1 connected/)
    assert.match(chActive, /1 pending/)
    assert.match(chActive, /data-act="customizations-jump" data-arg="connectors" data-identity="default"/)
    assert.doesNotMatch(chActive, /data-act="channel-add"|data-act="source-add"/)

    const chRetired = await channels.draw({
        id: 'oldbot',
        app: { identity: { id: 'default' }, identities: [{ id: 'oldbot', moved: true }] },
        get: async (p) => chAnswers[p] || null,
    })
    assert.doesNotMatch(chRetired, /data-act="customizations-jump"/)

    // 3. Learning & Memory
    const learnedHtml = await learned.draw({
        id: 'default',
        app: { identity: { id: 'default' }, identities: [{ id: 'default' }], chats: [] },
        group: (title, names) => `<div class="lg">${title}</div>${names.map((n) => `<div data-key="${n}"></div>`).join('')}`,
        value: () => '',
        spec: () => ({ title: { en: 'Review model', zh: '反思模型' } }),
        get: async (p) => ({
            '/api/agent/learned': FETCH_MOCKS['/api/agent/learned'],
            '/api/agent/tree': { nodes: [{ name: 'root', children: [{ name: 'context_assembly', label: { en: 'Context assembly', zh: '上下文装配' } }] }] },
            '/api/agent/skill_sources': FETCH_MOCKS['/api/agent/skill_sources'],
            '/api/app/models': { models: [] },
        }[p] || null),
    })
    assert.match(learnedHtml, /data-key="learning\.mode"/)
    assert.match(learnedHtml, /data-review-model/)
    assert.match(learnedHtml, /Context assembly/)
    assert.match(learnedHtml, /data-act="customizations-jump" data-arg="skills" data-identity="default"/)
    assert.match(learnedHtml, /data-act="customizations-jump" data-arg="tree" data-identity="default"/)
    assert.match(learnedHtml, /data-act="customizations-jump" data-arg="memory" data-identity="default"/)
    assert.match(learnedHtml, /std-skills/)
    assert.doesNotMatch(learnedHtml, /data-act="skill-open"|data-act="tree-open"|data-act="memory-forget"/)

    // 4. Profile & Persona (active identity jumps to Rules, non-active/retired opens modal, MEMORY.md excluded)
    const personaResp = {
        files: [
            { name: 'IDENTITY.md', text: '# Tester\nPrimary bot' },
            { name: 'SOUL.md', text: '# Calm and concise' },
            { name: 'USER.md', text: '' },
            { name: 'MEMORY.md', text: '# Index should be hidden' },
        ],
    }
    const baseProfileCtx = (id, identities) => ({
        id,
        name: id,
        app: { identity: { id: 'default' }, identities },
        value: () => '',
        setting: (k) => `<div data-key="${k}"></div>`,
        get: async (p) => ({
            '/api/app/persona': personaResp,
            '/api/app/about': { folder: `/agents/${id}`, fingerprint: 'fp-123' },
            '/api/app/models': { models: [] },
            '/api/app': { llm: {} },
        }[p] || null),
    })

    const profActive = await profile.draw(baseProfileCtx('default', [{ id: 'default' }]))
    assert.doesNotMatch(profActive, /MEMORY\.md/)
    assert.doesNotMatch(profActive, /class="file"/)
    assert.match(profActive, /IDENTITY\.md/)
    assert.match(profActive, /2 lines/)
    assert.match(profActive, /data-act="persona-wizard"/)
    assert.match(profActive, /data-act="customizations-jump" data-arg="rules" data-rule="persona:SOUL\.md"/)

    const profOther = await profile.draw(baseProfileCtx('researcher', [{ id: 'default' }, { id: 'researcher' }]))
    assert.doesNotMatch(profOther, /MEMORY\.md/)
    assert.match(profOther, /data-act="persona-wizard"/)
    assert.match(profOther, /data-act="persona-modal-edit" data-arg="SOUL\.md"/)

    // Inspector header & actions must wrap cleanly instead of crushing title/metadata to 0px or overflowing horizontally
    const appCss = readFileSync(new URL('../app.css', import.meta.url), 'utf8')
    assert.match(appCss, /\.cu-ins-head\s*\{[^}]*flex-wrap:\s*wrap;/)
    assert.match(appCss, /\.cu-ins-acts\s*\{[^}]*flex-wrap:\s*wrap;/)
})
