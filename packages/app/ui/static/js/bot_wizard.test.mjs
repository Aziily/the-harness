// Regression and contract tests for bot_wizard.js Page 1 progressive disclosure,
// mode-specific fields (onboarding vs. + New Ghost Bot), and themed clone selector.
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const wizardSrcPath = path.join(__dirname, 'bot_wizard.js')

const requests = []
let globalModel = { id: 'anthropic/claude', provider: 'anthropic', model: 'claude-sonnet' }
const store = new Map()
let presetsMockHandler = null

function toCamel(k) {
    return k.replace(/-([a-z])/g, (_, ch) => ch.toUpperCase())
}

// Lightweight DOM node with HTML parser for <details>, <label>, <input>, <button>, <select>, <span>
// so openBotWizard() runs end-to-end in Node without external dependencies.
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
        this.open = false
        this.textContent = ''
        this.offsetWidth = 180
        this.offsetHeight = 34
        this.onclick = null
        this.oninput = null
        this.onchange = null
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
    get isConnected() { return true }
    setAttribute(k, v) {
        const val = String(v ?? '')
        this.attrs.set(k, val)
        if (k === 'class') this.className = val
        else if (k === 'value') this.value = val
        else if (k === 'checked') this.checked = true
        else if (k === 'hidden') this.hidden = true
        else if (k === 'disabled') this.disabled = true
        else if (k === 'open') this.open = true
        else if (k.startsWith('data-')) this.dataset[toCamel(k.slice(5))] = val
    }
    getAttribute(k) { return this.attrs.has(k) ? this.attrs.get(k) : null }
    removeAttribute(k) {
        this.attrs.delete(k)
        if (k === 'hidden') this.hidden = false
        if (k === 'disabled') this.disabled = false
        if (k === 'open') this.open = false
    }
    append(...nodes) {
        for (const n of nodes) {
            if (!n || typeof n === 'string') continue
            n.parentNode = this
            this.children.push(n)
        }
    }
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
    getBoundingClientRect() { return { left: 20, right: 200, top: 80, bottom: 114, width: 180, height: 34 } }
    addEventListener(type, fn) {
        if (!this.listeners.has(type)) this.listeners.set(type, new Set())
        this.listeners.get(type).add(fn)
    }
    removeEventListener(type, fn) { this.listeners.get(type)?.delete(fn) }
    async click() {
        const ev = { target: this, preventDefault() {} }
        if (typeof this.onclick === 'function') await this.onclick(ev)
        for (const fn of [...(this.listeners.get('click') || [])]) await fn(ev)
    }
    get innerHTML() { return this._innerHTML }
    set innerHTML(html) {
        this._innerHTML = String(html ?? '')
        this.children = []
        parseInto(this, this._innerHTML)
    }
    matches(sel) {
        sel = sel.trim()
        if (sel.startsWith('.')) return this.classList.contains(sel.slice(1))
        const attrMatch = sel.match(/^\[([a-zA-Z0-9_-]+)(?:="([^"]*)")?\]$/)
        if (attrMatch) {
            const [, k, val] = attrMatch
            if (!this.attrs.has(k)) return false
            return val === undefined ? true : this.attrs.get(k) === val
        }
        return this.tagName === sel.toUpperCase()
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
    createElement: (tag) => new MiniEl(tag),
    querySelector: (sel) => doc.body.querySelector(sel),
    querySelectorAll: (sel) => doc.body.querySelectorAll(sel),
    contains: (node) => !!node,
    addEventListener() {},
    removeEventListener() {},
}
doc.documentElement.append(doc.body)

globalThis.window = globalThis
globalThis.document = doc
globalThis.innerWidth = 1280
globalThis.innerHeight = 800
globalThis.location = { search: '', href: 'http://localhost/', origin: 'http://localhost' }
globalThis.history = { replaceState() {} }
globalThis.addEventListener = () => {}
globalThis.removeEventListener = () => {}
globalThis.localStorage = {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => { store.set(k, String(v)) },
    removeItem: (k) => { store.delete(k) },
}

globalThis.fetch = async (url, init = {}) => {
    const body = init.body ? JSON.parse(init.body) : null
    requests.push({ url: String(url), method: init.method || 'GET', body })
    const u = String(url)
    let payload = { ok: true }
    if (u.startsWith('/api/agent/presets')) {
        payload = presetsMockHandler ? presetsMockHandler(body, init.method || 'GET') : {}
    } else if (u.startsWith('/api/app/models')) payload = { models: [{ id: 'anthropic/claude', provider: 'anthropic', model: 'claude-sonnet', enabled: true }] }
    else if (u.startsWith('/api/app/elsewhere')) payload = { found: [] }
    else if (u.startsWith('/api/app/github_star')) payload = { available: true, starred: false }
    else if (u.startsWith('/api/app')) payload = { llm: globalModel }
    else if (u.startsWith('/api/agent/identity')) payload = { ok: true, id: (body && body.id) || 'cloned-bot' }
    return {
        ok: true,
        status: 200,
        statusText: 'OK',
        json: async () => payload,
        text: async () => JSON.stringify(payload),
    }
}

const { openBotWizard, openPersonalityEditor } = await import('./bot_wizard.js')
const { setLanguage } = await import('./i18n.js')
const { findDialogDismiss } = await import('./ui.js')

function makeApp() {
    return {
        identity: { id: 'default', name: 'Default' },
        identities: [
            { id: 'default', name: 'Default' },
            { id: 'helper', name: 'Helper' },
        ],
        switchIdentity: async () => {},
        reloadIdentities: async () => {},
        refresh: async () => {},
        modelHint: () => {},
    }
}

test('bot_wizard.js uses zero raw <select>/<datalist> and preserves Improvement Program copy verbatim', () => {
    const src = fs.readFileSync(wizardSrcPath, 'utf8')
    const codeOnly = src.replace(/\/\*[\s\S]*?\*\//g, '').replace(/^\s*\/\/.*$/gm, '')
    assert.doesNotMatch(codeOnly, /<select\b/, 'bot_wizard.js must use themed selectTriggerHtml/wireSelect instead of raw <select>')
    assert.doesNotMatch(codeOnly, /<datalist\b/, 'bot_wizard.js must not use raw <datalist>')
    assert.match(src, /selectTriggerHtml\(/, 'bot_wizard.js must use selectTriggerHtml for clone source selection')
    assert.match(src, /wireSelect\(/, 'bot_wizard.js must wire themed clone source selector with wireSelect')

    // Preserve exact Improvement Program copy without altering wording.
    assert.ok(src.includes('Agent 体验提升计划'))
    assert.ok(src.includes('Agent Experience Improvement Program'))
    assert.ok(src.includes('让它帮你以 GitHub 身份向此项目贡献脱敏 Issue 或 Draft PR'))
    assert.ok(src.includes('Let it contribute sanitized issues or Draft PRs to this project under your GitHub account'))
})

test('onboarding mode keeps budget & workspace primary, folds secondary limits, hides duplicate model picker, and keeps onboarding options', async () => {
    requests.length = 0
    const dlg = new MiniEl('div')
    doc.body.append(dlg)

    await openBotWizard(makeApp(), { mode: 'onboarding', existingDialog: dlg })

    assert.equal(dlg.querySelector('[data-model]'), null, 'onboarding Basics step must omit duplicate Model selector')
    const wsPath = dlg.querySelector('[data-ws-path]')
    const budget = dlg.querySelector('[data-budget]')
    const adv = dlg.querySelector('[data-bw-advanced]')
    assert.ok(wsPath, 'onboarding must keep personal space folder visible on Page 1')
    assert.ok(budget, 'onboarding must keep daily budget visible on Page 1')
    assert.ok(adv && adv.tagName === 'DETAILS', 'secondary limits must live inside collapsible <details data-bw-advanced>')
    assert.equal(adv.open, false, 'Advanced limits must be collapsed by default when empty')
    assert.equal(adv.contains(wsPath), false, 'personal space folder must stay outside Advanced limits')
    assert.equal(adv.contains(budget), false, 'daily budget must stay outside Advanced limits')
    assert.ok(adv.querySelector('[data-calls]'), 'Unpriced calls must live inside Advanced limits')
    assert.ok(adv.querySelector('[data-reserve]'), 'Reserved budget must live inside Advanced limits')
    assert.ok(adv.querySelector('[data-ws-quota]'), 'Space limit (MB) must live inside Advanced limits')

    assert.ok(dlg.querySelector('[data-improvement-program]'), 'onboarding must show Improvement Program opt-in')
    assert.ok(dlg.querySelector('[data-autostart]'), 'onboarding must show Keep working after restart opt-in')
    dlg.remove()
})

test('new bot mode shows model picker, hides onboarding-only checkboxes, auto-opens populated Advanced limits, and themes clone selector', async () => {
    requests.length = 0
    const dlg = new MiniEl('div')
    doc.body.append(dlg)

    await openBotWizard(makeApp(), {
        mode: 'new',
        existingDialog: dlg,
        initial: {
            startFrom: 'clone',
            name: 'Clone Bot',
            id: 'clone-bot',
            budget: '15',
            calls: '200',
            reserve: '2',
            workspacePath: '/tmp/ws',
            workspaceQuotaMb: '2048',
        },
    })

    assert.ok(dlg.querySelector('[data-model]'), '+ New Ghost Bot must keep Model selector')
    assert.equal(dlg.querySelector('[data-improvement-program]'), null, '+ New Ghost Bot must omit Improvement Program checkbox')
    assert.equal(dlg.querySelector('[data-autostart]'), null, '+ New Ghost Bot must omit Keep working after restart checkbox')

    const adv = dlg.querySelector('[data-bw-advanced]')
    assert.ok(adv && adv.open === true, 'Advanced limits must auto-open when secondary limits are pre-populated')

    const cloneBtn = dlg.querySelector('[data-clone-src]')
    assert.ok(cloneBtn && cloneBtn.tagName === 'BUTTON', 'clone source must render as themed button trigger')
    assert.ok(cloneBtn.classList.contains('select-btn'), 'clone source button must carry .select-btn class')
    assert.equal(dlg.querySelector('select'), null, 'wizard dialog must render zero raw <select> elements')

    // Simulate selecting second identity via wireSelect controller / dataset update and submitting Clone.
    cloneBtn.dataset.value = 'helper'
    const primaryBtn = dlg.querySelector('[data-primary]')
    await primaryBtn.click()
    await new Promise((ok) => setTimeout(ok, 0))

    const postReq = requests.find((r) => r.url === '/api/agent/identity' && r.method === 'POST')
    assert.ok(postReq, 'expected POST /api/agent/identity on clone submit')
    assert.equal(postReq.body.action, 'new')
    assert.equal(postReq.body.from, 'helper')
    assert.equal(postReq.body.daily_budget, 15)
    assert.equal(postReq.body.daily_calls, 200)
    assert.equal(postReq.body.reserve, 2)
    assert.equal(postReq.body.workspace_path, '/tmp/ws')
    assert.equal(postReq.body.workspace_quota_mb, 2048)
    assert.equal(postReq.body.improvement_program, false)
    assert.equal('autostart' in postReq.body, false)
    dlg.remove()
})

test('bot_wizard renders [data-cancel] on Pages 1, 2, and 3, resolves via findDialogDismiss, and cancels cleanly from Page 2/3', async () => {
    // 1. Onboarding mode: every page renders [data-cancel] ("Later"), Pages 2/3 group navigation right with .bw-push[data-back],
    //    and clicking [data-cancel] on Page 3 posts /api/app/onboarded + calls modelHint() without creating an identity.
    requests.length = 0
    let hintCalls = 0
    const appOnboard = makeApp()
    appOnboard.modelHint = () => { hintCalls += 1 }
    const dlg1 = new MiniEl('div')
    doc.body.append(dlg1)

    await openBotWizard(appOnboard, { mode: 'onboarding', existingDialog: dlg1 })
    const p1Cancel = dlg1.querySelector('[data-cancel]')
    assert.ok(p1Cancel, 'Page 1 must render [data-cancel]')
    assert.equal(findDialogDismiss(dlg1), p1Cancel, 'findDialogDismiss must resolve to Page 1 [data-cancel]')

    // Advance to Page 2
    await dlg1.querySelector('[data-primary]').click()
    await new Promise((ok) => setTimeout(ok, 0))
    const p2Cancel = dlg1.querySelector('[data-cancel]')
    const p2Back = dlg1.querySelector('[data-back]')
    assert.ok(p2Cancel, 'Page 2 must render [data-cancel]')
    assert.ok(p2Back && p2Back.classList.contains('bw-push'), 'Page 2 [data-back] must carry .bw-push to right-align navigation')
    assert.equal(findDialogDismiss(dlg1), p2Cancel, 'findDialogDismiss must resolve to Page 2 [data-cancel]')

    // Advance to Page 3 via Skip to SOUL.md
    await dlg1.querySelector('[data-skip]').click()
    await new Promise((ok) => setTimeout(ok, 0))
    const p3Cancel = dlg1.querySelector('[data-cancel]')
    const p3Back = dlg1.querySelector('[data-back]')
    assert.ok(p3Cancel, 'Page 3 must render [data-cancel]')
    assert.ok(p3Back && p3Back.classList.contains('bw-push'), 'Page 3 [data-back] must carry .bw-push to right-align navigation')
    assert.equal(findDialogDismiss(dlg1), p3Cancel, 'findDialogDismiss must resolve to Page 3 [data-cancel]')

    // Cancel from Page 3 in onboarding mode
    requests.length = 0
    await p3Cancel.click()
    await new Promise((ok) => setTimeout(ok, 0))
    assert.ok(requests.some((r) => r.url === '/api/app/onboarded' && r.method === 'POST'), 'onboarding Page 3 cancel must post /api/app/onboarded')
    assert.equal(requests.some((r) => r.url === '/api/agent/identity'), false, 'onboarding cancel must not post /api/agent/identity')
    assert.equal(hintCalls, 1, 'onboarding Page 3 cancel must call app.modelHint()')
    dlg1.remove()

    // 2. New bot mode: cancel from Page 2 posts neither /api/app/onboarded nor /api/agent/identity.
    requests.length = 0
    const dlg2 = new MiniEl('div')
    doc.body.append(dlg2)
    await openBotWizard(makeApp(), {
        mode: 'new',
        existingDialog: dlg2,
        initial: { name: 'Scout', id: 'scout' },
    })
    await dlg2.querySelector('[data-primary]').click()
    await new Promise((ok) => setTimeout(ok, 0))
    const newP2Cancel = dlg2.querySelector('[data-cancel]')
    assert.ok(newP2Cancel, 'new-bot Page 2 must render [data-cancel]')
    assert.equal(findDialogDismiss(dlg2), newP2Cancel)

    requests.length = 0
    await newP2Cancel.click()
    await new Promise((ok) => setTimeout(ok, 0))
    assert.equal(requests.some((r) => r.url === '/api/app/onboarded'), false, 'new-bot cancel must not post /api/app/onboarded')
    assert.equal(requests.some((r) => r.url === '/api/agent/identity'), false, 'new-bot cancel must not post /api/agent/identity')
    dlg2.remove()
})

test('new bot wizard labels an unavailable global fallback Not set', async () => {
    const before = globalModel
    const dlg = new MiniEl('div')
    doc.body.append(dlg)
    setLanguage('en')
    try {
        globalModel = { provider: 'openrouter', model: 'deepseek/deepseek-v4.1-flash', ready: false }
        await openBotWizard(makeApp(), { mode: 'new', existingDialog: dlg })
        const picker = dlg.querySelector('[data-model]')
        assert.ok(picker)
        assert.match(dlg.innerHTML, /Follow global default \(Not set\)/)
        assert.doesNotMatch(dlg.innerHTML, /DeepSeek/)
    } finally {
        globalModel = before
        dlg.remove()
    }
})

test('openPersonalityEditor edits detected standard/mixed SOUL.md directly and preserves custom lines', async () => {
    requests.length = 0
    presetsMockHandler = (body, method) => {
        if (method === 'GET') return {}
        if (body && body.action === 'inspect') {
            return {
                identity: 'helper',
                name: 'Helper',
                status: 'mixed',
                detected: true,
                needs_normalize: false,
                has_custom_lines: true,
                lang: 'en',
                detected_name: 'Helper',
                spec: {
                    proactive_mode: 'quiet',
                    base_style: 'professional',
                    characteristics: { warmth: 'default', length: 'less', pushback: 'more', emoji: 'default' },
                    traits: ['rigorous'],
                },
                custom_lines: ['Always run unit tests.'],
                custom_text: 'Always run unit tests.',
                body_text: 'You are Helper.\n- Reserved...\n\nAlways run unit tests.',
            }
        }
        if (body && body.action === 'synthesize') {
            return { soul: 'Synthesized' + (body.custom_text ? `\n\n${body.custom_text}` : '') }
        }
        if (body && body.action === 'apply') {
            return { ok: true, identity: body.identity, proactive: 'on' }
        }
        return {}
    }

    let savedCalls = 0
    const dlg = new MiniEl('div')
    doc.body.append(dlg)
    await openPersonalityEditor(makeApp(), {
        identityId: 'helper',
        identityName: 'Helper',
        existingDialog: dlg,
        onSaved: () => { savedCalls += 1 },
    })

    // Pre-selected from detected spec + custom line notice + Normalize option
    assert.equal(dlg.querySelector('[data-pro="quiet"]').classList.contains('on'), true)
    assert.equal(dlg.querySelector('[data-style="professional"]').classList.contains('on'), true)
    assert.equal(dlg.querySelector('[data-tag="rigorous"]').classList.contains('on'), true)
    assert.ok(dlg.querySelector('[data-start-normalize]'), 'mixed SOUL.md must offer Normalize… link')
    assert.equal(findDialogDismiss(dlg), dlg.querySelector('[data-cancel]'))

    // Change base style and click Save
    await dlg.querySelector('[data-style="candid"]').click()
    await dlg.querySelector('[data-save]').click()
    await new Promise((ok) => setTimeout(ok, 0))

    const applyReq = requests.find((r) => r.url === '/api/agent/presets' && r.body && r.body.action === 'apply')
    assert.ok(applyReq, 'expected POST /api/agent/presets action=apply')
    assert.equal(applyReq.body.identity, 'helper')
    assert.equal(applyReq.body.spec.base_style, 'candid')
    assert.equal(applyReq.body.spec.proactive_mode, 'quiet')
    assert.equal(applyReq.body.normalize, false)
    assert.equal(applyReq.body.keep_custom, true)
    assert.equal(savedCalls, 1)
    presetsMockHandler = null
    dlg.remove()
})

test('openPersonalityEditor gates custom SOUL.md and requires double-check confirmation before normalizing', async () => {
    requests.length = 0
    presetsMockHandler = (body, method) => {
        if (method === 'GET') return {}
        if (body && body.action === 'inspect') {
            return {
                identity: 'custom-bot',
                name: 'Pirate',
                status: 'custom',
                detected: false,
                needs_normalize: true,
                has_custom_lines: true,
                lang: 'en',
                detected_name: '',
                spec: {
                    proactive_mode: 'off',
                    base_style: 'default',
                    characteristics: { warmth: 'default', length: 'default', pushback: 'default', emoji: 'less' },
                    traits: [],
                },
                custom_lines: ['You are a pirate captain.', 'Ahoy!'],
                custom_text: 'You are a pirate captain.\nAhoy!',
                body_text: 'You are a pirate captain.\nAhoy!',
            }
        }
        if (body && body.action === 'synthesize') {
            const core = `You are Pirate.\n- ${body.spec.base_style}`
            return { soul: body.custom_text ? `${core}\n\n${body.custom_text}` : core }
        }
        if (body && body.action === 'apply') {
            return { ok: true, identity: body.identity }
        }
        return {}
    }

    let rawOpened = 0
    let savedCalls = 0
    const dlg = new MiniEl('div')
    doc.body.append(dlg)

    // 1. Custom gate opens first (no option buttons yet, zero writes)
    await openPersonalityEditor(makeApp(), {
        identityId: 'custom-bot',
        identityName: 'Pirate',
        existingDialog: dlg,
        onOpenRaw: () => { rawOpened += 1 },
        onSaved: () => { savedCalls += 1 },
    })
    assert.ok(dlg.querySelector('[data-current-soul]'), 'custom gate must show current SOUL.md preview')
    assert.equal(dlg.querySelector('[data-style="candid"]'), null, 'custom gate must not show style options until Normalize is chosen')
    assert.equal(findDialogDismiss(dlg), dlg.querySelector('[data-cancel]'))

    // Clicking Edit SOUL.md triggers onOpenRaw with zero apply calls
    await dlg.querySelector('[data-open-raw]').click()
    assert.equal(rawOpened, 1)
    assert.equal(requests.some((r) => r.body && r.body.action === 'apply'), false)

    // 2. Re-open and walk through Normalize Step 1 (Options) -> Step 2 (Confirm)
    await openPersonalityEditor(makeApp(), {
        identityId: 'custom-bot',
        identityName: 'Pirate',
        existingDialog: dlg,
        onSaved: () => { savedCalls += 1 },
    })
    await dlg.querySelector('[data-start-normalize]').click()
    assert.ok(dlg.querySelector('[data-style="candid"]'), 'Normalize Step 1 must render style options')
    await dlg.querySelector('[data-style="candid"]').click()
    await dlg.querySelector('[data-review]').click()
    await new Promise((ok) => setTimeout(ok, 0))

    // Step 2: Before vs After shown; Replace button is DISABLED until confirmation checkbox is checked
    assert.ok(dlg.querySelector('[data-before-soul]'), 'Confirm step must display current SOUL.md')
    const normArea = dlg.querySelector('[data-norm-soul]')
    assert.ok(normArea && normArea.textContent.includes('candid'))
    const replaceBtn = dlg.querySelector('[data-confirm-replace]')
    const ackEl = dlg.querySelector('[data-norm-ack]')
    assert.equal(replaceBtn.disabled, true, 'Replace SOUL.md button must start disabled until confirmed')

    // Clicking disabled replace button must NOT submit
    await replaceBtn.click()
    await new Promise((ok) => setTimeout(ok, 0))
    assert.equal(requests.some((r) => r.body && r.body.action === 'apply'), false, 'unconfirmed click must not submit apply')

    // Toggling Keep custom lines updates the preview textarea
    const keepEl = dlg.querySelector('[data-norm-keep]')
    keepEl.checked = true
    await keepEl.onchange()
    assert.ok(normArea.value.includes('You are a pirate captain.'), 'checking keep custom must preserve custom lines in preview')
    keepEl.checked = false
    await keepEl.onchange()
    assert.equal(normArea.value.includes('You are a pirate captain.'), false)

    // Check confirmation box -> enables Replace SOUL.md -> submits with confirm_overwrite=true
    ackEl.checked = true
    ackEl.onchange()
    assert.equal(replaceBtn.disabled, false, 'checking confirmation must enable Replace SOUL.md button')
    await replaceBtn.click()
    await new Promise((ok) => setTimeout(ok, 0))

    const applyReq = requests.find((r) => r.url === '/api/agent/presets' && r.body && r.body.action === 'apply')
    assert.ok(applyReq, 'confirmed normalize must POST action=apply')
    assert.equal(applyReq.body.normalize, true)
    assert.equal(applyReq.body.confirm_overwrite, true)
    assert.equal(applyReq.body.keep_custom, false)
    assert.equal(savedCalls, 1)
    presetsMockHandler = null
    dlg.remove()
})
