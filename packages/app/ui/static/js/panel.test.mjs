import test from 'node:test'
import assert from 'node:assert/strict'

// Minimal DOM / Web API harness for panel.js (Node 24+: never assign globalThis.navigator)
function makeClassList(initial = []) {
    const set = new Set(initial)
    return {
        add: (...names) => names.forEach((n) => set.add(n)),
        remove: (...names) => names.forEach((n) => set.delete(n)),
        toggle: (n, force) => {
            if (force === undefined) {
                if (set.has(n)) { set.delete(n); return false }
                set.add(n); return true
            }
            if (force) set.add(n); else set.delete(n)
            return !!force
        },
        contains: (n) => set.has(n),
    }
}

function makeEl(tag = 'div', cls = '') {
    let html = ''
    const attrs = new Map()
    const listeners = new Map()
    const children = []
    let focused = false
    const el = {
        tagName: tag.toUpperCase(),
        className: cls,
        classList: makeClassList(cls ? cls.split(/\s+/).filter(Boolean) : []),
        dataset: {},
        style: {},
        hidden: false,
        scrollTop: 0,
        parentNode: null,
        children,
        htmlWrites: [],
        get innerHTML() { return html },
        set innerHTML(val) {
            html = String(val ?? '')
            el.htmlWrites.push(html)
            el._subEls.clear()
        },
        _subEls: new Map(),
        setAttribute(k, v) { attrs.set(k, String(v)) },
        getAttribute(k) { return attrs.get(k) ?? null },
        removeAttribute(k) { attrs.delete(k) },
        addEventListener(type, fn) {
            if (!listeners.has(type)) listeners.set(type, [])
            listeners.get(type).push(fn)
        },
        appendChild(child) {
            child.parentNode = el
            children.push(child)
            return child
        },
        removeChild(child) {
            const idx = children.indexOf(child)
            if (idx >= 0) children.splice(idx, 1)
            child.parentNode = null
            return child
        },
        append(...nodes) {
            for (const n of nodes) if (n && typeof n === 'object') el.appendChild(n)
        },
        remove() {
            if (el.parentNode) el.parentNode.removeChild(el)
        },
        focus() { focused = true; document.activeElement = el },
        get _focused() { return focused },
        querySelector(sel) {
            if (sel === '.pg-panel-head') return el._head || null
            if (sel === '.pg-pane') return el._pane || null
            if (sel === '.sp-home-body') {
                if (!html.includes('sp-home-body')) return null
                if (!el._subEls.has('.sp-home-body')) {
                    const body = makeEl('div', 'sp-home-body')
                    const m = html.match(/<div class="sp-home-body">([\s\S]*)<\/div><\/div><\/div>$/)
                    if (m) body.innerHTML = m[1]
                    body.htmlWrites = []
                    const origDesc = Object.getOwnPropertyDescriptor(body, 'innerHTML')
                    Object.defineProperty(body, 'innerHTML', {
                        get: () => origDesc.get.call(body),
                        set: (v) => {
                            origDesc.set.call(body, v)
                            html = html.replace(
                                /<div class="sp-home-body">[\s\S]*<\/div><\/div><\/div>$/,
                                `<div class="sp-home-body">${v}</div></div></div>`,
                            )
                        },
                    })
                    el._subEls.set('.sp-home-body', body)
                }
                return el._subEls.get('.sp-home-body')
            }
            if (sel === '.sp-search-in') {
                if (!html.includes('sp-search-in')) return null
                if (!el._subEls.has('.sp-search-in')) el._subEls.set('.sp-search-in', makeEl('input', 'sp-search-in'))
                return el._subEls.get('.sp-search-in')
            }
            if (sel === '.br-url') {
                if (!html.includes('br-url')) return null
                if (!el._subEls.has('.br-url')) el._subEls.set('.br-url', makeEl('input', 'br-url'))
                return el._subEls.get('.br-url')
            }
            if (sel === '[data-host]') {
                if (!el._subEls.has('[data-host]')) el._subEls.set('[data-host]', makeEl('div', 'term-host'))
                return el._subEls.get('[data-host]')
            }
            if (sel === '[data-log]') {
                if (!el._subEls.has('[data-log]')) el._subEls.set('[data-log]', makeEl('div', 'term-log'))
                return el._subEls.get('[data-log]')
            }
            if (sel === '[data-meta]') {
                if (!el._subEls.has('[data-meta]')) el._subEls.set('[data-meta]', makeEl('span', 'term-meta'))
                return el._subEls.get('[data-meta]')
            }
            if (sel === '.term-in') {
                if (!el._subEls.has('.term-in')) el._subEls.set('.term-in', makeEl('input', 'term-in'))
                return el._subEls.get('.term-in')
            }
            if (sel === 'pre') {
                if (!el._subEls.has('pre')) el._subEls.set('pre', makeEl('pre', 'term'))
                return el._subEls.get('pre')
            }
            return null
        },
        querySelectorAll() { return [] },
    }
    return el
}

const storageMap = new Map()
const mainEl = makeEl('div', 'pg-main')
const headEl = makeEl('div', 'pg-panel-head')
const paneEl = makeEl('div', 'pg-pane')
const panelEl = makeEl('section', 'pg-panel')
panelEl._head = headEl
panelEl._pane = paneEl
const ovFloatEl = makeEl('div', 'pg-ov-float')
const termDrawerEl = makeEl('div', 'pg-term-drawer')
const bodyEl = makeEl('body')

