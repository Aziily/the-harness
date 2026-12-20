import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'

// Minimal browser DOM & storage stubs so sash.js runs directly in Node without assigning globalThis.navigator.
const store = new Map()
const cssVars = new Map()
const docListeners = new Map()
const winListeners = new Map()
let domQuery = () => []

function makeClassList(initial = []) {
    const set = new Set(initial)
    return {
        add: (...cls) => cls.forEach((c) => set.add(c)),
        remove: (...cls) => cls.forEach((c) => set.delete(c)),
        contains: (c) => set.has(c),
    }
}

globalThis.localStorage = {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => { store.set(k, String(v)) },
    removeItem: (k) => { store.delete(k) },
}
globalThis.location = { href: 'http://localhost/', search: '', pathname: '/', origin: 'http://localhost' }
globalThis.history = { replaceState() {} }
globalThis.innerWidth = 1440
globalThis.innerHeight = 900
globalThis.Event = globalThis.Event || class Event { constructor(type) { this.type = type } }
globalThis.addEventListener = (type, fn) => {
    const list = winListeners.get(type) || []
    list.push(fn)
    winListeners.set(type, list)
}
globalThis.dispatchEvent = (ev) => {
    for (const fn of winListeners.get(ev.type) || []) fn(ev)
    return true
}
globalThis.window = {
    addEventListener: globalThis.addEventListener,
    removeEventListener() {},
    dispatchEvent: globalThis.dispatchEvent,
}
globalThis.document = {
    documentElement: {
        style: {
            setProperty: (k, v) => { cssVars.set(k, String(v)) },
            removeProperty: (k) => { cssVars.delete(k) },
        },
    },
    body: { classList: makeClassList() },
    querySelectorAll: (sel) => domQuery(sel),
    querySelector: (sel) => domQuery(sel)[0] || null,
    addEventListener: (type, fn) => {
        const list = docListeners.get(type) || []
        list.push(fn)
        docListeners.set(type, list)
    },
}

const { PARTS, activeNode, limit, sashHtml, start } = await import('./sash.js')
const { prefs } = await import('./prefs.js')

function emitDoc(type, ev) {
    for (const fn of docListeners.get(type) || []) fn(ev)
}

function makeNode({ width = 232, height = 800, visible = true, selectorMatches = [], parentWidth = 1440, inSettings = false } = {}) {
    return {
        getClientRects: () => (visible ? [{ width, height }] : []),
        getBoundingClientRect: () => ({ width, height }),
        matches: (sel) => selectorMatches.some((m) => sel.includes(m)),
        closest: (sel) => (inSettings && sel.includes('.pg-settings.open') ? {} : null),
        parentElement: { getBoundingClientRect: () => ({ width: parentWidth, height }) },
    }
}

function makeSash(part, sibling) {
    const attrs = new Map()
    const cls = makeClassList(['sash'])
    return {
        dataset: { sash: part },
        classList: cls,
        previousElementSibling: sibling,
        nextElementSibling: null,
        closest: (sel) => (sel === '.sash' ? null : null),
        setPointerCapture() {},
        setAttribute: (k, v) => attrs.set(k, String(v)),
        getAttribute: (k) => attrs.get(k),
    }
}

start()

test('primary left rail has a single shared sash part (no separate settings width)', () => {
    assert.ok(PARTS.side)
    assert.equal('settings' in PARTS, false)
    assert.match(PARTS.side.of, /\.pg-settings\.open nav/)
    assert.match(PARTS.side.of, /\.pg-side/)
    assert.match(sashHtml('side'), /data-sash="side"/)
})

test('resizing from Settings sash updates unified --w-side, persists layout.side, and syncs all side sashes', () => {
    store.clear()
    cssVars.clear()
    const mainRail = makeNode({ width: 232, visible: false, selectorMatches: ['.pg-side'] })
    const settingsRail = makeNode({ width: 280, visible: true, selectorMatches: ['.pg-settings.open nav'], parentWidth: 1200, inSettings: true })
    const bgPanel = makeNode({ width: 540, visible: true, selectorMatches: ['.pg-panel'] })
    const mainSash = makeSash('side', mainRail)
    const settingsSash = makeSash('side', settingsRail)
    settingsSash.closest = (sel) => (sel === '.sash' ? settingsSash : null)

    domQuery = (sel) => {
        if (sel === PARTS.side.of) return [settingsRail, mainRail]
        if (sel === '.pg-panel') return [bgPanel]
        if (sel === '.sash[data-sash="side"]') return [mainSash, settingsSash]
        return []
    }

    // Even while main .pg-side is hidden, activeNode resolves the open Settings nav and ignores background .pg-panel.
    assert.equal(activeNode('side', settingsSash), settingsRail)
    assert.equal(limit('side', settingsSash), 440)

    // Drag Settings sash +40px -> both main sidebar and Settings share --w-side = 320px and layout.side = 320.
    emitDoc('pointerdown', { target: settingsSash, button: 0, clientX: 280, pointerId: 1, preventDefault() {} })
    emitDoc('pointermove', { clientX: 320 })
    emitDoc('pointerup', {})

    assert.equal(cssVars.get('--w-side'), '320px')
    assert.equal(prefs.get('layout.side', null), 320)
    assert.equal(mainSash.getAttribute('aria-valuenow'), '320')
    assert.equal(settingsSash.getAttribute('aria-valuenow'), '320')

    // Keyboard resize & double-click reset work identically on the unified rail.
    emitDoc('keydown', { target: settingsSash, key: 'ArrowRight', preventDefault() {} })
    assert.equal(cssVars.get('--w-side'), '296px')
    assert.equal(prefs.get('layout.side', null), 296)

    emitDoc('dblclick', { target: settingsSash })
    assert.equal(cssVars.has('--w-side'), false)
    assert.equal(prefs.get('layout.side', 'missing'), 'missing')
    assert.equal(mainSash.getAttribute('aria-valuenow'), String(PARTS.side.base))
    assert.equal(settingsSash.getAttribute('aria-valuenow'), String(PARTS.side.base))
})