globalThis.window = {
    innerWidth: 1400,
    innerHeight: 900,
    addEventListener() {},
}
globalThis.location = { search: '?token=test-token', href: 'http://127.0.0.1:8781/?token=test-token' }
globalThis.history = { replaceState() {} }
globalThis.sessionStorage = {
    getItem: () => null,
    setItem() {},
}
globalThis.localStorage = {
    getItem: (k) => (storageMap.has(k) ? storageMap.get(k) : null),
    setItem: (k, v) => { storageMap.set(k, String(v)) },
    removeItem: (k) => { storageMap.delete(k) },
}
globalThis.matchMedia = () => ({ matches: true, addEventListener() {} })
globalThis.requestAnimationFrame = (fn) => { fn(); return 1 }
globalThis.getComputedStyle = () => ({ getPropertyValue: () => '' })
globalThis.document = {
    body: bodyEl,
    documentElement: makeEl('html'),
    activeElement: null,
    createElement: (tag) => makeEl(tag),
    querySelector(sel) {
        if (sel === '.pg-main') return mainEl
        if (sel === '.pg-panel') return panelEl
        if (sel === '.pg-ov-float') return ovFloatEl
        if (sel === '.pg-term-drawer') return termDrawerEl
        if (sel === '.pg-pane .sp-search-in') return paneEl.querySelector('.sp-search-in')
        if (sel === '.pg-pane .br-url') return paneEl.querySelector('.br-url')
        return null
    },
    querySelectorAll: () => [],
}

// Track live EventSource instances to assert HTTP/1.1 connection pool hygiene.
const eventSources = []
class FakeEventSource {
    constructor(url) {
        this.url = url
        this.closed = false
        this.listeners = new Map()
        this.onmessage = null
        eventSources.push(this)
    }
    addEventListener(type, fn) {
        if (!this.listeners.has(type)) this.listeners.set(type, [])
        this.listeners.get(type).push(fn)
    }
    emit(data) {
        if (!this.closed && this.onmessage) this.onmessage({ data: JSON.stringify(data) })
    }
    close() {
        this.closed = true
    }
}
globalThis.EventSource = FakeEventSource

let fetchHandler = async () => ({ ok: true, status: 200, json: async () => ({}), text: async () => '{}' })
globalThis.fetch = (url, opts) => fetchHandler(String(url), opts || {})

const panel = await import('./panel.js')

function makeApp(chat = 'chat-1') {
    return {
        identity: { id: 'gemini' },
        chat,
        records: { [chat]: [] },
        isDraft: () => false,
        updateWorkspaceStats() {},
    }
}

function deferred() {
    let resolve
    const promise = new Promise((r) => { resolve = r })
    return { promise, resolve }
}

test('switching to already-open tabs and opening newtab never flashes loading when cached or local', async () => {
    const app = makeApp('chat-cache-test')
    const overviewSnap = {
        identity: 'gemini',
        chat: 'chat-cache-test',
        workspace: { project: 'harness-policy', is_git: true, dirty_count: 1 },
        tools: [
            { id: 'changes', label: 'Review', available: true, badge: 1 },
            { id: 'files', label: 'Files', available: true },
            { id: 'terminal', label: 'Terminal', available: true },
            { id: 'plugins', label: 'Plugins', available: true },
        ],
        artifacts: [],
        pull_requests: [],
        background_tasks: [],
        goals: [],
    }
    let slowOverview = null
    let slowFiles = null
    let slowChanges = null
    fetchHandler = async (url) => {
        if (url.startsWith('/api/app/overview')) {
            if (slowOverview) await slowOverview.promise
            return { ok: true, status: 200, json: async () => overviewSnap }
        }
        if (url.startsWith('/api/app/place_tree')) {
            if (slowFiles) await slowFiles.promise
            return { ok: true, status: 200, json: async () => ({ folder: 'harness-policy', root: '/repo', entries: [{ name: 'README.md', path: 'README.md', dir: false }] }) }
        }
        if (url.startsWith('/api/app/place_changes')) {
            if (slowChanges) await slowChanges.promise
            return { ok: true, status: 200, json: async () => ({ folder: 'harness-policy', branch: 'main', files: [{ path: 'a.js', status: 'M', added: 1, removed: 0, diff: '+hi' }] }) }
        }
        return { ok: true, status: 200, json: async () => ({}) }
    }

    // Warm overview, files, and changes caches once
    panel.open(app, 'home')
    await new Promise((r) => setTimeout(r, 10))
    panel.open(app, 'files')
    await new Promise((r) => setTimeout(r, 10))
    panel.open(app, 'changes')
    await new Promise((r) => setTimeout(r, 10))
    panel.open(app, 'browser')
    await new Promise((r) => setTimeout(r, 10))

    // Now make backend slow/pending — switching to any already-open tab or opening newtab must render immediately with ZERO loading spinner
    slowOverview = deferred()
    slowFiles = deferred()
    slowChanges = deferred()

    paneEl.htmlWrites = []
    panel.openNewTab(app, { focusInput: true })
    assert.equal(paneEl.htmlWrites.some((h) => h.includes('st-load')), false, 'newtab must render cached overview immediately without loading spinner')
    assert.ok(paneEl.innerHTML.includes('sp-search-in'), 'newtab renders search launcher immediately')
    const searchEl = paneEl.querySelector('.sp-search-in')
    assert.equal(searchEl._focused, true, 'newtab focuses search input immediately without waiting for network')

    // Complete background overview refresh: must patch .sp-home-body in-place without wiping search input
    const writesBeforeRefresh = paneEl.htmlWrites.length
    slowOverview.resolve()
    await new Promise((r) => setTimeout(r, 10))
    assert.equal(paneEl.htmlWrites.length, writesBeforeRefresh, 'background overview refresh updates .sp-home-body without replacing whole pane')

    // Switch back to already-open files tab while /api/app/place_tree is pending
    paneEl.htmlWrites = []
    panel.activateTab(app, 'files')
    assert.equal(paneEl.htmlWrites.some((h) => h.includes('st-load')), false, 'already-open files tab must not flash loading')
    assert.ok(paneEl.innerHTML.includes('README.md'), 'already-open files tab renders cached tree immediately')

    // Switch back to already-open changes tab while /api/app/place_changes is pending
    paneEl.htmlWrites = []
    panel.activateTab(app, 'changes')
    assert.equal(paneEl.htmlWrites.some((h) => h.includes('st-load')), false, 'already-open changes tab must not flash loading')
    assert.ok(paneEl.innerHTML.includes('a.js'), 'already-open changes tab renders cached diff immediately')

    // Switch back to already-open browser tab (find its br_* id from head HTML)
    const brMatch = headEl.innerHTML.match(/data-tab-id="(br_\d+)"/)
    assert.ok(brMatch, 'browser tab exists in header')
    paneEl.htmlWrites = []
    panel.activateTab(app, brMatch[1])
    assert.equal(paneEl.htmlWrites.some((h) => h.includes('st-load')), false, 'already-open browser tab must never show loading')
    assert.ok(paneEl.innerHTML.includes('br-bar'), 'browser tab renders synchronously')

    // Clicking the already-active tab again is a no-op
    paneEl.htmlWrites = []
    panel.activateTab(app, brMatch[1])
    assert.equal(paneEl.htmlWrites.length, 0, 're-clicking the active tab must not rebuild DOM')

    slowFiles.resolve()
    slowChanges.resolve()
})

test('workspace PDF previews are scoped to the local project and can open in the default app', async () => {
    const app = makeApp('__draft_pdf__')
    app.chatScope = () => ({ place: 'my-project' })
    const path = 'docs/report & notes.pdf'
    const fullPath = `/project/${path}`
    let ssh = false
    let hasFullPath = true
    let mime = 'application/pdf'
    let opened = null
    fetchHandler = async (url, opts) => {
        if (url.startsWith('/api/app/place_file')) {
            return { ok: true, json: async () => ({ path, full_path: hasFullPath ? fullPath : '', mime, ssh, binary: true, size: 100 }) }
        }
        if (url === '/api/app/open_path') opened = { method: opts.method, body: JSON.parse(opts.body) }
        return { ok: true, json: async () => ({}), text: async () => '{}' }
    }
    await panel.openFile(app, path)
    const src = paneEl.innerHTML.match(/<iframe class="fv-pdf" src="([^"]+)"/)[1]
    const url = new URL(src.replaceAll('&amp;', '&'), location.href)
    assert.equal(url.pathname, '/api/app/place_file')
    assert.deepEqual(Object.fromEntries(url.searchParams), { identity: 'gemini', place: 'my-project', path, raw: '1', token: 'test-token' })
    assert.match(paneEl.innerHTML, /data-fv="open"/)
    assert.match(paneEl.innerHTML, /data-act="reveal-local-path" aria-label="Reveal in file manager"[^>]*data-arg="\/project\/docs\/report &amp; notes\.pdf"/)
    await paneEl.onclick({ target: { closest: () => ({ dataset: { fv: 'open', full: fullPath } }) } })
    assert.deepEqual(opened, { method: 'POST', body: { path: fullPath } })

    mime = 'application/octet-stream'
    await panel.openFile(app, path)
    assert.match(paneEl.innerHTML, /st-empty.*data-fv="open"/s)
    ssh = true
    mime = 'application/pdf'
    await panel.openFile(app, path)
    assert.doesNotMatch(paneEl.innerHTML, /fv-pdf|data-fv="open"|data-act="reveal-local-path"/)

    ssh = false
    hasFullPath = false
    await panel.openFile(app, path)
    assert.doesNotMatch(paneEl.innerHTML, /data-act="reveal-local-path"/)
})

test('artifact headers reveal local paths and show copy only for text artifacts', async () => {
    const app = makeApp('chat-artifact-toolbar')
    const fixtures = {
        'clip.mov': { mime: 'application/octet-stream', copy: null },
        'still': { mime: 'IMAGE/PNG', copy: null },
        'wave': { is_video: true, copy: null },
        'widget.html': { mime: 'text/html', copy: 'Copy HTML' },
        'report.md': { mime: 'text/markdown', copy: 'Copy Markdown' },
        'pathless.mp4': { mime: 'video/mp4', copy: null, pathless: true },
    }
    fetchHandler = async (url) => {
        const name = new URL(url, location.href).searchParams.get('name')
        const { copy, pathless, ...data } = fixtures[name] || {}
        return {
            ok: true,
            status: 200,
            json: async () => ({
                ...data,
                name,
                ...(pathless ? {} : { path: '/artifacts/' + name }),
                text: '<h1>Report</h1>',
            }),
        }
    }

    for (const [name, { copy, pathless }] of Object.entries(fixtures)) {
        await panel.openArtifact(app, name)
        if (copy) {
            assert.ok(headEl.innerHTML.includes('data-act="artifact-copy" aria-label="' + copy + '"'))
        } else {
            assert.doesNotMatch(headEl.innerHTML, /data-act="artifact-copy"/)
        }
        assert.match(paneEl.innerHTML, /data-artifact-view/)
        if (pathless) {
            assert.doesNotMatch(headEl.innerHTML, /data-act="reveal-local-path"/)
        } else {
            assert.match(headEl.innerHTML, /data-act="reveal-local-path" aria-label="Reveal in file manager"/)
            assert.ok(headEl.innerHTML.includes('data-arg="/artifacts/' + name + '"'))
        }
    }
})

test('file context follows the active workspace before its file tree is loaded', async () => {
    const app = makeApp('chat-local-path-context')
    app.workspaceStats = { [app.chat]: { folder: '/project/worktree', ssh: false } }
    assert.equal(panel.getContextInfo(app).fileRoot, '/project/worktree')
    assert.equal(panel.getContextInfo(app).fileSsh, false)

    fetchHandler = async (url) => {
        if (url.startsWith('/api/app/place_changes')) {
            return {
                ok: true,
                json: async () => ({ folder: 'worktree', root: '/project/changes', files: [] }),
            }
        }
        return { ok: true, json: async () => ({}) }
    }
    panel.open(app, 'changes')
    await panel.render(app)
    assert.equal(panel.getContextInfo(app).diffRoot, '/project/changes')
    assert.equal(panel.getContextInfo(app).diffSsh, false)

    app.chat = 'chat-ssh-path-context'
    app.row = () => ({ place: 'ssh-place' })
    app.life = { places: [{ kind: 'ssh', id: 'ssh-place' }] }
    assert.equal(panel.getContextInfo(app).fileRoot, '')
    assert.equal(panel.getContextInfo(app).fileSsh, true)
    assert.equal(panel.getContextInfo(app).diffRoot, '')
    assert.equal(panel.getContextInfo(app).diffSsh, true)
})