test('CSS & JS layout primitives enforce single source of truth across views', () => {
    const tokens = readFileSync(new URL('../tokens.css', import.meta.url), 'utf8')
    const css = readFileSync(new URL('../app.css', import.meta.url), 'utf8')
    const appJs = readFileSync(new URL('./app.js', import.meta.url), 'utf8')
    const settingsJs = readFileSync(new URL('./settings.js', import.meta.url), 'utf8')

    // Foundational shell tokens exist in tokens.css.
    for (const token of ['--side-width:', '--side-pad-x:', '--topbar-h:', '--stage-gap:', '--stage-radius:', '--nav-item-h:', '--control-h:']) {
        assert.ok(tokens.includes(token), `tokens.css missing ${token}`)
    }

    // Main sidebar and Settings nav share the exact same width & horizontal padding rule; --w-settings is gone.
    assert.equal(css.includes('--w-settings'), false, 'app.css must not keep a separate --w-settings width')
    assert.match(css, /\.pg-side,\s*\.pg-settings nav\s*\{[^}]*width:\s*var\(--w-side,\s*var\(--side-width,\s*232px\)\)/)
    assert.match(css, /\.pg-side,\s*\.pg-settings nav\s*\{[^}]*padding:\s*6px var\(--side-pad-x,\s*8px\) 10px/)

    // Shared topbar height & elevated rounded stage rules cover all workbench views.
    assert.match(css, /\.pg-bar,\s*\.pg-panel-head,\s*\.pc-head,\s*\.cu-head,\s*\.cm-head\s*\{[^}]*height:\s*var\(--topbar-h,\s*40px\)/)
    assert.equal(css.includes('--head-h'), false, 'app.css must not keep a separate --head-h topbar height')
    assert.match(css, /\.pg-canvas,\s*\.pg-panel-stage,\s*\.pg-settings \.pane,\s*\.pc-main,\s*\.cu-body,\s*\.cm-body\s*\{[^}]*margin:\s*0 var\(--stage-gap,\s*8px\) var\(--stage-gap,\s*8px\) 0/)

    // Hiding the main sidebar only hides the main workbench sash, leaving Settings' sash interactive.
    assert.match(css, /\.app\.side-hidden \.app-body > \.sash\[data-sash="side"\]\s*\{\s*display:\s*none;\s*\}/)

    // Settings renders the unified 'side' sash and no longer uses horizontal JS transform alignment.
    assert.equal(appJs.includes("sashHtml('settings')"), false)
    assert.ok(appJs.includes("sashHtml('side')"))
    assert.equal(settingsJs.includes('back.style.transform'), false)

    // Split workbenches (Behavior Tree + Settings › Rules, Skills, Memory & Learning) share the 'custom' sash & --w-custom variable.
    assert.match(css, /\.cu-left\s*\{[^}]*width:\s*var\(--w-custom,\s*280px\)/)
    for (const rel of ['./customizations.js', './pages/rules.js', './pages/skills.js', './pages/learned.js']) {
        const src = readFileSync(new URL(rel, import.meta.url), 'utf8')
        const splitCount = (src.match(/class="cu-split(?:\s|")/g) || []).length
        const sashCount = (src.match(/sashHtml\('custom'\)/g) || []).length
        assert.equal(splitCount, 1, `${rel} must render one .cu-split workbench`)
        assert.equal(sashCount, 1, `${rel} must render the shared custom sash`)
    }
})

test('customizations split sash resizes --w-custom, persists layout.custom, and resets on double-click', () => {
    store.clear()
    cssVars.clear()
    assert.ok(PARTS.custom)
    assert.match(sashHtml('custom'), /data-sash="custom"/)

    const customLeft = makeNode({ width: 280, visible: true, selectorMatches: ['.cu-left'], parentWidth: 1000 })
    const customSash = makeSash('custom', customLeft)
    customSash.closest = (sel) => (sel === '.sash' ? customSash : null)

    domQuery = (sel) => {
        if (sel === PARTS.custom.of) return [customLeft]
        if (sel === '.sash[data-sash="custom"]') return [customSash]
        return []
    }

    assert.equal(activeNode('custom', customSash), customLeft)
    assert.equal(limit('custom', customSash), 560)

    emitDoc('pointerdown', { target: customSash, button: 0, clientX: 280, pointerId: 2, preventDefault() {} })
    emitDoc('pointermove', { clientX: 400 })
    emitDoc('pointerup', {})

    assert.equal(cssVars.get('--w-custom'), '400px')
    assert.equal(prefs.get('layout.custom', null), 400)
    assert.equal(customSash.getAttribute('aria-valuenow'), '400')

    emitDoc('dblclick', { target: customSash })
    assert.equal(cssVars.has('--w-custom'), false)
    assert.equal(prefs.get('layout.custom', 'missing'), 'missing')
    assert.equal(customSash.getAttribute('aria-valuenow'), String(PARTS.custom.base))
})