test('workspace markdown, html, svg default to preview with source toggle and line jump switches to source', async () => {
    const app = makeApp('chat-preview-test')
    app.chatScope = () => ({ place: 'my-project' })
    const files = {
        'README.md': {
            path: 'README.md', name: 'README.md', full_path: '/project/README.md',
            mime: 'text/markdown', language: 'markdown', binary: false, size: 42, lines: 3,
            text: '# Hello\n\nParagraph line',
        },
        'demo.html': {
            path: 'demo.html', name: 'demo.html', full_path: '/project/demo.html',
            mime: 'text/html', language: 'html', binary: false, size: 36, lines: 1,
            text: '<h1>Hi</h1><script>1</script>',
        },
        'logo.svg': {
            path: 'logo.svg', name: 'logo.svg', full_path: '/project/logo.svg',
            mime: 'image/svg+xml', language: 'xml', binary: false, size: 40, lines: 1,
            text: '<svg xmlns="http://www.w3.org/2000/svg"><circle r="5"/></svg>',
        },
        'shot.png': {
            path: 'shot.png', name: 'shot.png', full_path: '/project/shot.png',
            mime: 'image/png', language: '', binary: true, size: 128, lines: 0, text: '',
        },
        'fallback.PNG': {
            path: 'fallback.PNG', name: 'fallback.PNG', full_path: '/project/fallback.PNG',
            mime: 'application/octet-stream', language: '', binary: true, size: 64, lines: 0, text: '',
        },
        'clip.mp4': {
            path: 'clip.mp4', name: 'clip.mp4', full_path: '/project/clip.mp4',
            mime: 'video/mp4', language: '', binary: true, size: 2048, lines: 0, text: '',
        },
        'voice.mp3': {
            path: 'voice.mp3', name: 'voice.mp3', full_path: '/project/voice.mp3',
            mime: 'audio/mpeg', language: '', binary: true, size: 512, lines: 0, text: '',
        },
        'ssh.png': {
            path: 'ssh.png', name: 'ssh.png', full_path: 'ssh://box:ssh.png', ssh: true,
            mime: 'image/png', language: '', binary: true, size: 128, lines: 0, text: '',
        },
        'main.py': {
            path: 'main.py', name: 'main.py', full_path: '/project/main.py',
            mime: 'text/x-python', language: 'python', binary: false, size: 12, lines: 1,
            text: 'print(1)',
        },
    }
    fetchHandler = async (url) => {
        if (url.startsWith('/api/app/place_file')) {
            const parsed = new URL(url, location.href)
            const p = parsed.searchParams.get('path')
            return { ok: true, status: 200, json: async () => files[p] }
        }
        return { ok: true, status: 200, json: async () => ({}) }
    }

    // Markdown defaults to preview with toggle
    await panel.openFile(app, 'README.md')
    assert.match(paneEl.innerHTML, /class="art-view md fv-md"/)
    assert.match(paneEl.innerHTML, /data-fv="mode" data-mode="preview" class="on"/)
    assert.doesNotMatch(paneEl.innerHTML, /class="fv-code"/)

    // Toggle to source and back to preview
    await paneEl.onclick({ target: { closest: () => ({ dataset: { fv: 'mode', mode: 'source' } }) } })
    assert.match(paneEl.innerHTML, /class="fv-code"/)
    assert.match(paneEl.innerHTML, /data-fv="mode" data-mode="source" class="on"/)
    await paneEl.onclick({ target: { closest: () => ({ dataset: { fv: 'mode', mode: 'preview' } }) } })
    assert.match(paneEl.innerHTML, /class="art-view md fv-md"/)

    // Explicit line jump switches Markdown to source and highlights target line
    await panel.openFile(app, 'README.md', 3)
    assert.match(paneEl.innerHTML, /class="fv-code"/)
    assert.match(paneEl.innerHTML, /fv-line fv-line-hl" data-line="3"/)

    // HTML defaults to sandboxed srcdoc iframe without allow-same-origin
    await panel.openFile(app, 'demo.html')
    assert.match(paneEl.innerHTML, /<iframe class="fv-html fv-preview" sandbox="allow-scripts"/)
    assert.doesNotMatch(paneEl.innerHTML, /allow-same-origin/)
    await paneEl.onclick({ target: { closest: () => ({ dataset: { fv: 'mode', mode: 'source' } }) } })
    assert.match(paneEl.innerHTML, /class="fv-code"/)

    // SVG renders safely inside <img> data URL (never raw inline <svg>) and toggles to source
    await panel.openFile(app, 'logo.svg')
    assert.match(paneEl.innerHTML, /<img class="fv-img" src="data:image\/svg\+xml;charset=utf-8,/)
    assert.doesNotMatch(paneEl.innerHTML, /<circle/)
    await paneEl.onclick({ target: { closest: () => ({ dataset: { fv: 'mode', mode: 'source' } }) } })
    assert.match(paneEl.innerHTML, /class="fv-code"/)

    // Local raster image renders <img> via raw place_file URL; SSH image falls back to binary empty state
    await panel.openFile(app, 'shot.png')
    assert.match(paneEl.innerHTML, /<img class="fv-img" src="\/api\/app\/place_file\?[^"]*raw=1/)
    assert.doesNotMatch(paneEl.innerHTML, /data-fv="mode"/)
    // Extension fallback still previews when MIME is octet-stream
    await panel.openFile(app, 'fallback.PNG')
    assert.match(paneEl.innerHTML, /<img class="fv-img" src="\/api\/app\/place_file\?[^"]*raw=1/)
    // Local video/audio use native media controls instead of "Binary file"
    await panel.openFile(app, 'clip.mp4')
    assert.match(paneEl.innerHTML, /<video class="fv-video" src="\/api\/app\/place_file\?[^"]*raw=1/)
    assert.doesNotMatch(paneEl.innerHTML, /st-empty/)
    await panel.openFile(app, 'voice.mp3')
    assert.match(paneEl.innerHTML, /<audio class="fv-audio" src="\/api\/app\/place_file\?[^"]*raw=1/)
    await panel.openFile(app, 'ssh.png')
    assert.match(paneEl.innerHTML, /st-empty/)

    // Regular code file has no preview/source toggle
    await panel.openFile(app, 'main.py')
    assert.match(paneEl.innerHTML, /class="fv-code"/)
    assert.doesNotMatch(paneEl.innerHTML, /data-fv="mode"/)
})

test('failed file and artifact loads show retryable error instead of permanent loading spinner', async () => {
    const app = makeApp('chat-fail-test')
    let fileShouldFail = true
    let artShouldFail = true
    fetchHandler = async (url) => {
        if (url.startsWith('/api/app/place_file')) {
            if (fileShouldFail) return { ok: false, status: 500, statusText: 'Server Error', json: async () => ({ error: 'disk read failed' }) }
            return { ok: true, status: 200, json: async () => ({ path: 'broken.js', lines: 1, size: 10, text: 'const x = 1', language: 'javascript' }) }
        }
        if (url.startsWith('/api/app/artifact')) {
            if (artShouldFail) return { ok: false, status: 404, statusText: 'Not Found', json: async () => ({ error: 'artifact missing' }) }
            return { ok: true, status: 200, json: async () => ({ name: 'plan.md', text: '# Plan' }) }
        }
        return { ok: true, status: 200, json: async () => ({}) }
    }

    await panel.openFile(app, 'broken.js')
    assert.equal(paneEl.innerHTML.includes('st-load'), false, 'failed file tab must not stay stuck on loading')
    assert.ok(paneEl.innerHTML.includes('st-problem'), 'failed file tab shows error state')
    assert.ok(paneEl.innerHTML.includes('data-act="tool-retry"'), 'failed file tab offers retry action')

    // Switch to another tab and back: still shows retryable error, never stuck loading
    panel.openBrowserTab(app)
    panel.activateTab(app, 'file:broken.js')
    assert.equal(paneEl.innerHTML.includes('st-load'), false)
    assert.ok(paneEl.innerHTML.includes('st-problem'))

    // Retry succeeds and renders file content
    fileShouldFail = false
    await panel.render(app, { force: true })
    assert.ok(paneEl.innerHTML.includes('broken.js'))
    assert.equal(paneEl.innerHTML.includes('st-problem'), false)

    // Same contract for artifacts
    await panel.openArtifact(app, 'plan.md')
    assert.equal(paneEl.innerHTML.includes('st-load'), false, 'failed artifact tab must not stay stuck on loading')
    assert.ok(paneEl.innerHTML.includes('st-problem'))
    artShouldFail = false
    await panel.render(app, { force: true })
    assert.ok(paneEl.innerHTML.includes('art-view'))
})

test('a bare file name with several project matches lists them, and a click opens that file in the same tab', async () => {
    const app = makeApp('chat-file-matches')
    const requested = []
    fetchHandler = async (url) => {
        if (url.startsWith('/api/app/place_file')) {
            const p = new URL(url, 'http://localhost').searchParams.get('path')
            requested.push(p)
            if (p === 'architecture.md') {
                return {
                    ok: true,
                    status: 200,
                    json: async () => ({
                        ambiguous: true,
                        query: 'architecture.md',
                        matches: ['docs/contribute/architecture.md', 'docs/zh-cn/contribute/architecture.md'],
                        truncated: false,
                    }),
                }
            }
            return {
                ok: true,
                status: 200,
                json: async () => ({ path: p, name: 'architecture.md', full_path: `/project/${p}`, mime: 'text/plain', binary: false, size: 7, lines: 1, text: '# Arch', language: '' }),
            }
        }
        return { ok: true, status: 200, json: async () => ({}) }
    }

    await panel.openFile(app, 'architecture.md')
    assert.equal(paneEl.innerHTML.includes('st-problem'), false)
    assert.equal(paneEl.innerHTML.includes('st-load'), false)
    assert.match(paneEl.innerHTML, /2 matches/)
    assert.match(paneEl.innerHTML, /data-fv="match" data-path="docs\/contribute\/architecture\.md"/)
    assert.match(paneEl.innerHTML, /data-fv="match" data-path="docs\/zh-cn\/contribute\/architecture\.md"/)

    await paneEl.onclick({ target: { closest: () => ({ dataset: { fv: 'match', path: 'docs/zh-cn/contribute/architecture.md' } }) } })
    assert.equal(requested.at(-1), 'docs/zh-cn/contribute/architecture.md')
    assert.doesNotMatch(paneEl.innerHTML, /data-fv="match"/)
    assert.match(paneEl.innerHTML, /<span class="ft-crumb" title="docs\/zh-cn\/contribute\/architecture\.md">/)

    // The chosen file stays in the tab that was opened for the bare name
    panel.openBrowserTab(app)
    panel.activateTab(app, 'file:architecture.md')
    assert.match(paneEl.innerHTML, /<span class="ft-crumb" title="docs\/zh-cn\/contribute\/architecture\.md">/)
})

test('terminal drawer keeps at most one active EventSource and resumes from lastSeq', async () => {
    eventSources.length = 0
    let seqId = 0
    fetchHandler = async (url, opts) => {
        if (url === '/api/app/terminal' && opts.method === 'POST') {
            const body = JSON.parse(opts.body || '{}')
            if (body.action === 'open') {
                const id = `term-${++seqId}`
                return { ok: true, status: 200, text: async () => JSON.stringify({ id, cwd: '/repo', shell: 'pwsh', pty: 'pipe' }) }
            }
            return { ok: true, status: 200, text: async () => JSON.stringify({ ok: true }) }
        }
        return { ok: true, status: 200, json: async () => ({}) }
    }

    const app = makeApp('term-chat-1')
    panel.openTerminal(app)
    await new Promise((r) => setTimeout(r, 15))
    assert.equal(eventSources.filter((es) => !es.closed).length, 1, 'one EventSource open for active chat terminal')
    const es1 = eventSources[0]
    es1.emit({ seq: 3, data: Buffer.from('hello\n').toString('base64') })

    // Switching to another chat closes the first chat's EventSource so HTTP/1.1 connection pool cannot exhaust
    app.chat = 'term-chat-2'
    await panel.syncTerminal(app)
    await new Promise((r) => setTimeout(r, 15))
    assert.equal(es1.closed, true, 'previous chat terminal EventSource is closed on chat switch')
    assert.equal(eventSources.filter((es) => !es.closed).length, 1, 'at most one terminal EventSource open across chats')

    // Closing the drawer pauses all terminal EventSources
    panel.closeTerminal(app)
    await new Promise((r) => setTimeout(r, 10))
    assert.equal(eventSources.filter((es) => !es.closed).length, 0, 'all terminal EventSources closed when drawer hides')

    // Re-opening chat-1 resumes its terminal stream with after=3
    app.chat = 'term-chat-1'
    panel.openTerminal(app)
    await new Promise((r) => setTimeout(r, 15))
    const openStreams = eventSources.filter((es) => !es.closed)
    assert.equal(openStreams.length, 1)
    assert.match(openStreams[0].url, /id=term-1/, 'reuses existing terminal session')
    assert.match(openStreams[0].url, /after=3/, 'resumes stream after last received sequence number')

    panel.closeTerminal(app)
})

test('force overview refresh sends refresh=1 and retries pending PRs without refresh=1', async () => {
    const app = makeApp('chat-pr-refresh')
    const overviewUrls = []
    let prRefreshed = false
    fetchHandler = async (url) => {
        if (url.startsWith('/api/app/overview')) {
            overviewUrls.push(url)
            const isForce = url.includes('refresh=1')
            if (isForce) {
                prRefreshed = true
                return {
                    ok: true,
                    status: 200,
                    json: async () => ({
                        identity: 'gemini',
                        chat: 'chat-pr-refresh',
                        workspace: { project: 'harness-policy', is_git: true, dirty_count: 1 },
                        tools: [],
                        artifacts: [],
                        pull_requests: [{ number: 293, title: 'old pr', state: 'OPEN' }],
                        pull_requests_pending: true,
                        background_tasks: [],
                        goals: [],
                    }),
                }
            }
            return {
                ok: true,
                status: 200,
                json: async () => ({
                    identity: 'gemini',
                    chat: 'chat-pr-refresh',
                    workspace: { project: 'harness-policy', is_git: true, dirty_count: 1 },
                    tools: [],
                    artifacts: [],
                    pull_requests: prRefreshed
                        ? [{ number: 294, title: 'fresh pr', state: 'OPEN' }, { number: 293, title: 'old pr', state: 'OPEN' }]
                        : [{ number: 293, title: 'old pr', state: 'OPEN' }],
                    pull_requests_pending: false,
                    background_tasks: [],
                    goals: [],
                }),
            }
        }
        return { ok: true, status: 200, json: async () => ({}) }
    }

    panel.open(app, 'home')
    await new Promise((r) => setTimeout(r, 15))
    assert.ok(paneEl.innerHTML.includes('#293'))
    assert.ok(!paneEl.innerHTML.includes('#294'))

    // scheduleOverviewRefresh with force: true must not be downgraded by a subsequent non-force schedule
    overviewUrls.length = 0
    panel.scheduleOverviewRefresh(app, 10, { force: true })
    panel.scheduleOverviewRefresh(app, 10, { force: false })
    await new Promise((r) => setTimeout(r, 35))
    assert.equal(overviewUrls.length, 1)
    assert.match(overviewUrls[0], /refresh=1/, 'force refresh passes refresh=1 to backend')

    // Pending backoff retry runs after 500ms without refresh=1 and renders #294
    await new Promise((r) => setTimeout(r, 560))
    assert.equal(overviewUrls.length, 2)
    assert.doesNotMatch(overviewUrls[1], /refresh=1/, 'pending follow-up poll must not re-send refresh=1')
    assert.ok(paneEl.innerHTML.includes('#294'), 'overview updates DOM with newly fetched PR')
})

test('panel opens doc-relative links with base_dir, previews video artifacts, and delegates outside_project paths', async () => {
    const app = makeApp('chat-links-media')
    const requestedUrls = []
    const postedPaths = []
    fetchHandler = async (url, init) => {
        requestedUrls.push(url)
        if (url === '/api/app/open_path') {
            postedPaths.push(JSON.parse(init.body))
            return { ok: true, status: 200, json: async () => ({ ok: true, opened_with: 'system' }) }
        }
        if (url.startsWith('/api/app/place_file')) {
            const u = new URL(url, 'http://localhost')
            const p = u.searchParams.get('path') || ''
            if (p.startsWith('C:/external/')) {
                return { ok: false, status: 400, json: async () => ({ error: 'outside', code: 'outside_project' }) }
            }
            if (p === 'docs/guide.md') {
                return {
                    ok: true,
                    status: 200,
                    json: async () => ({
                        path: 'docs/guide.md',
                        name: 'guide.md',
                        full_path: '/project/docs/guide.md',
                        mime: 'text/markdown',
                        language: 'markdown',
                        binary: false,
                        size: 64,
                        lines: 2,
                        text: '# Guide\n![fig](./shot.png)\n![clip](./demo.mp4)',
                    }),
                }
            }
            return {
                ok: true,
                status: 200,
                json: async () => ({
                    path: 'AGENTS.md',
                    name: 'AGENTS.md',
                    full_path: '/project/AGENTS.md',
                    mime: 'text/markdown',
                    language: 'markdown',
                    binary: false,
                    size: 20,
                    lines: 1,
                    text: '# Agents',
                }),
            }
        }
        if (url.startsWith('/api/app/artifact')) {
            const parsed = new URL(url, 'http://localhost')
            const artName = parsed.searchParams.get('name') || ''
            if (artName === 'research.md') {
                return {
                    ok: true,
                    status: 200,
                    json: async () => ({
                        name: 'research.md',
                        title: 'Research Report',
                        mime: 'text/markdown',
                        text: '# Report\n![Mockup](skill-tree.png)\n![Workspace](docs/arch.png)\n![Clip](./demo.mp4)',
                    }),
                }
            }
            return {
                ok: true,
                status: 200,
                json: async () => ({
                    name: 'cover.mp4',
                    title: 'Cover',
                    mime: 'video/mp4',
                    is_video: true,
                    url: '/api/app/artifact?identity=default&chat=chat-links-media&name=cover.mp4&raw=1',
                    text: '',
                }),
            }
        }
        return { ok: true, status: 200, json: async () => ({}) }
    }

    // Markdown file preview carries data-base-path and resolves relative images & videos via raw place_file
    await panel.openFile(app, 'docs/guide.md')
    assert.match(paneEl.innerHTML, /data-base-path="docs\/guide\.md"/)
    assert.match(paneEl.innerHTML, /<img class="md-img" src="\/api\/app\/place_file\?[^"]*path=\.%2Fshot\.png[^"]*base_dir=docs[^"]*raw=1/)
    assert.match(paneEl.innerHTML, /<video class="md-vid" src="\/api\/app\/place_file\?[^"]*path=\.%2Fdemo\.mp4[^"]*base_dir=docs[^"]*raw=1/)

    // Clicking ../AGENTS.md from docs/guide.md passes base_dir=docs
    await panel.openFile(app, '../AGENTS.md#L1', null, { basePath: 'docs/guide.md' })
    assert.ok(requestedUrls.some((u) => u.includes('path=..%2FAGENTS.md') && u.includes('base_dir=docs')))

    // Video artifact in side panel renders native <video class="art-vid">
    await panel.openArtifact(app, 'cover.mp4')
    assert.match(paneEl.innerHTML, /<video class="art-vid" src="\/api\/app\/artifact\?[^"]*name=cover\.mp4[^"]*raw=1/)

    // Markdown artifact resolves sibling artifact images/videos via /api/app/artifact and workspace paths via /api/app/place_file
    await panel.openArtifact(app, 'research.md')
    assert.match(paneEl.innerHTML, /<img class="md-img" src="\/api\/app\/artifact\?[^"]*identity=gemini[^"]*chat=chat-links-media[^"]*name=skill-tree\.png[^"]*raw=1[^"]*project_fallback=1/)
    assert.match(paneEl.innerHTML, /<img class="md-img" src="\/api\/app\/place_file\?[^"]*identity=gemini[^"]*chat=chat-links-media[^"]*path=docs%2Farch\.png[^"]*raw=1/)
    assert.match(paneEl.innerHTML, /<video class="md-vid" src="\/api\/app\/artifact\?[^"]*name=demo\.mp4[^"]*raw=1[^"]*project_fallback=1/)

    // Absolute file outside connected project delegates cleanly to /api/app/open_path
    await panel.openFile(app, 'C:/external/report.txt')
    assert.equal(postedPaths.length, 1)
    assert.equal(postedPaths[0].path, 'C:/external/report.txt')
})

test('switching identities on main isolates open artifact tabs, files/changes caches, terminals, and async responses', async () => {
    let resolveBotAOverview = null
    let termSeq = 0
    const workspaceUpdates = []
    fetchHandler = async (url) => {
        if (url.startsWith('/api/app/artifact')) {
            const qs = new URL(url, 'http://localhost').searchParams
            const id = qs.get('identity')
            const name = qs.get('name')
            return {
                ok: true,
                status: 200,
                json: async () => ({
                    name,
                    title: `${id} ${name}`,
                    mime: 'image/png',
                    is_image: true,
                    url: `/api/app/artifact?identity=${id}&chat=main&name=${name}&raw=1&v=1`,
                    text: '',
                }),
            }
        }
        if (url.startsWith('/api/app/place_changes')) {
            const qs = new URL(url, 'http://localhost').searchParams
            const id = qs.get('identity')
            return {
                ok: true,
                status: 200,
                json: async () => ({
                    folder: `/repo/${id}`,
                    branch: `branch-${id}`,
                    files: [{ path: `${id}.txt`, status: 'M', diff: `@@ -1 +1 @@\n-${id}\n+${id}2` }],
                }),
            }
        }
        if (url.startsWith('/api/app/overview')) {
            const qs = new URL(url, 'http://localhost').searchParams
            const id = qs.get('identity')
            if (id === 'bot-a' && qs.get('refresh') === '1') {
                return await new Promise((resolve) => {
                    resolveBotAOverview = () => resolve({
                        ok: true,
                        status: 200,
                        json: async () => ({
                            identity: 'bot-a',
                            chat: 'main',
                            workspace: { project: 'proj-a', is_git: true, dirty_count: 9 },
                            tools: [],
                            artifacts: [{ name: 'box.png', title: 'Box A' }],
                            pull_requests: [],
                            background_tasks: [],
                            goals: [],
                        }),
                    })
                })
            }
            return {
                ok: true,
                status: 200,
                json: async () => ({
                    identity: id,
                    chat: 'main',
                    workspace: { project: `proj-${id}`, is_git: true, dirty_count: id === 'bot-a' ? 3 : 0 },
                    tools: [],
                    artifacts: id === 'bot-a' ? [{ name: 'box.png', title: 'Box A' }] : [],
                    pull_requests: [],
                    background_tasks: [],
                    goals: [],
                }),
            }
        }
        if (url === '/api/app/terminal') {
            termSeq += 1
            return {
                ok: true,
                status: 200,
                text: async () => JSON.stringify({ id: `term-id-${termSeq}`, cwd: `/tmp/${termSeq}`, shell: 'bash', pty: 'pty' }),
            }
        }
        return { ok: true, status: 200, json: async () => ({}) }
    }

    const app = makeApp('main')
    app.identity = { id: 'bot-a', name: 'Bot A' }
    app.updateWorkspaceStats = (chat, ws, identity) => workspaceUpdates.push({ chat, ws, identity })

    // 1. Bot A opens an inline PNG artifact in the side panel on `main`
    await panel.openArtifact(app, 'box.png')
    assert.match(paneEl.innerHTML, /identity=bot-a&amp;chat=main&amp;name=box\.png/)
    assert.equal(panel.getContextInfo(app).tabCount, 1)
    assert.equal(panel.getContextInfo(app).artifactViewing?.name, 'box.png')

    // 2. Switch to Bot B (also on `main`): Bot A's PNG tab and cached image must NOT appear in Bot B
    app.identity = { id: 'bot-b', name: 'Bot B' }
    panel.syncOpen(app)
    await new Promise((r) => setTimeout(r, 20))
    assert.equal(panel.getContextInfo(app).tabCount, 0, 'Bot B main must start with its own clean tab list')
    assert.equal(panel.getContextInfo(app).artifactViewing, null, 'Bot A artifact viewing must not leak to Bot B')
    assert.doesNotMatch(paneEl.innerHTML, /box\.png/, 'Bot A PNG image must not render in Bot B side panel')

    // 3. Switch back to Bot A `main`: Bot A's artifact tab is preserved independently
    app.identity = { id: 'bot-a', name: 'Bot A' }
    panel.syncOpen(app)
    await new Promise((r) => setTimeout(r, 15))
    assert.equal(panel.getContextInfo(app).tabCount, 1)
    assert.match(paneEl.innerHTML, /identity=bot-a&amp;chat=main&amp;name=box\.png/)

    // 4. Changes cache on `main` is isolated per identity
    panel.open(app, 'changes')
    await new Promise((r) => setTimeout(r, 15))
    assert.match(paneEl.innerHTML, /bot-a\.txt/)
    app.identity = { id: 'bot-b', name: 'Bot B' }
    panel.open(app, 'changes')
    await new Promise((r) => setTimeout(r, 15))
    assert.match(paneEl.innerHTML, /bot-b\.txt/)
    assert.doesNotMatch(paneEl.innerHTML, /bot-a\.txt/)

    // 5. Slow in-flight overview fetch for Bot A `main` finishing after switching to Bot B `main` must be ignored
    app.identity = { id: 'bot-a', name: 'Bot A' }
    panel.backToOverview(app)
    const staleRender = panel.render(app, { force: true })
    await new Promise((r) => setTimeout(r, 10))
    app.identity = { id: 'bot-b', name: 'Bot B' }
    panel.backToOverview(app)
    await new Promise((r) => setTimeout(r, 20))
    workspaceUpdates.length = 0
    if (resolveBotAOverview) resolveBotAOverview()
    await staleRender
    await new Promise((r) => setTimeout(r, 15))
    assert.doesNotMatch(paneEl.innerHTML, /Box A/, 'stale Bot A overview must not overwrite Bot B panel')
    assert.equal(
        workspaceUpdates.some((u) => u.ws && u.ws.project === 'proj-a'),
        false,
        'stale Bot A workspace stats must not overwrite Bot B stats',
    )

    // 6. Terminal sessions on `main` are isolated per identity
    eventSources.length = 0
    app.identity = { id: 'bot-a', name: 'Bot A' }
    panel.openTerminal(app)
    await new Promise((r) => setTimeout(r, 20))
    const termAStreams = eventSources.filter((es) => !es.closed)
    assert.equal(termAStreams.length, 1)
    const termAUrl = termAStreams[0].url
    app.identity = { id: 'bot-b', name: 'Bot B' }
    await panel.syncTerminal(app)
    await new Promise((r) => setTimeout(r, 20))
    const termBStreams = eventSources.filter((es) => !es.closed)
    assert.equal(termBStreams.length, 1)
    assert.notEqual(termBStreams[0].url, termAUrl, 'Bot B main must open its own terminal session')
    panel.closeTerminal(app)
})

test('overview renders active host-managed preview services and supports open and stop actions', async () => {
    const posted = []
    let services = [
        { id: 'prev-svc-abc', title: 'Handbook Dev', url: 'http://127.0.0.1:5188/', port: 5188, alive: true },
    ]
    fetchHandler = async (url, init) => {
        if (url.startsWith('/api/app/overview')) {
            return {
                ok: true,
                status: 200,
                json: async () => ({
                    identity: 'default',
                    chat: 'chat-previews',
                    workspace: { project: 'demo', is_git: false, dirty_count: 0 },
                    tools: [],
                    previews: services,
                    artifacts: [],
                    pull_requests: [],
                    background_tasks: [],
                    goals: [],
                }),
            }
        }
        if (url === '/api/app/previews' && init && init.method === 'POST') {
            const body = JSON.parse(init.body || '{}')
            posted.push(body)
            if (body.action === 'stop') {
                services = services.filter((s) => s.id !== body.id)
            }
            return { ok: true, status: 200, text: async () => JSON.stringify({ ok: true, stopped: true, id: body.id }) }
        }
        return { ok: true, status: 200, json: async () => ({}) }
    }

    const app = makeApp('chat-previews')
    panel.backToOverview(app)
    await panel.render(app, { force: true })
    await new Promise((r) => setTimeout(r, 15))

    assert.match(paneEl.innerHTML, /Handbook Dev/)
    assert.match(paneEl.innerHTML, /:5188/)
    assert.match(paneEl.innerHTML, /data-prev-open="http:\/\/127\.0\.0\.1:5188\/"/)
    assert.match(paneEl.innerHTML, /data-prev-stop="prev-svc-abc"/)

    // Clicking the preview row opens it in the Browser tab
    paneEl.onclick({
        target: {
            closest: (sel) => (sel === '[data-prev-open]' ? { dataset: { prevOpen: 'http://127.0.0.1:5188/' } } : null),
        },
    })
    await new Promise((r) => setTimeout(r, 15))
    assert.match(paneEl.innerHTML, /class="br-frame" src="http:\/\/127\.0\.0\.1:5188\/"/)

    // Returning to Overview and clicking stop calls POST /api/app/previews {action: 'stop'} and hides empty section
    panel.backToOverview(app)
    await panel.render(app, { force: true })
    await new Promise((r) => setTimeout(r, 15))
    await paneEl.onclick({
        target: {
            closest: (sel) => (sel === '[data-prev-stop]' ? { dataset: { prevStop: 'prev-svc-abc' } } : null),
        },
    })
    await new Promise((r) => setTimeout(r, 20))
    assert.equal(posted.length, 1)
    assert.equal(posted[0].action, 'stop')
    assert.equal(posted[0].id, 'prev-svc-abc')
    assert.doesNotMatch(paneEl.innerHTML, /Handbook Dev/)
})
