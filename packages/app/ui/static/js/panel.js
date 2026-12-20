// Workbench right contextual area (Antigravity inset Overview card + resizable Split Work Pane)
// and independent bottom full-width resizable Terminal drawer (VS Code / Cursor / Codex / Claude Code Ctrl+`):
//   - Overview (default docked >= 1040px): inset rounded floating card with flat tools, PRs (up to 20 + See all),
//     collapsible Background Tasks, Goals, and Artifacts — zero redundant Workspace KV table.
//   - Split Work Pane (right, 480px–60vw): Review / Changes, Files, Artifact viewer, Browser; closing returns to Overview.
//   - Bottom Terminal Drawer (center bottom, default 240px, row-resize): interactive xterm.js PTY shell + Agent Log.
import { esc, tt } from './i18n.js'
import { get, post, failed, sessionKey } from './api.js'
import { $, ic, loading, empty, problem, toast, said, confirm, copy, menu, hasOverlayOccluding } from './ui.js'
import { icon } from './icons.js'
import { keysOf } from './keys.js'
import { prefs } from './prefs.js'
import { insertText } from './composer.js'
import { markdown } from './markdown.js'
import * as timeline from './timeline.js'
import { createTabStore, browserHostLabel, fileTabLabel, normalizeTabPath } from './panel_tabs.js'
import { mountWidgetIframe } from './widget.js'
import { revealButton } from './file-reveal.js'

export const RAIL = [
    ['overview', '概览', 'Overview'],
    ['timeline', '时间线', 'Timeline'],
    ['changes', '审查与改动', 'Review / Changes'],
    ['files', '文件', 'Files'],
    ['terminal', '终端', 'Terminal'],
    ['browser', '浏览器', 'Browser'],
]
export const toolName = (id) => {
    if (id === 'context') return tt('概览', 'Overview')
    const r = RAIL.find((x) => x[0] === id)
    return r ? tt(r[1], r[2]) : id
}

const isWideViewport = () => (typeof matchMedia === 'function' ? matchMedia('(min-width: 1040px)').matches : true)
// Dual-state Antigravity model:
//   - sidePanelOpen = false (default): Right Side Panel is CLOSED -> compact fit-content Overview card floats in top-right of chat canvas (if overviewCardVisible && >= 1040px)
//   - sidePanelOpen = true: Full-height complete Right Side Panel opens beside chat canvas -> floating Overview card HIDES immediately
let sidePanelOpen = false
let sidePanelExpanded = false
let overviewCardVisible = prefs.get('overview.card', true) !== false
let terminalOpen = false
let terminalMaximized = false

export const isOpen = () => sidePanelOpen
export const isExpanded = () => sidePanelExpanded
export const isOverviewCardVisible = () => overviewCardVisible
export const isTerminalOpen = () => terminalOpen
const tabStore = createTabStore()
const panelKey = (app, chat = app && app.chat, identity = app && app.identity && app.identity.id) => `${identity || ''}:${chat || 'main'}`
const activeKind = (app, chat = app && app.chat) => {
    const t = tabStore.activeTab(panelKey(app, chat))
    return t ? t.kind : 'home'
}
export const isTimelineOpen = (app) => sidePanelOpen && !!app && activeKind(app) === 'timeline'
let timelineRenderSeq = 0
let timelineStampKey = ''

const terms = new Map() // `${identity}:${chat}` -> {id, cwd, shell, mode, term, fit, ro, es, lastSeq, wrap, host, alive, closing}
const filesState = new Map() // `${identity}:${chat}` -> {root, folder, ssh, loaded, expanded: Set, children: Map}
const changesState = new Map() // `${identity}:${chat}` -> last /api/app/place_changes response
const expandedLists = new Set() // keys like `${identity}:${chat}:prs` or `${identity}:${chat}:tasks`

// Native child WebView controller (Tauri 2 Window::add_child("browser")):
// renders real OS WebView2 / WKWebView / WebKitGTK over `.br-stage` with zero X-Frame-Options/CSP limits.
const hasNativeBrowser = () => !!(typeof window !== 'undefined' && window.__TAURI_INTERNALS__ && typeof window.__TAURI_INTERNALS__.invoke === 'function')
const invokeNative = (cmd, args = {}) => (hasNativeBrowser()
    ? window.__TAURI_INTERNALS__.invoke(cmd, args).catch((err) => {
        if (typeof console !== 'undefined' && console.warn) console.warn(`[native-browser] ${cmd} failed:`, err)
    })
    : Promise.resolve())
const isLocalUrl = (url) => /^https?:\/\/(localhost|127\.0\.0\.1|\[::1\])(?::\d+)?(\/|$)/i.test(String(url || ''))
function normalizeBrowserUrl(raw) {
    const v = String(raw || '').trim()
    if (!v) return ''
    if (/^https?:\/\//i.test(v)) return v
    if (/^(localhost|127\.0\.0\.1|\[::1\])(?::\d+)?(\/|$)/i.test(v)) return `http://${v}`
    return `https://${v}`
}

let nativeApp = null
const nativeLoadedUrls = new Map() // tabId -> last loaded URL
let nativeActiveTabId = ''
let nativeLastBounds = ''
let nativeStageRo = null
let nativeStageEl = null
let nativeDomMo = null
let nativeSyncRaf = 0

export function hasBlockingOverlay(app, stageRect = null) {
    if (app && (app.view !== 'chat' || app.section)) return true
    return hasOverlayOccluding(stageRect)
}

function ensureNativeBrowserWatchers(app) {
    nativeApp = app
    if (!hasNativeBrowser() || typeof window === 'undefined') return
    if (!window.__harnessBrowserNav) {
        window.__harnessBrowserNav = (nextUrl, tabId) => {
            if (!nativeApp || !nextUrl) return
            const found = tabId ? tabStore.findTabAcrossChats(tabId) : null
            const tab = (found && found.tab.kind === 'browser')
                ? found.tab
                : (() => {
                    const a = tabStore.activeTab(panelKey(nativeApp))
                    return a && a.kind === 'browser' ? a : null
                })()
            if (!tab) return
            if (tab.data.url === nextUrl) return
            tab.data.url = nextUrl
            nativeLoadedUrls.set(tab.id, nextUrl)
            const cur = tabStore.activeTab(panelKey(nativeApp))
            if (cur && cur.id === tab.id) {
                const inp = document.querySelector('.br-url')
                if (inp && document.activeElement !== inp) inp.value = nextUrl
            }
            const lbl = document.querySelector(`.pg-tab[data-tab-id="${tab.id}"] .pg-tab-label`)
            if (lbl) lbl.textContent = browserHostLabel(nextUrl) || tt('新标签页', 'New tab')
            const tabEl = document.querySelector(`.pg-tab[data-tab-id="${tab.id}"]`)
            if (tabEl) tabEl.title = nextUrl
        }
    }
    if (!window.__harnessBrowserNewTab) {
        window.__harnessBrowserNewTab = (nextUrl, sourceTabId) => {
            if (!nativeApp || !nextUrl) return
            const found = sourceTabId ? tabStore.findTabAcrossChats(sourceTabId) : null
            const scopeKey = found ? found.chat : panelKey(nativeApp)
            openUrl(nativeApp, nextUrl, { scopeKey, newTab: true })
        }
    }
    if (!nativeDomMo && typeof MutationObserver === 'function' && document.body) {
        const schedule = () => {
            if (nativeSyncRaf) return
            nativeSyncRaf = requestAnimationFrame(() => {
                nativeSyncRaf = 0
                if (nativeApp) syncNativeBrowser(nativeApp)
            })
        }
        nativeDomMo = new MutationObserver(schedule)
        nativeDomMo.observe(document.body, {
            childList: true,
            subtree: true,
            attributes: true,
            attributeFilter: ['class', 'hidden', 'open', 'data-view', 'style'],
        })
        window.addEventListener('resize', schedule)
        document.body.addEventListener('transitionend', schedule, true)
        window.addEventListener('beforeunload', () => {
            invokeNative('browser_bounds', { x: 0, y: 0, width: 0, height: 0, visible: false })
        })
    }
}

function closeNativeBrowserTabs(closedTabs) {
    if (!Array.isArray(closedTabs)) return
    for (const tab of closedTabs) {
        if (!tab || tab.kind !== 'browser') continue
        nativeLoadedUrls.delete(tab.id)
        if (nativeActiveTabId === tab.id) {
            nativeActiveTabId = ''
            nativeLastBounds = 'hidden'
        }
        if (hasNativeBrowser()) invokeNative('browser_close', { tabId: tab.id })
    }
}

export function syncNativeBrowser(app, { forceOpen = false } = {}) {
    if (!hasNativeBrowser()) return
    ensureNativeBrowserWatchers(app)
    const active = tabStore.activeTab(panelKey(app))
    const st = active && active.kind === 'browser' ? active.data : null
    const stage = typeof document !== 'undefined' ? document.querySelector('.br-stage.is-native') : null
    const stageRect = stage && typeof stage.getBoundingClientRect === 'function' ? stage.getBoundingClientRect() : null
    const wantVisible = !!(sidePanelOpen && active && st && st.mode === 'preview' && st.url && stage && !hasBlockingOverlay(app, stageRect))

    if (!wantVisible) {
        if (nativeStageRo) { try { nativeStageRo.disconnect() } catch { /* ignore */ } nativeStageRo = null; nativeStageEl = null }
        if (nativeLastBounds !== 'hidden') {
            nativeLastBounds = 'hidden'
            nativeActiveTabId = ''
            invokeNative('browser_bounds', { x: 0, y: 0, width: 0, height: 0, visible: false })
        }
        return
    }
    if (typeof ResizeObserver === 'function' && (!nativeStageRo || nativeStageEl !== stage)) {
        if (nativeStageRo) { try { nativeStageRo.disconnect() } catch { /* ignore */ } }
        nativeStageEl = stage
        nativeStageRo = new ResizeObserver(() => syncNativeBrowser(app))
        nativeStageRo.observe(stage)
        if (document.documentElement) nativeStageRo.observe(document.documentElement)
        const mainEl = document.querySelector('.pg-main')
        if (mainEl) nativeStageRo.observe(mainEl)
    }
    const r = stageRect || stage.getBoundingClientRect()
    const x = Math.max(0, Math.round(r.left))
    const y = Math.max(0, Math.round(r.top))
    const width = Math.round(r.width)
    const height = Math.round(r.height)
    const viewportWidth = Math.round(window.innerWidth || document.documentElement?.clientWidth || 0)
    const viewportHeight = Math.round(window.innerHeight || document.documentElement?.clientHeight || 0)
    if (width < 20 || height < 20) {
        if (nativeLastBounds !== 'hidden') {
            nativeLastBounds = 'hidden'
            nativeActiveTabId = ''
            invokeNative('browser_bounds', { x: 0, y: 0, width: 0, height: 0, visible: false })
        }
        return
    }
    const tabId = active.id
    const safeUrl = normalizeBrowserUrl(st.url)
    const vp = viewportWidth > 0 && viewportHeight > 0 ? { viewportWidth, viewportHeight } : {}
    const key = `${tabId}|${x},${y},${width},${height},${viewportWidth},${viewportHeight},1`
    if (forceOpen || nativeLoadedUrls.get(tabId) !== safeUrl) {
        nativeLoadedUrls.set(tabId, safeUrl)
        nativeActiveTabId = tabId
        nativeLastBounds = key
        invokeNative('browser_open', { url: safeUrl, x, y, width, height, tabId, ...vp })
    } else if (nativeLastBounds !== key || nativeActiveTabId !== tabId) {
        nativeActiveTabId = tabId
        nativeLastBounds = key
        invokeNative('browser_bounds', { x, y, width, height, visible: true, tabId, ...vp })
    }
}

const getFileState = (key) => {
    if (!filesState.has(key)) filesState.set(key, { root: '', folder: '', ssh: false, loaded: false, expanded: new Set(), children: new Map() })
    return filesState.get(key)
}

export function forgetChat(app, chat = app && app.chat) {
    if (!chat) return
    const key = panelKey(app, chat)
    const { closed } = tabStore.closeAllTabs(key)
    if (closed.length) closeNativeBrowserTabs(closed)
    filesState.delete(key)
    changesState.delete(key)
    closeTermSession(key)
    for (const suffix of ['prs', 'tasks', 'arts']) expandedLists.delete(`${key}:${suffix}`)
    overviewSnapCache.delete(key)
    pendingRetryCount.delete(key)
}

export function syncOpen(app) {
    const nextKey = panelKey(app)
    if (lastOverviewChatKey && lastOverviewChatKey !== nextKey) {
        pendingRetryCount.delete(lastOverviewChatKey)
        pendingRetryCount.delete(nextKey)
    }
    lastOverviewChatKey = nextKey
    tabStore.getChat(nextKey)
    render(app)
    syncTerminal(app)
}

async function refreshWorkspaceStats(app, { force = false } = {}) {
    const id = app.identity && app.identity.id
    const chat = app.chat
    if (app.isDraft && app.isDraft(chat)) return {}
    const key = panelKey(app, chat, id)
    const params = force ? { identity: id, chat, refresh: '1' } : { identity: id, chat }
    const snap = await get('/api/app/overview', params)
    if (snap) {
        saveCachedOverview(key, snap)
        if (snap.workspace && app.updateWorkspaceStats && app.identity && app.identity.id === id) {
            app.updateWorkspaceStats(chat, snap.workspace, id)
        }
    }
    return snap
}

export function open(app, id = 'home') {
    if (id === 'terminal') {
        openTerminal(app)
        return
    }
    const key = panelKey(app)
    const target = (id === 'overview' || id === 'context' || !id) ? 'home' : id
    if (target === 'home') {
        tabStore.activate(key, null)
    } else if (target === 'browser') {
        tabStore.openTab(key, { kind: 'browser', reuseExisting: true })
    } else {
        tabStore.openTab(key, { kind: target })
    }
    sidePanelOpen = true
    render(app, { force: false })
}

export function openNewTab(app, { focusInput = true } = {}) {
    tabStore.openTab(panelKey(app), { kind: 'newtab' })
    sidePanelOpen = true
    const done = render(app, { force: false })
    if (focusInput && typeof document !== 'undefined') {
        const inp = document.querySelector('.pg-pane .sp-search-in')
        if (inp) inp.focus()
    }
    return done
}

export function openBrowserTab(app, rawUrl = '', { focusInput = true } = {}) {
    const norm = rawUrl ? normalizeBrowserUrl(rawUrl) : ''
    tabStore.openTab(panelKey(app), { kind: 'browser', url: norm })
    sidePanelOpen = true
    const done = render(app, { force: false })
    if (focusInput && !norm && typeof document !== 'undefined') {
        const inp = document.querySelector('.pg-pane .br-url')
        if (inp) inp.focus()
    }
    return done
}

export function activateTab(app, tabId) {
    const key = panelKey(app)
    const prev = tabStore.activeTab(key)
    const same = !!(sidePanelOpen && prev && prev.id === tabId)
    const hit = tabStore.activate(key, tabId)
    sidePanelOpen = true
    if (same && !(hit && hit.data && hit.data.error)) return
    render(app, { force: false })
}

export function closeTab(app, tabId) {
    const { closed } = tabStore.closeTab(panelKey(app), tabId)
    if (closed) closeNativeBrowserTabs([closed])
    render(app, { force: false })
}

export function closeOtherTabs(app, keepId) {
    const { closed } = tabStore.closeOtherTabs(panelKey(app), keepId)
    if (closed.length) closeNativeBrowserTabs(closed)
    render(app, { force: false })
}

export function closeAllTabs(app) {
    const { closed } = tabStore.closeAllTabs(panelKey(app))
    if (closed.length) closeNativeBrowserTabs(closed)
    render(app, { force: false })
}

export function close(app, id) {
    if (id === 'terminal') return closeTerminal(app)
    if (!id || id === 'home' || id === 'overview') return closePanel(app)
    backToOverview(app)
}

export function closePanel(app) {
    sidePanelOpen = false
    sidePanelExpanded = false
    render(app, { force: false })
}

export function backToOverview(app) {
    const key = panelKey(app)
    if (sidePanelOpen && !tabStore.activeTab(key)) return
    tabStore.activate(key, null)
    render(app, { force: false })
}

export function toggle(app) {
    if (sidePanelOpen) { closePanel(app); return }
    sidePanelOpen = true
    render(app, { force: false })
}

export function toggleTimeline(app) {
    if (isTimelineOpen(app)) { closePanel(app); return }
    open(app, 'timeline')
}

export function refreshTimeline(app, { force = false } = {}) {
    if (!isTimelineOpen(app)) return Promise.resolve(false)
    const host = $('.pg-pane .tl-host')
    if (!host) return Promise.resolve(false)
    const chat = app.chat
    const chatKey = `${app.identity && app.identity.id || ''}/${chat}`
    const recs = (app.records && app.records[chat]) || []
    const last = recs.length ? recs[recs.length - 1] : null
    const stamp = `${chatKey}:${recs.length}:${last ? (last.seq ?? last.time ?? '') : ''}`
    if (!force && timelineStampKey === stamp && host.firstElementChild) return Promise.resolve(true)
    timelineStampKey = stamp
    const seq = ++timelineRenderSeq
    return timeline.draw(host, recs, {
        chatKey,
        onFocusRecord: app.focusRecord || null,
        isCurrent: () => timelineRenderSeq === seq && isTimelineOpen(app) && panelKey(app) === panelKey(app, chat, app.identity && app.identity.id) && `${app.identity && app.identity.id || ''}/${app.chat}` === chatKey && $('.pg-pane .tl-host') === host,
    })
}

export function toggleExpand(app) {
    if (!sidePanelOpen) return
    sidePanelExpanded = !sidePanelExpanded
    const main = $('.pg-main')
    if (main) main.classList.toggle('panel-expanded', sidePanelExpanded)
    render(app, { force: false })
}

export function setOverviewCardVisible(app, on) {
    overviewCardVisible = !!on
    prefs.set('overview.card', overviewCardVisible)
    render(app, { force: true })
}

export function overviewMenu(app, anchor) {
    menu(anchor, [
        ...(!sidePanelOpen ? [{ label: tt('展开完整右侧边栏', 'Open full side panel'), icon: 'overview', keys: keysOf('tools'), run: () => open(app, 'home') }] : []),
        { label: tt('刷新概览', 'Refresh overview'), icon: 'retry', run: () => render(app, { force: true }) },
        { label: tt('查看上下文分析', 'Inspect context'), icon: 'context', run: () => { const b = $('.ctx-btn'); if (b) b.click() } },
        '-',
        ...(!sidePanelOpen
            ? [{ label: tt('隐藏概览卡片', 'Hide Overview card'), icon: 'close', run: () => setOverviewCardVisible(app, false) }]
            : [{ label: tt('收起右侧边栏', 'Collapse side panel'), icon: 'close', keys: keysOf('tools'), run: () => closePanel(app) }]),
    ], { align: 'end', label: tt('概览', 'Overview') })
}

// ── Bottom Full-Width Resizable Terminal Drawer ──
let pendingSshAuth = null

export function openTerminal(app) {
    terminalOpen = true
    syncTerminal(app)
}

export function openSshAuthTerminal(app, spec) {
    pendingSshAuth = spec ? { ...spec } : null
    closeTermSession(panelKey(app))
    terminalOpen = true
    syncTerminal(app)
}

export function closeTerminal(app) {
    terminalOpen = false
    terminalMaximized = false
    syncTerminal(app)
}

export function toggleTerminal(app) {
    if (terminalOpen) closeTerminal(app)
    else openTerminal(app)
}

export async function syncTerminal(app) {
    const drawer = $('.pg-term-drawer')
    const center = $('.pg-center')
    const btn = $('.pg-bar .term-toggle')
    if (btn) {
        btn.classList.toggle('on', terminalOpen)
        btn.setAttribute('aria-pressed', terminalOpen ? 'true' : 'false')
    }
    if (!drawer) return
    drawer.hidden = !terminalOpen
    drawer.classList.toggle('open', terminalOpen)
    drawer.classList.toggle('maximized', terminalOpen && terminalMaximized)
    if (center) center.classList.toggle('has-term', terminalOpen)
    if (!terminalOpen) {
        detachLiveTerminal(drawer)
        pauseOtherTermStreams(null)
        return
    }
    pauseOtherTermStreams(panelKey(app))
    await renderTerminal(app, drawer)
}

// Jump directly from a chat message or Changes card into the syntax-highlighted file preview.
const chatScope = (app, chat = app.chat) => (
    app.chatScope ? app.chatScope(chat)
        : (app.isDraft && app.isDraft(chat) ? (app.draft && app.draft.place ? { place: app.draft.place } : {}) : { chat })
)

function splitPathAndLine(rawPath) {
    let str = String(rawPath || '').trim()
    let line = null
    const hashLine = /#L(\d+)(?:-L?\d+)?$/i.exec(str)
    if (hashLine) {
        line = Number(hashLine[1])
        str = str.slice(0, hashLine.index)
    } else {
        const hashAny = /#[^/\\]*$/.exec(str)
        if (hashAny) str = str.slice(0, hashAny.index)
    }
    const colonLine = /:(\d+)(?::\d+)?$/.exec(str)
    if (colonLine && colonLine.index > 1) {
        if (line == null) line = Number(colonLine[1])
        str = str.slice(0, colonLine.index)
    }
    return { path: str, line: Number.isFinite(line) && line > 0 ? Math.floor(line) : null }
}

function parentDirOf(filePath) {
    const clean = String(filePath || '').replaceAll('\\', '/').replace(/\/+$/, '')
    const idx = clean.lastIndexOf('/')
    return idx > 0 ? clean.slice(0, idx) : ''
}

export function isAbsoluteLocalPath(p) {
    const s = String(p || '').trim()
    return /^file:\/\//i.test(s) || /^[a-z]:[/\\]/i.test(s) || (s.startsWith('/') && !s.startsWith('//'))
}

async function loadFileTab(app, chat, tab, key = panelKey(app, chat)) {
    if (!tab || !tab.data || !tab.data.path) return
    const id = app.identity && app.identity.id
    const loadSeq = (tab.data.loadSeq || 0) + 1
    tab.data.loadSeq = loadSeq
    tab.data.error = null
    tab.data.matches = null
    const query = {
        identity: id,
        ...chatScope(app, chat),
        path: tab.data.path,
        ...(tab.data.baseDir ? { base_dir: tab.data.baseDir } : {}),
    }
    const data = await get('/api/app/place_file', query)
    if (tab.data.loadSeq !== loadSeq) return
    if (!data) {
        const why = failed.get('/api/app/place_file') || { error: tt('无法加载文件。', 'Failed to load file.') }
        if (why && why.code === 'outside_project' && isAbsoluteLocalPath(tab.data.path)) {
            tabStore.closeTab(key, tab.id)
            const opened = await post('/api/app/open_path', { path: tab.data.path })
            if (!opened.ok) said(opened)
            if (panelKey(app) === key) render(app, { force: false })
            return
        }
        tab.data.error = why
        said({ ok: false, ...why })
        if (panelKey(app) === key && tabStore.activeTab(key) === tab) render(app, { force: false })
        return
    }
    if (data.ambiguous) {
        tab.data.matches = data
        if (panelKey(app) === key && tabStore.activeTab(key) === tab) render(app, { force: false })
        return
    }
    tab.data.viewing = data
    if (data.path && typeof data.path === 'string') {
        tab.data.path = data.path
        tab.data.baseDir = ''
    }
    tab.data.fileQuery = {
        identity: id,
        ...chatScope(app, chat),
        path: tab.data.path,
    }
    tab.data.error = null
    if (panelKey(app) === key && tabStore.activeTab(key) === tab) render(app, { force: false })
}

export async function openFile(app, relPath, line = null, opts = {}) {
    const parsed = splitPathAndLine(relPath)
    const clean = normalizeTabPath(parsed.path)
    if (!clean) return
    const effectiveLine = line != null ? line : parsed.line
    const targetLine = effectiveLine != null && Number.isFinite(Number(effectiveLine)) && Number(effectiveLine) > 0
        ? Math.floor(Number(effectiveLine))
        : null
    const baseDir = opts && opts.basePath ? parentDirOf(opts.basePath) : String((opts && opts.baseDir) || '')
    const chat = app.chat
    const key = panelKey(app, chat)
    const { tab } = tabStore.openTab(key, { kind: 'file', path: clean, targetLine })
    tab.data.targetLine = targetLine
    tab.data.baseDir = baseDir
    if (targetLine) tab.data.fileMode = 'source'
    sidePanelOpen = true
    render(app, { force: false })
    await loadFileTab(app, chat, tab, key)
}

async function loadArtifactTab(app, chat, tab, key = panelKey(app, chat)) {
    if (!tab || !tab.data || !tab.data.name) return
    const id = app.identity && app.identity.id
    const loadSeq = (tab.data.loadSeq || 0) + 1
    tab.data.loadSeq = loadSeq
    tab.data.error = null
    const data = await get('/api/app/artifact', { identity: id, chat, name: tab.data.name })
    if (tab.data.loadSeq !== loadSeq) return
    if (!data) {
        const why = failed.get('/api/app/artifact') || { error: tt('无法加载产物文档。', 'Failed to load artifact.') }
        tab.data.error = why
        said({ ok: false, ...why })
        if (panelKey(app) === key && tabStore.activeTab(key) === tab) render(app, { force: false })
        return
    }
    tab.data.viewing = data
    tab.data.artifactQuery = { identity: app.identity.id, chat }
    tab.data.error = null
    if (panelKey(app) === key && tabStore.activeTab(key) === tab) render(app, { force: false })
}

// Open a session Markdown artifact (e.g. implementation_plan.md) rendered inside the Right Side Panel.
export async function openArtifact(app, name) {
    const clean = String(name || '').trim()
    if (!clean || (app.isDraft && app.isDraft())) return
    const chat = app.chat
    const key = panelKey(app, chat)
    const { tab } = tabStore.openTab(key, { kind: 'artifact', name: clean })
    sidePanelOpen = true
    render(app, { force: false })
    await loadArtifactTab(app, chat, tab, key)
}

function detachLiveTerminal(container) {
    if (!container) return
    for (const s of terms.values()) {
        if (s.wrap && s.wrap.parentNode === container) container.removeChild(s.wrap)
    }
}

function pauseTermStream(s) {
    if (s && s.es) {
        try { s.es.close() } catch { /* ignore */ }
        s.es = null
    }
}

function pauseOtherTermStreams(activeChat = null) {
    for (const [chat, s] of terms.entries()) {
        if (activeChat == null || chat !== activeChat) pauseTermStream(s)
    }
}

const OV_CACHE_KEY = 'harness.overview.cache.v1'
const OV_CACHE_MAX = 20
const overviewSnapCache = new Map() // `${identity}:${chat}` -> snap
let overviewCacheLoaded = false

function overviewCacheKey(app, chat = app.chat) {
    return panelKey(app, chat)
}

function loadOverviewCacheOnce() {
    if (overviewCacheLoaded) return
    overviewCacheLoaded = true
    try {
        const raw = localStorage.getItem(OV_CACHE_KEY)
        if (!raw) return
        const parsed = JSON.parse(raw)
        if (parsed && typeof parsed === 'object') {
            for (const [k, v] of Object.entries(parsed)) {
                if (v && typeof v === 'object') overviewSnapCache.set(k, v)
            }
        }
    } catch { /* ignore storage errors */ }
}

function getCachedOverview(key) {
    loadOverviewCacheOnce()
    const hit = overviewSnapCache.get(key)
    if (!hit) return null
    overviewSnapCache.delete(key)
    overviewSnapCache.set(key, hit)
    return hit
}

function saveCachedOverview(key, snap) {
    if (!key || !snap || typeof snap !== 'object') return
    loadOverviewCacheOnce()
    const stored = {
        identity: snap.identity,
        chat: snap.chat,
        workspace: snap.workspace || {},
        tools: Array.isArray(snap.tools) ? snap.tools : [],
        background_tasks: Array.isArray(snap.background_tasks) ? snap.background_tasks : [],
        goals: Array.isArray(snap.goals) ? snap.goals : [],
        artifacts: Array.isArray(snap.artifacts) ? snap.artifacts : [],
        pull_requests: Array.isArray(snap.pull_requests) ? snap.pull_requests : [],
        context: snap.context || {},
    }
    overviewSnapCache.delete(key)
    overviewSnapCache.set(key, stored)
    while (overviewSnapCache.size > OV_CACHE_MAX) {
        const oldest = overviewSnapCache.keys().next().value
        overviewSnapCache.delete(oldest)
    }
    try {
        localStorage.setItem(OV_CACHE_KEY, JSON.stringify(Object.fromEntries(overviewSnapCache)))
    } catch { /* ignore storage errors */ }
}

let renderSeq = 0
let overviewRefreshTimer = null
let overviewRefreshForce = false
let overviewInflightKey = ''
let overviewInflightSeq = 0
let overviewTrailingRefresh = false
let lastOverviewChatKey = ''
const PENDING_BACKOFF_MS = [500, 1000, 1500, 2000]
const pendingRetryCount = new Map() // `${identity}:${chat}` -> retries used
export function scheduleOverviewRefresh(app, delayMs = 600, { force = false } = {}) {
    if (force) overviewRefreshForce = true
    if (overviewRefreshTimer) clearTimeout(overviewRefreshTimer)
    overviewRefreshTimer = setTimeout(() => {
        overviewRefreshTimer = null
        const useForce = overviewRefreshForce
        overviewRefreshForce = false
        const activeView = activeKind(app)
        if (sidePanelOpen && activeView !== 'home' && activeView !== 'newtab') {
            refreshWorkspaceStats(app, { force: useForce })
            return
        }
        render(app, { force: useForce })
    }, delayMs)
}
export function openUrl(app, rawUrl, { chat = app.chat, scopeKey = null, newTab = false } = {}) {
    const norm = normalizeBrowserUrl(rawUrl)
    if (!norm) return
    const key = scopeKey || panelKey(app, chat)
    tabStore.openTab(key, { kind: 'browser', url: norm, reuseBlank: !newTab })
    sidePanelOpen = true
    if (key === panelKey(app)) render(app, { force: false })
}
export function getContextInfo(app) {
    const key = panelKey(app)
    const fst = getFileState(key)
    const changes = changesState.get(key)
    const workspace = app.workspaceStats?.[app.chat]
    const placeId = app.row?.()?.place || app.meta?.[app.chat]?.place
    const placeSsh = app.life?.places?.some((p) => p.id === placeId && p.kind === 'ssh')
    const fileSsh = !!(fst.ssh || changes?.ssh || workspace?.ssh || placeSsh)
    const active = tabStore.activeTab(key)
    const chatTabs = tabStore.getChat(key)
    return {
        fileViewing: active && active.kind === 'file' ? active.data.viewing : null,
        fileRoot: fileSsh ? '' : (fst.root || changes?.root || workspace?.folder || ''),
        fileSsh,
        diffRoot: changes?.root || '',
        diffSsh: !!(changes?.ssh || placeSsh),
        artifactViewing: active && active.kind === 'artifact' ? active.data.viewing : null,
        tabCount: chatTabs.items.length,
    }
}
export function getTerminalContext(app) {
    const s = terms.get(panelKey(app))
    if (!s || !s.term) return null
    return {
        alive: !!s.alive,
        hasSelection: !!s.term.hasSelection(),
        getSelection: () => s.term.getSelection() || '',
        clearSelection: () => s.term.clearSelection(),
        paste: async () => {
            if (!s.term || !s.alive) return false
            if (!navigator.clipboard || !navigator.clipboard.readText) {
                toast(tt('无法读取剪贴板，请使用快捷键粘贴', 'Clipboard read unavailable; use keyboard paste'), { error: true })
                return false
            }
            try {
                const text = await navigator.clipboard.readText()
                if (text) s.term.paste(text)
                return true
            } catch {
                toast(tt('剪贴板权限被拒绝', 'Clipboard permission denied'), { error: true })
                return false
            }
        },
        selectAll: () => { s.term.selectAll(); s.term.focus() },
        clear: () => { s.term.clear(); s.term.focus() },
        scrollToBottom: () => { s.term.scrollToBottom(); s.term.focus() },
    }
}
export async function revertFile(app, relPath) {
    if (!relPath) return false
    if (!(await confirm({ title: tt(`撤销 ${relPath} 的改动？`, `Revert changes to ${relPath}?`), text: tt('该文件将恢复为最近一次提交的内容。', 'Uncommitted changes to this file will be lost.'), yes: tt('撤销', 'Revert'), danger: true }))) return false
    const key = panelKey(app)
    const r = await post('/api/app/place_changes', { action: 'revert', identity: app.identity.id, ...chatScope(app), path: relPath })
    if (!r.ok) { said(r); return false }
    changesState.delete(key)
    toast(tt(`已撤销 ${relPath}`, `Reverted ${relPath}`))
    if (panelKey(app) === key) {
        render(app, { force: true })
        refreshWorkspaceStats(app)
    }
    return true
}
export function copyViewingArtifact(app) {
    const active = tabStore.activeTab(panelKey(app))
    const v = active && active.kind === 'artifact' ? active.data.viewing : null
    if (v) copy(v.text || '', tt('Markdown 已复制', 'Markdown copied'))
}
export async function openViewingArtifactExternal(fullPath) {
    if (!fullPath) return
    const r = await post('/api/app/open_path', { path: fullPath })
    if (!r.ok) said(r)
}

export async function render(app, { force = false } = {}) {
    const main = $('.pg-main')
    const panel = $('.pg-panel')
    const ovFloat = $('.pg-ov-float')
    if (!panel) return
    const chat = app.chat
    const ovKey = panelKey(app, chat)
    const chatTabs = tabStore.getChat(ovKey)
    const active = tabStore.activeTab(ovKey)
    const shown = active ? active.kind : 'home'
    const viewingArt = active && active.kind === 'artifact' ? active.data.viewing : null
    const activeId = active ? active.id : 'home'
    const isFloatingOverview = !sidePanelOpen && !!ovFloat && isWideViewport() && overviewCardVisible
    const isSideHome = sidePanelOpen && (shown === 'home' || shown === 'newtab')
    const inflightKey = isFloatingOverview
        ? `float:${ovKey}`
        : (isSideHome ? `panel:${activeId}:${ovKey}` : '')

    if (!force && inflightKey && overviewInflightKey === inflightKey) {
        overviewTrailingRefresh = true
        return
    }

    const seq = ++renderSeq
    if (force) pendingRetryCount.delete(ovKey)
    if (inflightKey) {
        overviewInflightKey = inflightKey
        overviewInflightSeq = seq
        overviewTrailingRefresh = false
    } else {
        overviewInflightKey = ''
        overviewInflightSeq = 0
        overviewTrailingRefresh = false
    }

    if (main) {
        main.classList.toggle('has-panel', sidePanelOpen)
        main.classList.toggle('panel-expanded', sidePanelOpen && sidePanelExpanded)
    }
    const backdrop = $('.pg-panel-backdrop')
    if (backdrop) backdrop.classList.toggle('open', sidePanelOpen)
    const tog = $('.pg-bar .overview-toggle')
    if (tog) {
        tog.classList.toggle('on', sidePanelOpen)
        tog.setAttribute('aria-pressed', sidePanelOpen ? 'true' : 'false')
        tog.dataset.tip = sidePanelOpen ? tt('收起右侧边栏', 'Hide side panel') : tt('展开右侧边栏', 'Open side panel')
    }
    const head = panel.querySelector('.pg-panel-head')
    const pane = panel.querySelector('.pg-pane')
    const tlBtn = $('.pg-bar [data-act="timeline"]')
    const tlActive = sidePanelOpen && shown === 'timeline'
    if (tlBtn) {
        tlBtn.classList.toggle('on', tlActive)
        tlBtn.setAttribute('aria-pressed', tlActive ? 'true' : 'false')
    }
    if (!tlActive) {
        timelineStampKey = ''
        const prevTl = pane && pane.querySelector('.tl-host')
        if (prevTl) timeline.cancel(prevTl)
    }

    if (!sidePanelOpen) {
        // STATE 1: Right Side Panel CLOSED -> hide .pg-panel completely; show compact fit-content Overview float inside .pg-canvas
        syncNativeBrowser(app)
        panel.hidden = true
        panel.classList.remove('open')
        if (head) head.innerHTML = ''
        if (pane) { pane.innerHTML = ''; pane.dataset.view = '' }
        if (ovFloat) {
            if (isWideViewport() && overviewCardVisible) {
                ovFloat.hidden = false
                if (ovFloat.dataset.chatKey !== ovKey || !ovFloat.innerHTML) {
                    const cached = getCachedOverview(ovKey)
                    if (cached) {
                        ovFloat.innerHTML = buildOverviewCardHtml(app, cached)
                        wireOverviewHost(app, ovFloat)
                    } else {
                        ovFloat.innerHTML = buildOverviewSkeletonHtml()
                    }
                    ovFloat.dataset.chatKey = ovKey
                }
                let html = ''
                try {
                    html = await renderOverviewCard(app, { force })
                    if (seq !== renderSeq || panelKey(app) !== ovKey || sidePanelOpen) return
                    ovFloat.innerHTML = html
                    ovFloat.dataset.chatKey = ovKey
                    wireOverviewHost(app, ovFloat)
                } catch (err) {
                    if (seq === renderSeq && panelKey(app) === ovKey && !sidePanelOpen && !getCachedOverview(ovKey)) {
                        ovFloat.innerHTML = `<div class="ov-card">${buildOverviewCardHead()}<div class="ov-body">${problem({ error: String((err && err.message) || err || tt('加载失败', 'Failed to load')) }, { retry: 'overview-refresh' })}</div></div>`
                    }
                } finally {
                    if (overviewInflightSeq === seq) {
                        overviewInflightKey = ''
                        overviewInflightSeq = 0
                        const runTrailing = overviewTrailingRefresh
                        overviewTrailingRefresh = false
                        if (runTrailing && seq === renderSeq && panelKey(app) === ovKey && !sidePanelOpen) {
                            render(app, { force: false })
                        }
                    }
                }
            } else {
                ovFloat.hidden = true
                ovFloat.innerHTML = ''
                ovFloat.dataset.chatKey = ''
                refreshWorkspaceStats(app)
            }
        }
        return
    }

    // STATE 2: Right Side Panel OPEN -> hide floating Overview card immediately; render full-height complete Side Panel!
    if (ovFloat) {
        ovFloat.hidden = true
        ovFloat.innerHTML = ''
        ovFloat.dataset.chatKey = ''
    }
    panel.hidden = false
    panel.classList.add('open')

    const expBtn = ic(sidePanelExpanded ? 'minimize' : 'maximize',
        sidePanelExpanded ? tt('恢复分栏', 'Restore split') : tt('展开全宽', 'Expand panel'),
        { act: 'panel-expand', cls: sidePanelExpanded ? 'on' : '' })
    const closeBtn = ic('overview', tt('收起右侧边栏', 'Collapse side panel'), { act: 'tools-close', cls: 'on', keys: keysOf('tools') })

    if (head) {
        let artActs = ''
        if (viewingArt) {
            const copyLabel = artifactCopyLabel(artifactKind(viewingArt))
            if (copyLabel) artActs += ic('copy', copyLabel, { act: 'artifact-copy' })
            if (viewingArt.path) {
                artActs += revealButton(viewingArt.path)
                artActs += ic('external', tt('在外部打开本地文件', 'Open local file'), { act: 'artifact-open-external', attrs: `data-full="${esc(viewingArt.path)}"` })
            }
        }
        if (!chatTabs.items.length) {
            head.innerHTML = `<span class="grow"></span><span class="pg-panel-acts">${expBtn}${closeBtn}</span>`
        } else {
            const tabItems = chatTabs.items.map((tb) => {
                const isOn = !!(active && active.id === tb.id)
                let icName = tb.kind
                let label = toolName(tb.kind)
                let tip = label
                if (tb.kind === 'newtab') {
                    icName = 'home'
                    label = tt('新标签页', 'New tab')
                    tip = label
                } else if (tb.kind === 'browser') {
                    icName = 'browser'
                    label = tb.data.mode === 'agent'
                        ? tt('Agent 视图', 'Agent')
                        : (browserHostLabel(tb.data.url) || tt('新标签页', 'New tab'))
                    tip = tb.data.url || label
                } else if (tb.kind === 'file') {
                    icName = 'file'
                    label = fileTabLabel(tb.data.path)
                    tip = tb.data.path
                } else if (tb.kind === 'artifact') {
                    icName = 'file'
                    label = tb.data.name
                    tip = (tb.data.viewing && tb.data.viewing.path) || tb.data.name
                }
                return `<div class="pg-tab${isOn ? ' on' : ''}" role="tab" aria-selected="${isOn ? 'true' : 'false'}" data-tab-id="${esc(tb.id)}" title="${esc(tip)}">`
                    + `<button type="button" class="pg-tab-main" data-act="tab-select" data-tab-id="${esc(tb.id)}">${icon(icName, 13)}<span class="pg-tab-label">${esc(label)}</span></button>`
                    + `<button type="button" class="pg-tab-x" data-act="tab-close" data-tab-id="${esc(tb.id)}" aria-label="${esc(tt('关闭标签页', 'Close tab'))}">${icon('close', 11)}</button>`
                    + `</div>`
            }).join('')
            head.innerHTML = `<button type="button" class="pg-tab-home${!active ? ' on' : ''}" data-act="overview-back" data-tip="${esc(tt('概览', 'Overview'))}" aria-label="${esc(tt('概览', 'Overview'))}">${icon('home', 14)}</button>`
                + `<div class="pg-tabs" role="tablist">${tabItems}</div>`
                + `<button type="button" class="pg-tab-add" data-act="tab-new" data-tip="${esc(tt('新建标签页', 'New tab'))}" aria-label="${esc(tt('新建标签页', 'New tab'))}">${icon('plus', 13)}</button>`
                + `<span class="grow"></span><span class="pg-panel-acts">${artActs}${expBtn}${closeBtn}</span>`
            const strip = head.querySelector('.pg-tabs')
            if (strip) {
                strip.addEventListener('wheel', (e) => {
                    if (Math.abs(e.deltaY) > Math.abs(e.deltaX)) {
                        strip.scrollLeft += e.deltaY
                        e.preventDefault()
                    }
                }, { passive: false })
                strip.addEventListener('auxclick', (e) => {
                    if (e.button !== 1) return
                    const el = e.target.closest('.pg-tab[data-tab-id]')
                    if (el) { e.preventDefault(); closeTab(app, el.dataset.tabId) }
                })
                const onEl = strip.querySelector('.pg-tab.on')
                if (onEl && typeof onEl.scrollIntoView === 'function') {
                    onEl.scrollIntoView({ inline: 'nearest', block: 'nearest' })
                }
            }
        }
    }

    const viewKey = `${ovKey}/${activeId}`
    const sameView = pane.dataset.view === viewKey
    pane.dataset.view = viewKey

    // Synchronous / pure-local views render immediately with zero loading flash.
    if (shown === 'browser') {
        pane.innerHTML = `<div class="pg-view">${buildBrowserHtml(app, active)}</div>`
        wireView(app, pane, shown, active)
        syncNativeBrowser(app)
        return
    }
    if (shown === 'timeline') {
        if (!sameView || force || !pane.querySelector('.tl-host')) {
            pane.innerHTML = `<div class="pg-view"><div class="tl-host"></div></div>`
        }
        wireView(app, pane, shown, active)
        syncNativeBrowser(app)
        return
    }
    if (shown === 'file') {
        if (force && active && active.data && active.data.path) {
            active.data.error = null
            if (!active.data.viewing) pane.innerHTML = `<div class="pg-view">${loading()}</div>`
            syncNativeBrowser(app)
            await loadFileTab(app, chat, active, ovKey)
            return
        }
        pane.innerHTML = `<div class="pg-view">${buildFileHtml(active)}</div>`
        wireView(app, pane, shown, active)
        syncNativeBrowser(app)
        return
    }
    if (shown === 'artifact') {
        if (force && active && active.data && active.data.name) {
            active.data.error = null
            if (!active.data.viewing) pane.innerHTML = `<div class="pg-view" data-artifact-view>${loading()}</div>`
            syncNativeBrowser(app)
            await loadArtifactTab(app, chat, active, ovKey)
            return
        }
        pane.innerHTML = `<div class="pg-view" data-artifact-view>${buildArtifactHtml(active)}</div>`
        wireView(app, pane, shown, active)
        syncNativeBrowser(app)
        return
    }

    const isHomeView = shown === 'home' || shown === 'newtab' || shown === 'overview' || shown === 'context'
    if (isHomeView) {
        const isDraft = !!(app.isDraft && app.isDraft(chat))
        const cached = isDraft ? {} : getCachedOverview(ovKey)
        const existingBody = sameView ? pane.querySelector('.sp-home-body') : null
        if (!existingBody) {
            const bodyHtml = cached ? buildSideHomeBodyHtml(app, cached) : loading()
            pane.innerHTML = `<div class="pg-view">${buildSideHomeShellHtml(bodyHtml)}</div>`
            wireView(app, pane, shown, active)
        } else if (cached) {
            existingBody.innerHTML = buildSideHomeBodyHtml(app, cached)
        }
        syncNativeBrowser(app)
        if (isDraft) {
            if (overviewInflightSeq === seq) {
                overviewInflightKey = ''
                overviewInflightSeq = 0
                overviewTrailingRefresh = false
            }
            return
        }
        try {
            const snap = await fetchOverviewSnap(app, { force })
            const curActive = tabStore.activeTab(ovKey)
            if (seq !== renderSeq || panelKey(app) !== ovKey || !sidePanelOpen || (curActive ? curActive.id : 'home') !== activeId) return
            const bodyEl = pane.querySelector('.sp-home-body')
            if (bodyEl) {
                bodyEl.innerHTML = buildSideHomeBodyHtml(app, snap)
            } else {
                pane.innerHTML = `<div class="pg-view">${buildSideHomeHtml(app, snap)}</div>`
                wireView(app, pane, shown, active)
            }
            syncNativeBrowser(app)
        } catch (err) {
            const curActive = tabStore.activeTab(ovKey)
            if (seq === renderSeq && panelKey(app) === ovKey && sidePanelOpen && (curActive ? curActive.id : 'home') === activeId) {
                const bodyEl = pane.querySelector('.sp-home-body')
                const errHtml = problem({ error: String((err && err.message) || err || tt('加载失败', 'Failed to load')) }, { retry: 'tool-retry' })
                if (bodyEl) bodyEl.innerHTML = errHtml
                else pane.innerHTML = `<div class="pg-view">${errHtml}</div>`
            }
        } finally {
            if (overviewInflightSeq === seq) {
                overviewInflightKey = ''
                overviewInflightSeq = 0
                const runTrailing = overviewTrailingRefresh
                overviewTrailingRefresh = false
                if (runTrailing && seq === renderSeq && panelKey(app) === ovKey && sidePanelOpen && (activeKind(app) === 'home' || activeKind(app) === 'newtab')) {
                    render(app, { force: false })
                }
            }
        }
        return
    }

    let hadImmediate = false
    if (shown === 'files') {
        const st = getFileState(ovKey)
        if (st.loaded && !force) {
            const prevScroll = sameView ? ((pane.querySelector('.pane-scroll') && pane.querySelector('.pane-scroll').scrollTop) || 0) : 0
            pane.innerHTML = `<div class="pg-view">${buildFilesHtml(st)}</div>`
            wireView(app, pane, shown, active)
            if (prevScroll) { const sc = pane.querySelector('.pane-scroll'); if (sc) sc.scrollTop = prevScroll }
            syncNativeBrowser(app)
            hadImmediate = true
        }
    } else if (shown === 'changes') {
        const cached = changesState.get(ovKey)
        if (cached && !force) {
            const prevScroll = sameView ? ((pane.querySelector('.pane-scroll') && pane.querySelector('.pane-scroll').scrollTop) || 0) : 0
            pane.innerHTML = `<div class="pg-view">${buildChangesHtml(cached)}</div>`
            wireView(app, pane, shown, active)
            if (prevScroll) { const sc = pane.querySelector('.pane-scroll'); if (sc) sc.scrollTop = prevScroll }
            syncNativeBrowser(app)
            hadImmediate = true
        }
    }
    if (!hadImmediate && (force || !sameView || !pane.innerHTML)) {
        pane.innerHTML = `<div class="pg-view">${loading()}</div>`
        syncNativeBrowser(app)
    }

    const fn = VIEWS[shown] || VIEWS.home
    try {
        const html = await fn(app, { force, tab: active, hadImmediate })
        const curActive = tabStore.activeTab(ovKey)
        if (seq !== renderSeq || panelKey(app) !== ovKey || !sidePanelOpen || (curActive ? curActive.id : 'home') !== activeId) return
        if (html == null) return
        const prevScroll = (pane.querySelector('.pane-scroll') && pane.querySelector('.pane-scroll').scrollTop) || 0
        pane.innerHTML = `<div class="pg-view">${html}</div>`
        wireView(app, pane, shown, active)
        if (prevScroll) { const sc = pane.querySelector('.pane-scroll'); if (sc) sc.scrollTop = prevScroll }
        syncNativeBrowser(app)
    } catch (err) {
        const curActive = tabStore.activeTab(ovKey)
        if (seq === renderSeq && panelKey(app) === ovKey && sidePanelOpen && (curActive ? curActive.id : 'home') === activeId && !hadImmediate) {
            pane.innerHTML = `<div class="pg-view">${problem({ error: String((err && err.message) || err || tt('加载失败', 'Failed to load')) }, { retry: 'tool-retry' })}</div>`
        }
    }
}

function runs(app) {
    return (app.records[app.chat] || []).filter((r) => r.run && (r.event === 'outcome' || r.event === 'action')).map((r) => r.run)
}

const broke = (path) => problem(failed.get(path), { retry: 'tool-retry' })

function b64ToText(b64) {
    const raw = atob(b64), bytes = new Uint8Array(raw.length)
    for (let i = 0; i < raw.length; i++) bytes[i] = raw.charCodeAt(i)
    return new TextDecoder('utf-8').decode(bytes)
}

function termTheme() {
    const cs = getComputedStyle(document.documentElement)
    const v = (name, fb) => (cs.getPropertyValue(name) || '').trim() || fb
    const bg = v('--ar-bg', '#0e1726'), fg = v('--ar-fg', '#e6edf3'), acc = v('--ar-accent', '#4da6ff')
    return {
        background: bg, foreground: fg, cursor: acc, cursorAccent: bg,
        selectionBackground: v('--ar-raise', '#1f3652'),
        black: '#1f2937', red: v('--ar-outcome-failed', '#ff5c7a'), green: v('--ar-outcome-done', '#3ddc97'),
        yellow: v('--ar-outcome-refused', '#f5b14c'), blue: acc, magenta: v('--ar-outcome-unknown', '#b79cff'),
        cyan: v('--ar-chart-1', '#25a5b6'), white: fg,
    }
}

function closeTermSession(key) {
    const s = terms.get(key)
    if (!s) return
    s.closing = true
    if (s.es) { try { s.es.close() } catch { /* ignore */ } s.es = null }
    if (s.ro) { try { s.ro.disconnect() } catch { /* ignore */ } s.ro = null }
    if (s.term) { try { s.term.dispose() } catch { /* ignore */ } s.term = null }
    if (s.id) post('/api/app/terminal', { action: 'close', id: s.id })
    if (s.wrap && s.wrap.parentNode) s.wrap.parentNode.removeChild(s.wrap)
    terms.delete(key)
}

async function renderTerminal(app, container) {
    const id = app.identity && app.identity.id
    const chat = app.chat
    const key = panelKey(app, chat, id)
    let s = terms.get(key)
    if (!s) {
        s = { id: null, cwd: '', shell: '', mode: 'shell', term: null, fit: null, ro: null, es: null, lastSeq: 0, wrap: null, host: null, alive: false, closing: false }
        terms.set(key, s)
    }
    if (!s.wrap) {
        s.wrap = document.createElement('div')
        s.wrap.className = 'term-wrap'
        s.wrap.innerHTML = `<div class="term-bar">
            <div class="seg term-mode">
                <button type="button" data-tmode="shell" class="on">${tt('终端', 'Shell')}</button>
                <button type="button" data-tmode="log">${tt('日志', 'Log')}</button>
            </div>
            <span class="term-meta" data-meta></span>
            <span class="grow"></span>
            ${ic('trash', tt('清屏', 'Clear'), { attrs: 'data-tact="clear"' })}
            ${ic('retry', tt('重启终端', 'Restart shell'), { attrs: 'data-tact="restart"' })}
            ${ic('maximize', tt('最大化终端', 'Maximize terminal'), { attrs: 'data-tact="max"' })}
            ${ic('close', tt('关闭终端', 'Close terminal'), { attrs: 'data-tact="close"', keys: keysOf('terminal') })}
        </div>
        <div class="term-host" data-host></div>
        <div class="term-log" data-log hidden></div>`
        s.host = s.wrap.querySelector('[data-host]')
        s.wrap.addEventListener('click', async (e) => {
            const mb = e.target.closest('[data-tmode]')
            if (mb) {
                s.mode = mb.dataset.tmode
                updateTermMode(app, s)
                return
            }
            const ab = e.target.closest('[data-tact]')
            if (!ab) return
            const act = ab.dataset.tact
            if (act === 'clear' && s.term) s.term.clear()
            else if (act === 'restart') {
                closeTermSession(key)
                syncTerminal(app)
            } else if (act === 'max') {
                terminalMaximized = !terminalMaximized
                const drawer = $('.pg-term-drawer')
                if (drawer) drawer.classList.toggle('maximized', terminalMaximized)
                ab.innerHTML = icon(terminalMaximized ? 'minimize' : 'maximize')
                ab.dataset.tip = terminalMaximized ? tt('还原终端高度', 'Restore terminal height') : tt('最大化终端', 'Maximize terminal')
                requestAnimationFrame(() => { try { s.fit && s.fit.fit(); s.term && s.term.focus() } catch { /* ignore */ } })
            } else if (act === 'close') {
                closeTerminal(app)
            }
        })
    }
    if (s.wrap.parentNode !== container) {
        detachLiveTerminal(container)
        container.innerHTML = ''
        container.appendChild(s.wrap)
    }
    updateTermMode(app, s)
    if (s.mode === 'shell' && !s.id && !s.starting) {
        await startTermSession(app, chat, s, key, id)
    } else {
        if (s.mode === 'shell' && s.id && s.alive) ensureTermStream(s)
        if (s.term) {
            s.term.options.theme = termTheme()
            requestAnimationFrame(() => { try { s.fit && s.fit.fit(); s.term.focus() } catch { /* ignore */ } })
        }
    }
}

async function updateTermMode(app, s) {
    s.wrap.querySelectorAll('[data-tmode]').forEach((b) => b.classList.toggle('on', b.dataset.tmode === s.mode))
    const logEl = s.wrap.querySelector('[data-log]')
    s.host.hidden = s.mode !== 'shell'
    logEl.hidden = s.mode !== 'log'
    if (s.mode === 'log') {
        pauseTermStream(s)
        const run = runs(app).slice(-1)[0]
        if (!run) { logEl.innerHTML = empty(tt('暂无任务输出', 'No agent task output yet'), ''); return }
        const row = await get('/api/sessions/show', { id: run, lines: 120 })
        if (!row) { logEl.innerHTML = broke('/api/sessions/show'); return }
        const lines = row.agents ? row.agents.flatMap((a) => a.lines || []) : []
        logEl.innerHTML = `<div class="vt">${esc(run)}</div>` + (lines.length ? `<div class="term">${esc(lines.join('\n'))}</div>` : empty(tt('无输出', 'No output')))
    } else {
        if (terminalOpen && s.id && s.alive) ensureTermStream(s)
        if (s.term) {
            requestAnimationFrame(() => { try { s.fit && s.fit.fit(); s.term.focus() } catch { /* ignore */ } })
        }
    }
}

function ensureTermStream(s) {
    if (!terminalOpen || !s || !s.id || !s.alive || s.closing || s.es || s.mode !== 'shell') return
    const tok = sessionKey()
    const after = s.lastSeq ? `&after=${encodeURIComponent(s.lastSeq)}` : ''
    const streamUrl = `/api/app/terminal?action=stream&id=${encodeURIComponent(s.id)}${after}` + (tok ? `&token=${encodeURIComponent(tok)}` : '')
    const es = new EventSource(streamUrl)
    s.es = es
    const metaEl = s.wrap ? s.wrap.querySelector('[data-meta]') : null
    es.onmessage = (ev) => {
        if (s.es !== es) return
        try {
            const msg = JSON.parse(ev.data)
            const seq = Number(msg.seq) || 0
            if (seq && seq <= (s.lastSeq || 0)) return
            if (seq) s.lastSeq = seq
            const text = b64ToText(msg.data || '')
            if (s.term) s.term.write(text)
            else if (s.host) {
                const pre = s.host.querySelector('pre')
                if (pre) { pre.textContent += text; pre.scrollTop = pre.scrollHeight }
            }
        } catch { /* ignore */ }
    }
    es.addEventListener('exit', (ev) => {
        if (s.es !== es) return
        s.alive = false
        pauseTermStream(s)
        let code = 0
        try { code = JSON.parse(ev.data).exit_code } catch { /* ignore */ }
        if (s.term) s.term.writeln(`\r\n\x1b[2m[exited: ${code}]\x1b[0m`)
        if (metaEl) metaEl.textContent = `${s.shell} · ${tt('已退出', 'exited')}`
    })
}

async function startTermSession(app, chat, s, key = panelKey(app, chat), id = app.identity && app.identity.id) {
    s.starting = true
    const metaEl = s.wrap.querySelector('[data-meta]')
    metaEl.textContent = tt('启动中…', 'Starting…')
    await new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)))
    if (s.closing) { s.starting = false; return }
    const cs = getComputedStyle(document.documentElement)
    const fontFamily = (cs.getPropertyValue('--ar-mono') || '').trim() || 'monospace'
    const hasXterm = typeof window.Terminal === 'function'
    let cols = 100, rows = 14
    const fitNow = (sync = false) => {
        if (!s.fit || !s.term || s.host.hidden || s.host.clientWidth < 80) return
        try {
            s.fit.fit()
            if (sync && s.id && s.alive) post('/api/app/terminal', { action: 'resize', id: s.id, cols: s.term.cols, rows: s.term.rows })
        } catch { /* ignore */ }
    }
    if (hasXterm) {
        s.host.innerHTML = ''
        s.term = new window.Terminal({
            cursorBlink: true, fontSize: 13, fontFamily, theme: termTheme(), scrollback: 3000,
            allowProposedApi: false, convertEol: false,
        })
        if (window.FitAddon && window.FitAddon.FitAddon) {
            s.fit = new window.FitAddon.FitAddon()
            s.term.loadAddon(s.fit)
        }
        s.term.open(s.host)
        fitNow(false)
        if (s.term.cols && s.term.cols >= 40) cols = s.term.cols
        if (s.term.rows && s.term.rows >= 4) rows = s.term.rows
    } else {
        s.host.innerHTML = `<pre class="term fallback"></pre><input class="field term-in" placeholder="${tt('输入命令后按回车', 'Type a command and press Enter')}">`
    }
    const sshAuth = pendingSshAuth
    pendingSshAuth = null
    const r = await post('/api/app/terminal', {
        action: 'open', identity: id, ...chatScope(app, chat), cols, rows,
        ...(sshAuth ? { ssh_auth: sshAuth } : {}),
    })
    s.starting = false
    if (!r.ok || !r.data || !r.data.id) {
        metaEl.textContent = tt('启动失败', 'Failed')
        if (s.term) s.term.writeln(`\r\n\x1b[31m${r.error || 'Unable to start terminal'}\x1b[0m`)
        return
    }
    s.id = r.data.id; s.cwd = r.data.cwd || ''; s.shell = r.data.shell || ''; s.alive = true
    if (s.term && r.data.pty === 'pipe') s.term.options.convertEol = true
    metaEl.textContent = `${s.shell}${s.cwd ? ' · ' + s.cwd.split(/[\\/]/).filter(Boolean).slice(-1)[0] : ''}`
    metaEl.title = s.cwd
    if (s.term) {
        const pasteFromClipboard = async () => {
            if (!s.term || !s.alive || !navigator.clipboard || !navigator.clipboard.readText) return
            try {
                const text = await navigator.clipboard.readText()
                if (text) s.term.paste(text)
            } catch { /* clipboard permission denied */ }
        }
        s.term.attachCustomKeyEventHandler((e) => {
            if (e.type !== 'keydown') return true
            const key = (e.key || '').toLowerCase()
            const mod = e.ctrlKey || e.metaKey
            if (mod && key === '`') return false // let global Ctrl+` toggle drawer
            if (mod && key === 'v') {
                if (e.shiftKey) { e.preventDefault(); pasteFromClipboard() }
                return false
            }
            if (e.shiftKey && key === 'insert') {
                e.preventDefault()
                pasteFromClipboard()
                return false
            }
            if (mod && key === 'c' && (e.shiftKey || s.term.hasSelection())) {
                const sel = s.term.getSelection()
                if (sel) {
                    e.preventDefault()
                    copy(sel, tt('已复制', 'Copied'))
                    s.term.clearSelection()
                    return false
                }
            }
            return true
        })
        s.term.onData((data) => { if (s.id && s.alive) post('/api/app/terminal', { action: 'input', id: s.id, data }) })
        let resizeTimer = null
        const scheduleFit = () => {
            clearTimeout(resizeTimer)
            resizeTimer = setTimeout(() => fitNow(true), 50)
        }
        if (typeof ResizeObserver === 'function') {
            s.ro = new ResizeObserver(() => {
                if (!s.fit || !s.term || s.host.hidden || !s.host.offsetWidth) return
                scheduleFit()
            })
            s.ro.observe(s.host)
        }
        if (document.fonts && document.fonts.ready) document.fonts.ready.then(() => { if (!s.closing) scheduleFit() })
        scheduleFit()
        s.term.focus()
    } else {
        const inp = s.host.querySelector('.term-in')
        inp.addEventListener('keydown', (e) => {
            if (e.key === 'Enter') {
                e.preventDefault()
                const val = inp.value + '\r\n'; inp.value = ''
                if (s.id && s.alive) post('/api/app/terminal', { action: 'input', id: s.id, data: val })
            }
        })
    }
    if (terminalOpen && panelKey(app) === key) ensureTermStream(s)
}

function highlightCode(text, lang) {
    if (window.hljs) {
        try {
            if (lang && window.hljs.getLanguage(lang)) return window.hljs.highlight(text, { language: lang, ignoreIllegals: true }).value
            return window.hljs.highlightAuto(text).value
        } catch { /* fallback */ }
    }
    return esc(text)
}

function splitHighlightedLines(html) {
    const lines = String(html || '').split('\n')
    const open = []
    return lines.map((raw) => {
        const prefix = open.join('')
        const re = /<(\/?)(span\b[^>]*)>/gi
        let m
        while ((m = re.exec(raw))) {
            if (m[1]) open.pop()
            else open.push(`<${m[2]}>`)
        }
        return prefix + raw + '</span>'.repeat(open.length)
    })
}

const GIT_CONFLICT_CODES = new Set(['UU', 'AA', 'DD', 'AU', 'UA', 'DU', 'UD', 'U'])

export function gitStatusBadge(raw) {
    const code = String(raw || '').trim()
    if (!code) return null
    if (GIT_CONFLICT_CODES.has(code)) return { letter: '!', kind: 'conflict', label: tt('冲突', 'Conflict') }
    if (code === '??') return { letter: 'U', kind: 'untracked', label: tt('未跟踪', 'Untracked') }
    if (code === '!!') return { letter: 'I', kind: 'ignored', label: tt('已忽略', 'Ignored') }
    if (code.includes('D')) return { letter: 'D', kind: 'deleted', label: tt('已删除', 'Deleted') }
    if (code.startsWith('R')) return { letter: 'R', kind: 'renamed', label: tt('已重命名', 'Renamed') }
    if (code.startsWith('C')) return { letter: 'C', kind: 'copied', label: tt('已复制', 'Copied') }
    if (code.startsWith('A')) return { letter: 'A', kind: 'added', label: tt('已新增', 'Added') }
    if (code.startsWith('T')) return { letter: 'T', kind: 'type', label: tt('类型已变更', 'Type changed') }
    if (code.includes('M')) return { letter: 'M', kind: 'modified', label: tt('已修改', 'Modified') }
    return { letter: code[0].toUpperCase(), kind: 'modified', label: code }
}

function renderGitStatusBadge(raw, tag = 'span') {
    const b = gitStatusBadge(raw)
    if (!b) return ''
    return `<${tag} class="ft-st st-${b.kind}" title="${esc(b.label)}" aria-label="${esc(b.label)}">${esc(b.letter)}</${tag}>`
}

function renderTreeRows(st, relPath, depth) {
    const entries = st.children.get(relPath) || []
    if (!entries.length && depth === 0) return empty(tt('文件夹为空', 'Empty folder'))
    return entries.map((f) => {
        const isOpen = f.dir && st.expanded.has(f.path)
        const pad = 8 + depth * 14
        const stBadge = renderGitStatusBadge(f.status, 'em')
        const row = `<button type="button" class="ft-row${f.dir ? ' dir' : ''}" style="padding-left:${pad}px" data-ft-path="${esc(f.path)}" data-ft-dir="${f.dir ? '1' : '0'}">`
            + (f.dir ? `<span class="ft-tw">${icon(isOpen ? 'down' : 'right', 11)}</span>` : '<span class="ft-tw"></span>')
            + `${icon(f.dir ? 'folder' : 'file', 14)}<span class="ft-name">${esc(f.name)}</span>${stBadge}</button>`
        return row + (isOpen ? renderTreeRows(st, f.path, depth + 1) : '')
    }).join('')
}

function formatSize(n) {
    if (n == null) return ''
    return n < 1024 ? `${n} B` : n < 1048576 ? `${(n / 1024).toFixed(1)} KB` : `${(n / 1048576).toFixed(1)} MB`
}

async function fetchOverviewSnap(app, { force = false } = {}) {
    const id = app.identity.id
    const chat = app.chat
    if (app.isDraft && app.isDraft(chat)) return {}
    const cacheKey = panelKey(app, chat, id)
    if (force) pendingRetryCount.delete(cacheKey)
    const params = force ? { identity: id, chat, refresh: '1' } : { identity: id, chat }
    const snap = await get('/api/app/overview', params)
    if (!snap) return {}
    saveCachedOverview(cacheKey, snap)
    const ws = snap.workspace || {}
    if (app.updateWorkspaceStats && app.identity && app.identity.id === id) app.updateWorkspaceStats(chat, ws, id)
    if (snap.pull_requests_pending || snap.git_pending) {
        if (panelKey(app) === cacheKey) {
            const tries = pendingRetryCount.get(cacheKey) || 0
            if (tries < PENDING_BACKOFF_MS.length) {
                pendingRetryCount.set(cacheKey, tries + 1)
                scheduleOverviewRefresh(app, PENDING_BACKOFF_MS[tries], { force: false })
            }
        }
    } else {
        pendingRetryCount.delete(cacheKey)
    }
    return snap
}

export function prStateClass(pr) {
    const st = String((pr && pr.state) || 'OPEN').toUpperCase()
    if (st === 'MERGED') return 'is-merged'
    if (st === 'CLOSED') return 'is-closed'
    if (pr && (pr.draft || pr.isDraft || st === 'DRAFT')) return 'is-draft'
    return 'is-open'
}

function buildOverviewSections(app, snap, { mode = 'card' } = {}) {
    const isFull = mode === 'full'
    const baseTools = Array.isArray(snap.tools) && snap.tools.length ? snap.tools : [
        { id: 'changes', label: 'Review', available: false, badge: 0 },
        { id: 'files', label: 'Files', available: false },
        { id: 'terminal', label: 'Terminal', available: true },
        { id: 'plugins', label: 'Plugins', available: true },
    ]
    const tools = isFull && !baseTools.some((t) => t.id === 'browser')
        ? [...baseTools.slice(0, 3), { id: 'browser', label: 'Browser', available: true }, ...baseTools.slice(3)]
        : baseTools
    const toolLabel = (t) => ({
        changes: tt('审查与改动', 'Review'),
        files: isFull ? tt('打开文件', 'Open File') : tt('文件', 'Files'),
        terminal: tt('终端', 'Terminal'),
        browser: tt('浏览器', 'Browser'),
        plugins: tt('插件', 'Plugins'),
    }[t.id] || t.label || t.id)
    const unavailableReason = (t) => (t.id === 'changes'
        ? tt('需要本地 Git 工作区', 'Requires a local Git workspace')
        : tt('未绑定项目目录', 'No workspace attached'))
    const toolsHtml = `<div class="${isFull ? 'sp-tools' : 'ov-tools'}">`
        + tools.map((t) => {
            const avail = t.available !== false
            if (!avail) {
                return `<button type="button" class="ov-tool is-unavailable" disabled aria-disabled="true" data-tip="${esc(unavailableReason(t))}">`
                    + `${icon(t.id, 14)}<span>${esc(toolLabel(t))}</span></button>`
            }
            const act = t.id === 'plugins' ? 'settings' : t.id === 'terminal' ? 'terminal-toggle' : 'tool'
            const arg = t.id === 'plugins' ? 'mcp' : t.id === 'terminal' ? '' : t.id
            const badge = t.badge > 0 ? `<span class="ov-badge">${t.badge}</span>` : ''
            const chev = t.id === 'plugins' ? icon('right', 12) : ''
            return `<button type="button" class="ov-tool" data-act="${act}"${arg ? ` data-arg="${esc(arg)}"` : ''}>`
                + `${icon(t.id, 14)}<span>${esc(toolLabel(t))}</span>${badge}${chev}</button>`
        }).join('')
        + `</div>`

    const secCls = isFull ? 'sp-sec' : 'ov-sec'
    const expPrefix = panelKey(app)

    // Pull Requests (clean borderless rows, state-colored PR icon, regular #num, hover chevron, first 4 + See all up to 20)
    const prs = Array.isArray(snap.pull_requests) ? snap.pull_requests : []
    const prExpKey = `${expPrefix}:prs`
    const prShowAll = expandedLists.has(prExpKey)
    const visiblePrs = prShowAll ? prs : prs.slice(0, 4)
    const prHtml = prs.length
        ? `<details class="${secCls}" open><summary class="ov-sec-h"><span>${tt('拉取请求', 'Pull Requests')}</span><span class="ov-cnt">${prs.length}</span></summary><div class="ov-list">`
            + visiblePrs.map((pr) => {
                const stateCls = prStateClass(pr)
                const tipState = stateCls === 'is-draft' ? ` · ${tt('草稿', 'Draft')}`
                    : stateCls === 'is-merged' ? ` · ${tt('已合并', 'Merged')}`
                    : stateCls === 'is-closed' ? ` · ${tt('已关闭', 'Closed')}` : ''
                return `<a class="ov-row ov-pr ${stateCls}" href="${esc(pr.url || '#')}" target="_blank" rel="noopener noreferrer" title="#${esc(pr.number)}${tipState} ${esc(pr.title)}">`
                    + `${icon('pr', 13)}<span class="ov-txt"><span class="ov-pr-num">#${esc(pr.number)}</span>${esc(pr.title)}</span><span class="ov-pr-ext">${icon('right', 12)}</span></a>`
            }).join('')
            + (prs.length > 4 ? `<button type="button" class="ov-more" data-ov-more="${esc(prExpKey)}">${prShowAll ? tt('收起', 'Show less') : tt('查看全部', 'See all')}</button>` : '')
            + `</div></details>`
        : ''

    // Background Tasks (collapsed by default in floating card; expanded first 4 + See all in full Side Panel!)
    const bgTasks = Array.isArray(snap.background_tasks) ? snap.background_tasks : []
    const taskExpKey = `${expPrefix}:tasks`
    const taskShowAll = expandedLists.has(taskExpKey)
    const visibleTasks = taskShowAll ? bgTasks : bgTasks.slice(0, 4)
    const tasksHtml = bgTasks.length
        ? `<details class="${secCls}"${isFull ? ' open' : ''}><summary class="ov-sec-h"><span>${tt('后台任务', 'Background Tasks')}</span><span class="ov-cnt">${bgTasks.length}</span></summary><div class="ov-list">`
            + visibleTasks.map((t) => `<div class="ov-row"><span class="ov-dot ${esc(t.status || 'running')}"></span><span class="ov-txt">${esc(t.title || t.id)}</span></div>`).join('')
            + (bgTasks.length > 4 ? `<button type="button" class="ov-more" data-ov-more="${esc(taskExpKey)}">${taskShowAll ? tt('收起', 'Show less') : tt('查看全部', 'See all')}</button>` : '')
            + `</div></details>`
        : ''

    // Host-managed Preview Services (visible only when 1+ managed preview services exist; click opens, × stops)
    const previews = Array.isArray(snap.previews) ? snap.previews : []
    const previewsHtml = previews.length
        ? `<details class="${secCls}" open><summary class="ov-sec-h"><span>${tt('预览服务', 'Previews')}</span><span class="ov-cnt">${previews.length}</span></summary><div class="ov-list">`
            + previews.map((p) => {
                const alive = p.alive !== false
                const portTag = p.port ? `<span class="ov-prev-port">:${esc(String(p.port))}</span>` : ''
                const stopTip = alive ? tt('停止服务', 'Stop service') : tt('移除', 'Dismiss')
                return `<div class="ov-row ov-prev">`
                    + `<button type="button" class="ov-prev-main" data-prev-open="${esc(p.url || '')}" title="${esc(p.url || '')}">`
                    + `<span class="ov-dot ${alive ? 'done' : 'cancelled'}"></span>`
                    + `<span class="ov-txt">${esc(p.title || p.url || p.id)}</span>${portTag}</button>`
                    + `<button type="button" class="ov-prev-stop" data-prev-stop="${esc(p.id)}" aria-label="${esc(stopTip)}" title="${esc(stopTip)}">${icon('close', 12)}</button>`
                    + `</div>`
            }).join('')
            + `</div></details>`
        : ''

    // Goals (collapsed by default in floating card; expanded in full Side Panel!)
    const goals = Array.isArray(snap.goals) ? snap.goals : []
    const goalsHtml = goals.length
        ? `<details class="${secCls}"${isFull ? ' open' : ''}><summary class="ov-sec-h"><span>${tt('目标与计划', 'Goals')}</span><span class="ov-cnt">${goals.length}</span></summary><div class="ov-list">`
            + goals.map((g) => `<div class="ov-row ov-goal${g.done ? ' done' : ''}"><span class="ov-chk">${g.done ? '☑' : '☐'}</span><span class="ov-txt">${esc(g.text)}</span></div>`).join('')
            + `</div></details>`
        : ''

    // Artifacts (open by default, first 4 + See all like Antigravity 2.0; clickable -> opens Markdown Artifact viewer)
    const arts = Array.isArray(snap.artifacts) ? snap.artifacts : []
    const artExpKey = `${expPrefix}:arts`
    const artShowAll = expandedLists.has(artExpKey)
    const visibleArts = artShowAll ? arts : arts.slice(0, 4)
    const artHtml = arts.length
        ? `<details class="${secCls}" open><summary class="ov-sec-h"><span>${tt('产物文档', 'Artifacts')}</span><span class="ov-cnt">${arts.length}</span></summary><div class="ov-list">`
            + visibleArts.map((a) => `<button type="button" class="ov-row ov-art" data-art-open="${esc(a.name)}" title="${esc(a.path || a.name)}">`
                + `${icon('file', 13)}<span class="ov-txt">${esc(a.title || a.name)}</span></button>`).join('')
            + (arts.length > 4 ? `<button type="button" class="ov-more" data-ov-more="${esc(artExpKey)}">${artShowAll ? tt('收起', 'Show less') : tt('查看全部', 'See all')}</button>` : '')
            + `</div></details>`
        : ''

    return { toolsHtml, prHtml, tasksHtml, previewsHtml, goalsHtml, artHtml }
}

function buildOverviewCardHead() {
    return `<div class="ov-card-head">`
        + `<span class="ov-card-title">${esc(tt('概览', 'Overview'))}</span>`
        + `<span class="ov-card-acts">`
        + ic('moreVert', tt('概览操作', 'Overview actions'), { act: 'overview-menu' })
        + `</span></div>`
}

function buildOverviewCardHtml(app, snap) {
    const { toolsHtml, prHtml, tasksHtml, previewsHtml, goalsHtml, artHtml } = buildOverviewSections(app, snap, { mode: 'card' })
    return `<div class="ov-card">${buildOverviewCardHead()}<div class="ov-body">${toolsHtml}${previewsHtml}${prHtml}${tasksHtml}${goalsHtml}${artHtml}</div></div>`
}

function buildOverviewSkeletonHtml() {
    return `<div class="ov-card">${buildOverviewCardHead()}<div class="ov-body">${loading()}</div></div>`
}

async function renderOverviewCard(app, { force = false } = {}) {
    const snap = await fetchOverviewSnap(app, { force })
    return buildOverviewCardHtml(app, snap)
}

function wireOverviewHost(app, host) {
    host.onclick = async (e) => {
        const prevStop = e.target.closest('[data-prev-stop]')
        if (prevStop) {
            const id = prevStop.dataset.prevStop
            if (!id) return
            const r = await post('/api/app/previews', {
                action: 'stop',
                identity: app.identity && app.identity.id,
                chat: app.chat,
                id,
            })
            if (!r.ok) { said(r); return }
            overviewSnapCache.delete(panelKey(app))
            render(app, { force: true })
            return
        }
        const prevOpen = e.target.closest('[data-prev-open]')
        if (prevOpen) {
            const url = prevOpen.dataset.prevOpen
            if (url) openUrl(app, url)
            return
        }
        const artOpen = e.target.closest('[data-art-open]')
        if (artOpen) { openArtifact(app, artOpen.dataset.artOpen); return }
        const more = e.target.closest('[data-ov-more]')
        if (more) {
            const k = more.dataset.ovMore
            if (expandedLists.has(k)) expandedLists.delete(k)
            else expandedLists.add(k)
            render(app, { force: false })
        }
    }
}

function buildSideHomeShellHtml(bodyHtml) {
    return `<div class="pane-scroll sp-home"><div class="sp-home-in">`
        + `<div class="sp-search-row"><form class="sp-search-box">${icon('search', 14)}`
        + `<input type="search" class="sp-search-in" placeholder="${esc(tt('搜索工作区文件或输入网址…', 'Search files or enter a URL'))}" autocomplete="off" spellcheck="false">`
        + `</form>${ic('moreVert', tt('侧边栏操作', 'Side panel actions'), { act: 'overview-menu' })}`
        + `<div class="sp-search-pop" hidden></div></div>`
        + `<div class="sp-home-body">${bodyHtml}</div>`
        + `</div></div>`
}

function buildSideHomeBodyHtml(app, snap) {
    const { toolsHtml, prHtml, tasksHtml, previewsHtml, goalsHtml, artHtml } = buildOverviewSections(app, snap || {}, { mode: 'full' })
    return `${toolsHtml}${previewsHtml}${artHtml}${prHtml}${tasksHtml}${goalsHtml}`
}

function buildSideHomeHtml(app, snap) {
    return buildSideHomeShellHtml(buildSideHomeBodyHtml(app, snap))
}

export function artifactKind(artifact) {
    const mime = String(artifact?.mime || '').toLowerCase()
    const name = String(artifact?.name || '')
    if (artifact?.is_video || mime.startsWith('video/') || /\.(mp4|webm|ogv|mov)$/i.test(name)) return 'video'
    if (artifact?.is_image || mime.startsWith('image/') || /\.(png|jpe?g|webp|svg)$/i.test(name)) return 'image'
    if (mime === 'text/html' || /\.html?$/i.test(name)) return 'html'
    return 'markdown'
}

export function artifactCopyLabel(kind) {
    if (kind === 'markdown') return tt('复制 Markdown', 'Copy Markdown')
    if (kind === 'html') return tt('复制 HTML', 'Copy HTML')
    return ''
}

function buildArtifactHtml(tab) {
    const viewing = tab && tab.data ? tab.data.viewing : null
    if (!viewing) {
        if (tab && tab.data && tab.data.error) return problem(tab.data.error, { retry: 'tool-retry' })
        return loading()
    }
    const kind = artifactKind(viewing)
    if (kind === 'video') {
        const rawBase = String(viewing.url || '')
        const tok = sessionKey()
        const src = rawBase && tok && !/[?&]token=/.test(rawBase)
            ? `${rawBase}${rawBase.includes('?') ? '&' : '?'}token=${encodeURIComponent(tok)}`
            : rawBase
        return `<div class="pane-scroll"><div class="art-vid-panel"><video class="art-vid" src="${esc(src)}" controls preload="metadata" playsinline></video></div></div>`
    }
    if (kind === 'image') {
        const rawBase = String(viewing.url || '')
        const tok = sessionKey()
        const src = rawBase && tok && !/[?&]token=/.test(rawBase)
            ? `${rawBase}${rawBase.includes('?') ? '&' : '?'}token=${encodeURIComponent(tok)}`
            : rawBase
        return `<div class="pane-scroll"><div class="art-img-panel"><img class="art-img" src="${esc(src)}" alt="${esc(viewing.title || viewing.name || '')}"></div></div>`
    }
    if (kind === 'html') {
        const viewMode = (tab && tab.data && tab.data.artMode) === 'source' ? 'source' : 'preview'
        const bar = `<div class="art-wg-bar"><div class="seg">`
            + `<button type="button" data-art-mode="preview" class="${viewMode === 'preview' ? 'on' : ''}">${tt('预览', 'Preview')}</button>`
            + `<button type="button" data-art-mode="source" class="${viewMode === 'source' ? 'on' : ''}">${tt('源码', 'Source')}</button>`
            + `</div></div>`
        if (viewMode === 'source') {
            return `<div class="art-wg">${bar}<div class="pane-scroll"><pre class="art-wg-src"><code>${esc(viewing.text || '')}</code></pre></div></div>`
        }
        return `<div class="art-wg">${bar}<div class="art-wg-stage"></div></div>`
    }
    const aq = tab && tab.data ? tab.data.artifactQuery : null
    const resolveMediaSrc = aq
        ? (target) => {
            const rawTarget = String(target || '').trim()
            if (!rawTarget) return ''
            const clean = rawTarget.replace(/^\.[\\/]/, '')
            const isSiblingArtifact = !/[\\/]/.test(clean) && !clean.includes('..') && !/^[a-zA-Z]:/.test(clean)
            const tok = sessionKey()
            if (isSiblingArtifact) {
                const q = new URLSearchParams({
                    identity: aq.identity || '',
                    chat: aq.chat || '',
                    name: clean,
                    raw: '1',
                    project_fallback: '1',
                })
                if (tok) q.set('token', tok)
                return `/api/app/artifact?${q.toString()}`
            }
            const q = new URLSearchParams({
                identity: aq.identity || '',
                ...(aq.chat ? { chat: aq.chat } : {}),
                path: rawTarget,
                raw: '1',
            })
            if (tok) q.set('token', tok)
            return `/api/app/place_file?${q.toString()}`
        }
        : null
    return `<div class="pane-scroll"><div class="art-view md">${markdown(viewing.text || '', resolveMediaSrc ? { resolveMediaSrc } : {})}</div></div>`
}

function buildBrowserHtml(app, tab) {
    const st = (tab && tab.data) || { mode: 'preview', url: '', history: [], index: -1, nonce: 0 }
    const run = runs(app).slice(-1)[0]
    const hasUrl = !!st.url
    const native = hasNativeBrowser()
    const canBack = native ? hasUrl : st.index > 0
    const canFwd = native ? hasUrl : (st.index >= 0 && st.index < st.history.length - 1)
    const bar = `<div class="br-bar">
        ${ic('arrowLeft', tt('后退', 'Back'), { act: 'br-back', attrs: canBack ? '' : 'disabled' })}
        ${ic('arrowRight', tt('前进', 'Forward'), { act: 'br-fwd', attrs: canFwd ? '' : 'disabled' })}
        ${ic('retry', tt('刷新', 'Reload'), { act: 'br-reload', attrs: hasUrl ? '' : 'disabled' })}
        <form class="br-form"><input class="field br-url" value="${esc(st.url)}" spellcheck="false" aria-label="URL" placeholder="${tt('输入网址按回车打开…', 'Enter a URL and press Enter…')}"></form>
        <button type="button" class="br-agent-tog${st.mode === 'agent' ? ' on' : ''}" data-act="br-agent" data-tip="${esc(tt('切换 Agent 浏览器视图', 'Toggle Agent browser view'))}">${tt('Agent 视图', 'Agent')}</button>
        ${ic('external', tt('在外部浏览器打开', 'Open in external browser'), { act: 'br-ext', attrs: hasUrl ? '' : 'disabled' })}
    </div>`
    if (st.mode === 'agent') {
        if (!run) return bar + `<div class="br-blank">${icon('browser', 24)}<b>${tt('暂无 Agent 浏览器画面', 'No agent browser view')}</b></div>`
        return bar + `<div class="frame"><img class="shot" alt="${esc(tt('浏览器画面', 'Browser view'))}" src="/api/app/screen?run=${encodeURIComponent(run)}&t=${Date.now()}"></div>`
    }
    if (!hasUrl) {
        return bar + `<div class="br-blank">${icon('browser', 24)}<p>${tt('在上方地址栏输入网址', 'Enter a URL in the address bar above')}</p></div>`
    }
    const safeUrl = normalizeBrowserUrl(st.url)
    if (native) {
        // Mounted by Tauri native child WebView (Window::add_child) strictly aligned to this stage.
        return bar + `<div class="br-stage is-native" data-native-browser="1"></div>`
    }
    if (isLocalUrl(safeUrl)) {
        return bar + `<div class="br-stage is-local"><iframe class="br-frame" src="${esc(safeUrl)}" data-nonce="${st.nonce}" sandbox="allow-scripts allow-same-origin allow-forms allow-popups"></iframe></div>`
    }
    return bar + `<div class="br-blank">${icon('browser', 24)}<b>${esc(safeUrl)}</b><div class="br-blank-acts"><button type="button" class="b" data-act="br-ext">${icon('external', 13)}${tt('在新标签页打开', 'Open in new tab')}</button><button type="button" class="b quiet" data-act="br-agent">${tt('Agent 视图', 'Agent view')}</button></div></div>`
}

const RASTER_IMAGE_MIME_RE = /^image\/(?:png|jpeg|jpg|gif|webp|bmp|x-icon|vnd\.microsoft\.icon|avif)$/i
const RASTER_IMAGE_EXT_RE = /\.(?:png|jpe?g|gif|webp|bmp|ico|avif)$/i
const VIDEO_MIME_RE = /^video\/(?:mp4|webm|ogg|quicktime|x-msvideo|x-matroska)$/i
const VIDEO_EXT_RE = /\.(?:mp4|webm|ogv|mov|avi|mkv)$/i
const AUDIO_MIME_RE = /^audio\/(?:mpeg|mp4|aac|wav|x-wav|ogg|webm|flac)$/i
const AUDIO_EXT_RE = /\.(?:mp3|m4a|aac|wav|oga|ogg|flac)$/i

export function filePreviewKind(f) {
    if (!f) return null
    const mime = String(f.mime || '').toLowerCase()
    const name = String(f.name || f.path || '')
    if (!f.ssh && mime === 'application/pdf') return 'pdf'
    if (!f.ssh && (RASTER_IMAGE_MIME_RE.test(mime) || RASTER_IMAGE_EXT_RE.test(name))) return 'image'
    if (!f.ssh && (VIDEO_MIME_RE.test(mime) || VIDEO_EXT_RE.test(name))) return 'video'
    if (!f.ssh && (AUDIO_MIME_RE.test(mime) || AUDIO_EXT_RE.test(name))) return 'audio'
    if (f.binary) return null
    if (mime === 'text/markdown' || f.language === 'markdown' || /\.(?:md|markdown|mdx)$/i.test(name)) return 'markdown'
    if (mime === 'text/html' || /\.html?$/i.test(name)) return 'html'
    if (mime === 'image/svg+xml' || /\.svg$/i.test(name)) return 'svg'
    return null
}

// A bare file name that several project files end with: list them, each opens in this tab.
function buildFileMatchesHtml(m) {
    const paths = Array.isArray(m.matches) ? m.matches : []
    const count = `${paths.length}${m.truncated ? '+' : ''}`
    return `<div class="ft-bar">
        <button type="button" class="b quiet" data-fv="tree">${icon('files', 13)}${tt('文件树', 'Files')}</button>
        <span class="ft-crumb" title="${esc(m.query)}">${esc(m.query)}</span>
        <span class="grow"></span>
        <span class="ft-crumb">${tt(`${count} 个匹配`, `${count} matches`)}</span>
    </div><div class="ft-tree">`
        + paths.map((p) => `<button type="button" class="ft-row" data-fv="match" data-path="${esc(p)}" title="${esc(p)}">`
            + `<span class="ft-tw"></span>${icon('file', 14)}<span class="ft-name">${esc(p)}</span></button>`).join('')
        + '</div>'
}

function buildFileHtml(tab) {
    const f = tab && tab.data ? tab.data.viewing : null
    if (!f) {
        if (tab && tab.data && tab.data.error) return problem(tab.data.error, { retry: 'tool-retry' })
        if (tab && tab.data && tab.data.matches) return buildFileMatchesHtml(tab.data.matches)
        return loading()
    }
    const previewKind = filePreviewKind(f)
    const toggleable = previewKind === 'markdown' || previewKind === 'html' || previewKind === 'svg'
    const targetLine = tab && tab.data ? tab.data.targetLine : null
    const viewMode = toggleable
        ? (tab.data.fileMode === 'source' || (!tab.data.fileMode && targetLine) ? 'source' : 'preview')
        : 'source'
    const modeToggle = toggleable
        ? `<div class="seg" role="tablist" aria-label="${esc(tt('视图模式', 'View mode'))}">`
            + `<button type="button" role="tab" data-fv="mode" data-mode="preview" class="${viewMode === 'preview' ? 'on' : ''}" aria-selected="${viewMode === 'preview'}">${tt('预览', 'Preview')}</button>`
            + `<button type="button" role="tab" data-fv="mode" data-mode="source" class="${viewMode === 'source' ? 'on' : ''}" aria-selected="${viewMode === 'source'}">${tt('源码', 'Source')}</button>`
            + `</div>`
        : ''
    const open = !f.ssh && f.full_path
        ? `<button type="button" class="b quiet" data-fv="open" data-full="${esc(f.full_path)}">${tt('用默认应用打开', 'Open locally')}</button>`
        : ''
    const header = `<div class="ft-bar">
        <button type="button" class="b quiet" data-fv="tree">${icon('files', 13)}${tt('文件树', 'Files')}</button>
        <span class="ft-crumb" title="${esc(f.path)}">${esc(f.path)}</span>
        <span class="grow"></span>
        ${modeToggle}
        <button type="button" class="b quiet" data-fv="mention" data-path="${esc(f.path)}">@ ${tt('引用', 'Mention')}</button>
        ${ic('copy', tt('复制路径', 'Copy path'), { attrs: `data-fv="copy" data-path="${esc(f.path)}"` })}
        ${open}
        ${!f.ssh && f.full_path ? revealButton(f.full_path) : ''}
        ${f.ssh ? '' : ic('external', tt('在编辑器打开', 'Open in VS Code'), { attrs: `data-fv="code" data-full="${esc(f.full_path || '')}"` })}
    </div>`
    if (previewKind === 'pdf' && tab.data.fileQuery && globalThis.navigator?.pdfViewerEnabled !== false) {
        const query = new URLSearchParams({ ...tab.data.fileQuery, raw: '1' })
        const token = sessionKey()
        if (token) query.set('token', token)
        return header + `<iframe class="fv-pdf" src="/api/app/place_file?${esc(query.toString())}" title="${esc(f.name || f.path)}" referrerpolicy="no-referrer"></iframe>`
    }
    if (previewKind === 'image' && tab.data.fileQuery) {
        const query = new URLSearchParams({ ...tab.data.fileQuery, raw: '1' })
        const token = sessionKey()
        if (token) query.set('token', token)
        return header + `<div class="fv-meta">${formatSize(f.size)}</div>`
            + `<div class="fv-img-wrap fv-preview"><img class="fv-img" src="/api/app/place_file?${esc(query.toString())}" alt="${esc(f.name || f.path)}"></div>`
    }
    if ((previewKind === 'video' || previewKind === 'audio') && tab.data.fileQuery) {
        const query = new URLSearchParams({ ...tab.data.fileQuery, raw: '1' })
        const token = sessionKey()
        if (token) query.set('token', token)
        const src = `/api/app/place_file?${esc(query.toString())}`
        const tag = previewKind === 'video' ? 'video' : 'audio'
        return header + `<div class="fv-meta">${formatSize(f.size)}</div>`
            + `<div class="fv-media-wrap fv-preview"><${tag} class="fv-${tag}" src="${src}" controls preload="metadata" playsinline></${tag}></div>`
    }
    if (f.binary) return header + empty(tt('二进制文件', 'Binary file'), formatSize(f.size), open)
    if (toggleable && viewMode === 'preview') {
        const meta = `<div class="fv-meta">${f.lines} ${tt('行', 'lines')} · ${formatSize(f.size)}${f.truncated ? ' · ' + tt('已截断', 'truncated') : ''}</div>`
        if (previewKind === 'markdown') {
            const baseDir = parentDirOf(f.path || '')
            const resolveMediaSrc = tab.data.fileQuery
                ? (target) => {
                    const q = new URLSearchParams({
                        identity: tab.data.fileQuery.identity || '',
                        ...(tab.data.fileQuery.chat ? { chat: tab.data.fileQuery.chat } : {}),
                        ...(tab.data.fileQuery.place ? { place: tab.data.fileQuery.place } : {}),
                        path: target,
                        ...(baseDir ? { base_dir: baseDir } : {}),
                        raw: '1',
                    })
                    const token = sessionKey()
                    if (token) q.set('token', token)
                    return `/api/app/place_file?${q.toString()}`
                }
                : null
            return header + meta + `<div class="pane-scroll fv-preview"><div class="art-view md fv-md" data-base-path="${esc(f.path || '')}">${markdown(f.text || '', resolveMediaSrc ? { resolveMediaSrc } : {})}</div></div>`
        }
        if (previewKind === 'html') {
            return header + meta + `<iframe class="fv-html fv-preview" sandbox="allow-scripts" referrerpolicy="no-referrer" title="${esc(f.name || f.path)}" srcdoc="${esc(f.text || '')}"></iframe>`
        }
        if (previewKind === 'svg') {
            const svgSrc = `data:image/svg+xml;charset=utf-8,${encodeURIComponent(f.text || '')}`
            return header + meta + `<div class="fv-img-wrap fv-preview"><img class="fv-img" src="${esc(svgSrc)}" alt="${esc(f.name || f.path)}"></div>`
        }
    }
    const highlighted = highlightCode(f.text || '', f.language)
    const codeLines = splitHighlightedLines(highlighted)
    const lineCount = Math.max(1, f.lines || codeLines.length || 1)
    const hl = targetLine && targetLine <= lineCount ? targetLine : null
    const nums = Array.from({ length: lineCount }, (_, i) => {
        const n = i + 1
        return `<span class="fv-ln${n === hl ? ' fv-line-hl' : ''}" data-line="${n}">${n}</span>`
    }).join('')
    const bodyLines = Array.from({ length: lineCount }, (_, i) => {
        const n = i + 1
        const content = codeLines[i] !== undefined ? codeLines[i] : ''
        return `<span class="fv-line${n === hl ? ' fv-line-hl' : ''}" data-line="${n}">${content || ' '}</span>`
    }).join('')
    return header + `<div class="fv-meta">${f.lines} ${tt('行', 'lines')} · ${formatSize(f.size)}${hl ? ` · L${hl}` : ''}${f.truncated ? ' · ' + tt('已截断', 'truncated') : ''}</div>`
        + `<div class="fv-code"><pre class="fv-nums" aria-hidden="true">${nums}</pre><pre class="fv-body"><code class="hljs">${bodyLines}</code></pre></div>`
}

function buildFilesHtml(st) {
    if (!st.folder) {
        return `<div class="ft-empty">${empty(tt('当前对话未关联项目', 'No project attached'), '')}<button type="button" class="b" data-act="project-open-folder">${icon('folderPlus', 14)}${tt('打开文件夹…', 'Open folder…')}</button></div>`
    }
    return `<div class="ft-bar">
        <span class="ft-title" title="${esc(st.root)}">${icon(st.ssh ? 'server' : 'folder', 14)}<b>${esc(st.folder)}</b></span>
        <span class="grow"></span>
        ${ic('retry', tt('刷新', 'Refresh'), { attrs: 'data-ft-act="refresh"' })}
        ${st.ssh ? '' : ic('external', tt('打开所在文件夹', 'Open in file manager'), { attrs: `data-ft-act="open" data-full="${esc(st.root)}"` })}
        ${st.ssh ? '' : `<button type="button" class="b quiet" data-ft-act="code" data-full="${esc(st.root)}">VS Code</button>`}
    </div><div class="pane-scroll flush"><div class="ft-tree">${renderTreeRows(st, '', 0)}</div></div>`
}

function buildChangesHtml(got) {
    if (!got || !got.folder) {
        return `<div class="ft-empty">${empty(tt('当前对话未关联项目', 'No project attached'), '')}<button type="button" class="b" data-act="project-open-folder">${icon('folderPlus', 14)}${tt('打开文件夹…', 'Open folder…')}</button></div>`
    }
    const wt = got.worktree || {}
    const wtBanner = wt.is_worktree ? `<div class="wt-banner">
        <div class="wt-info">${icon('branch', 14)}<b>${esc(wt.branch || '')}</b><span>→ ${esc(wt.base_branch || 'main')}</span><em>+${wt.ahead ?? wt.commits_ahead ?? 0} ${tt('提交', 'commits')}${wt.dirty ? ` · ${wt.dirty} ${tt('未提交', 'dirty')}` : ''}</em></div>
        <div class="wt-btns">
            <button type="button" class="b" data-wt-act="merge">${tt('合并到', 'Merge to')} ${esc(wt.base_branch || 'main')}</button>
            <button type="button" class="b quiet danger" data-wt-act="discard">${tt('丢弃', 'Discard')}</button>
        </div>
    </div>` : ''
    const files = Array.isArray(got.files) ? got.files : []
    const header = `<div class="ft-bar">
        <span class="ft-title">${icon('branch', 14)}<b>${esc(got.branch || got.folder)}</b><small>${files.length}</small></span>
        <span class="grow"></span>
        ${ic('retry', tt('刷新', 'Refresh'), { attrs: 'data-ch-act="refresh"' })}
    </div>`
    if (!files.length) return header + wtBanner + `<div class="pane-scroll">${empty(tt('工作区干净，暂无改动', 'No uncommitted changes'))}</div>`
    const cards = files.map((f) => `<details class="df-card" open>
        <summary class="df-head">
            ${renderGitStatusBadge(f.status, 'span')}
            <span class="df-path" title="${esc(f.path)}">${esc(f.path)}</span>
            <span class="df-stat">${f.added ? `<b class="c-done">+${f.added}</b>` : ''}${f.removed ? `<b class="c-failed">-${f.removed}</b>` : ''}</span>
            <button type="button" class="b quiet" data-ch-open="${esc(f.path)}">${tt('查看', 'Open')}</button>
            <button type="button" class="b quiet" data-ch-revert="${esc(f.path)}">${tt('撤销', 'Revert')}</button>
        </summary>
        <div class="pg-diff">${diffHtml(f.diff || '')}</div>
    </details>`).join('')
    return header + wtBanner + `<div class="pane-scroll"><div class="df-list">${cards}</div></div>`
}

const VIEWS = {
    async home(app, { force = false } = {}) {
        const snap = await fetchOverviewSnap(app, { force })
        return buildSideHomeHtml(app, snap)
    },
    async newtab(app, opts) { return VIEWS.home(app, opts) },
    async overview(app) { return VIEWS.home(app) },
    async context(app) { return VIEWS.home(app) },
    async timeline() { return '<div class="tl-host"></div>' },
    async artifact(app, { tab } = {}) { return buildArtifactHtml(tab) },
    async browser(app, { tab } = {}) { return buildBrowserHtml(app, tab) },
    async file(app, { tab } = {}) { return buildFileHtml(tab) },

    async files(app, { hadImmediate = false } = {}) {
        const key = panelKey(app)
        const st = getFileState(key)
        const got = await get('/api/app/place_tree', { identity: app.identity.id, ...chatScope(app), path: '' })
        if (!got) return hadImmediate ? null : broke('/api/app/place_tree')
        st.loaded = true
        if (!got.folder) {
            st.root = ''; st.folder = ''; st.ssh = false; st.expanded.clear(); st.children.clear()
            return buildFilesHtml(st)
        }
        if (st.root !== got.root) { st.root = got.root; st.folder = got.folder; st.expanded.clear(); st.children.clear() }
        st.folder = got.folder
        st.ssh = !!got.ssh
        st.children.set('', got.entries || [])
        return buildFilesHtml(st)
    },

    async changes(app, { hadImmediate = false } = {}) {
        const key = panelKey(app)
        const got = await get('/api/app/place_changes', { identity: app.identity.id, ...chatScope(app) })
        if (!got) return hadImmediate ? null : broke('/api/app/place_changes')
        changesState.set(key, got)
        return buildChangesHtml(got)
    },
}

function wireView(app, pane, shown, activeTab = null) {
    for (const img of pane.querySelectorAll('img.shot')) img.onerror = () => { img.closest('.frame').outerHTML = empty(tt('暂无画面', 'No active view')) }
    if (shown === 'timeline') {
        timelineStampKey = ''
        refreshTimeline(app, { force: true })
        return
    }
    if (shown === 'home' || shown === 'newtab' || shown === 'overview' || shown === 'context') {
        wireOverviewHost(app, pane)
        const form = pane.querySelector('.sp-search-box')
        const input = pane.querySelector('.sp-search-in')
        const pop = pane.querySelector('.sp-search-pop')
        if (form && input) {
            const looksLikeUrl = (v) => /^(https?:\/\/|localhost[:/]|127\.0\.0\.1|[a-z0-9-]+(\.[a-z]{2,})+(\/|$))/i.test(v)
            let searchSeq = 0, timer = null
            const runSearch = async (q) => {
                const seq = ++searchSeq
                if (!q) { if (pop) { pop.hidden = true; pop.innerHTML = '' } return }
                const res = await get('/api/app/place_search', { identity: app.identity.id, ...chatScope(app), q, limit: 12 })
                if (seq !== searchSeq || !pop || !pop.isConnected) return
                const hits = (res && Array.isArray(res.matches)) ? res.matches : []
                const items = []
                if (looksLikeUrl(q)) {
                    items.push(`<button type="button" class="sp-hit" data-sp-url="${esc(q)}">${icon('browser', 13)}<span>${esc(tt('在浏览器中打开', 'Open URL'))}: <b>${esc(q)}</b></span></button>`)
                }
                for (const h of hits) {
                    const p = typeof h === 'string' ? h : (h.path || h.name || '')
                    if (p) items.push(`<button type="button" class="sp-hit" data-sp-file="${esc(p)}">${icon('file', 13)}<span>${esc(p)}</span></button>`)
                }
                if (!items.length) {
                    pop.innerHTML = `<div class="sp-hit-empty">${esc(tt('没有匹配的工作区文件', 'No matching workspace files'))}</div>`
                } else {
                    pop.innerHTML = items.join('')
                }
                pop.hidden = false
            }
            input.addEventListener('input', () => {
                if (timer) clearTimeout(timer)
                const v = input.value.trim()
                if (!v) { if (pop) { pop.hidden = true; pop.innerHTML = '' } return }
                timer = setTimeout(() => runSearch(v), 140)
            })
            form.onsubmit = (e) => {
                e.preventDefault()
                const v = input.value.trim()
                if (!v) return
                if (looksLikeUrl(v)) {
                    openUrl(app, v)
                    return
                }
                const firstFile = pop && pop.querySelector('[data-sp-file]')
                if (firstFile) openFile(app, firstFile.dataset.spFile)
                else runSearch(v)
            }
            if (pop) {
                pop.onclick = (e) => {
                    const f = e.target.closest('[data-sp-file]')
                    if (f) { e.stopPropagation(); openFile(app, f.dataset.spFile); return }
                    const u = e.target.closest('[data-sp-url]')
                    if (u) {
                        e.stopPropagation()
                        openUrl(app, u.dataset.spUrl)
                    }
                }
            }
        }
    }
    if (shown === 'browser' && activeTab) {
        const st = activeTab.data
        const tabId = activeTab.id
        const native = hasNativeBrowser()
        const navigate = (raw, push = true) => {
            const v = String(raw || '').trim()
            st.mode = 'preview'
            if (!v) {
                st.url = ''; st.nonce++
                if (native) {
                    nativeLoadedUrls.delete(tabId)
                    invokeNative('browser_close', { tabId })
                    syncNativeBrowser(app)
                }
                render(app, { force: true })
                return
            }
            const norm = normalizeBrowserUrl(v)
            if (push && st.history[st.index] !== norm) {
                st.history = st.history.slice(0, st.index + 1)
                st.history.push(norm)
                st.index = st.history.length - 1
            }
            st.url = norm; st.nonce++
            if (native && pane.querySelector('.br-stage.is-native')) {
                const inp = pane.querySelector('.br-url')
                if (inp) inp.value = norm
                const lbl = document.querySelector(`.pg-tab[data-tab-id="${tabId}"] .pg-tab-label`)
                if (lbl) lbl.textContent = browserHostLabel(norm) || tt('新标签页', 'New tab')
                const tabEl = document.querySelector(`.pg-tab[data-tab-id="${tabId}"]`)
                if (tabEl) tabEl.title = norm
                syncNativeBrowser(app, { forceOpen: true })
                return
            }
            render(app, { force: true })
        }
        const back = pane.querySelector('[data-act="br-back"]')
        if (back) back.onclick = () => {
            if (native) { invokeNative('browser_nav', { action: 'back', tabId }); return }
            if (st.index > 0) { st.index--; navigate(st.history[st.index], false) }
        }
        const fwd = pane.querySelector('[data-act="br-fwd"]')
        if (fwd) fwd.onclick = () => {
            if (native) { invokeNative('browser_nav', { action: 'forward', tabId }); return }
            if (st.index < st.history.length - 1) { st.index++; navigate(st.history[st.index], false) }
        }
        pane.querySelectorAll('[data-act="br-agent"]').forEach((ag) => {
            ag.onclick = () => { st.mode = st.mode === 'agent' ? 'preview' : 'agent'; render(app, { force: true }) }
        })
        const form = pane.querySelector('.br-form'), input = pane.querySelector('.br-url')
        if (form && input) form.onsubmit = (e) => { e.preventDefault(); navigate(input.value, true) }
        const rel = pane.querySelector('[data-act="br-reload"]')
        if (rel) rel.onclick = () => {
            if (!st.url) return
            if (native) { invokeNative('browser_nav', { action: 'reload', tabId }); return }
            st.nonce++; render(app, { force: true })
        }
        pane.querySelectorAll('[data-act="br-ext"]').forEach((ext) => {
            ext.onclick = () => {
                if (!st.url) return
                window.open(normalizeBrowserUrl(st.url), '_blank', 'noopener')
            }
        })
    }
    if (shown === 'file' && activeTab) {
        const targetLine = activeTab.data && activeTab.data.targetLine
        if (targetLine) {
            const hlEl = pane.querySelector(`.fv-body .fv-line[data-line="${targetLine}"]`) || pane.querySelector('.fv-code .fv-line-hl')
            if (hlEl && typeof hlEl.scrollIntoView === 'function') {
                const scroll = () => hlEl.scrollIntoView({ block: 'center', behavior: 'smooth' })
                if (typeof requestAnimationFrame === 'function') requestAnimationFrame(scroll)
                else scroll()
            }
        }
        pane.onclick = async (e) => {
            const fv = e.target.closest('[data-fv]')
            if (!fv) return
            const act = fv.dataset.fv
            if (act === 'tree') open(app, 'files')
            else if (act === 'mode') {
                const nextMode = fv.dataset.mode === 'source' ? 'source' : 'preview'
                if (activeTab.data.fileMode === nextMode) return
                activeTab.data.fileMode = nextMode
                await render(app, { force: true })
            }
            else if (act === 'match' && fv.dataset.path) {
                activeTab.data.path = fv.dataset.path
                activeTab.data.baseDir = ''
                activeTab.data.matches = null
                render(app, { force: false })
                await loadFileTab(app, app.chat, activeTab)
            }
            else if (act === 'mention') { insertText(`@file:${fv.dataset.path} `); toast(`@file:${fv.dataset.path}`) }
            else if (act === 'copy') copy(fv.dataset.path, tt('路径已复制', 'Path copied'))
            else if ((act === 'code' || act === 'open') && fv.dataset.full) {
                const r = await post('/api/app/open_path', { path: fv.dataset.full, ...(act === 'code' ? { editor: 'code' } : {}) })
                if (!r.ok) said(r)
            }
        }
    }
    if (shown === 'files') {
        const key = panelKey(app)
        const st = getFileState(key)
        pane.onclick = async (e) => {
            const fa = e.target.closest('[data-ft-act]')
            if (fa) {
                if (fa.dataset.ftAct === 'refresh') { st.loaded = false; st.children.clear(); render(app, { force: true }) }
                else if (fa.dataset.ftAct === 'open') { const r = await post('/api/app/open_path', { path: fa.dataset.full }); if (!r.ok) said(r) }
                else if (fa.dataset.ftAct === 'code') { const r = await post('/api/app/open_path', { path: fa.dataset.full, editor: 'code' }); if (!r.ok) said(r) }
                return
            }
            const row = e.target.closest('[data-ft-path]')
            if (!row) return
            const rel = row.dataset.ftPath
            if (row.dataset.ftDir === '1') {
                const redrawTree = () => {
                    if (panelKey(app) !== key) return
                    const tree = pane.querySelector('.ft-tree')
                    if (tree) tree.innerHTML = renderTreeRows(st, '', 0)
                    else render(app, { force: false })
                }
                if (st.expanded.has(rel)) { st.expanded.delete(rel); redrawTree(); return }
                const sub = await get('/api/app/place_tree', { identity: app.identity.id, ...chatScope(app), path: rel })
                if (!sub) return said(failed.get('/api/app/place_tree'))
                st.children.set(rel, sub.entries || [])
                st.expanded.add(rel)
                redrawTree()
            } else {
                openFile(app, rel)
            }
        }
    }
    if (shown === 'artifact' && activeTab && activeTab.data && activeTab.data.viewing) {
        const viewing = activeTab.data.viewing
        const isHtml = viewing.mime === 'text/html' || /\.html?$/i.test(String(viewing.name || ''))
        if (isHtml) {
            const stage = pane.querySelector('.art-wg-stage')
            if (stage) {
                mountWidgetIframe(stage, {
                    html: viewing.text || '',
                    title: viewing.title || viewing.name,
                    name: viewing.name,
                    mode: 'panel',
                    app,
                    container: stage,
                })
            }
            pane.querySelectorAll('[data-art-mode]').forEach((btn) => {
                btn.onclick = () => {
                    const nextMode = btn.dataset.artMode === 'source' ? 'source' : 'preview'
                    if (activeTab.data.artMode === nextMode) return
                    activeTab.data.artMode = nextMode
                    render(app, { force: true })
                }
            })
        }
    }
    if (shown === 'changes') {
        const key = panelKey(app)
        pane.onclick = async (e) => {
            const ref = e.target.closest('[data-ch-act="refresh"]')
            if (ref) { changesState.delete(key); render(app, { force: true }); return }
            const op = e.target.closest('[data-ch-open]')
            if (op) { e.preventDefault(); openFile(app, op.dataset.chOpen); return }
            const rev = e.target.closest('[data-ch-revert]')
            if (rev) {
                e.preventDefault()
                await revertFile(app, rev.dataset.chRevert)
                return
            }
            const wt = e.target.closest('[data-wt-act]')
            if (wt) {
                if (app.isDraft && app.isDraft()) return
                const act = wt.dataset.wtAct
                if (act === 'discard') {
                    if (!(await confirm({ title: tt('丢弃该 Worktree？', 'Discard this worktree?'), text: tt('孤立工作目录与分支将被删除。', 'The isolated directory and its branch will be deleted.'), yes: tt('丢弃', 'Discard'), danger: true }))) return
                }
                const r = await post('/api/agent/worktree', { action: act, identity: app.identity.id, chat: app.chat })
                if (!r.ok) return said(r)
                toast(act === 'merge' ? tt('已合并到主分支', 'Merged into base branch') : tt('已丢弃 Worktree', 'Worktree discarded'))
                changesState.delete(key)
                await app.refreshList()
                if (panelKey(app) === key) {
                    render(app, { force: true })
                    refreshWorkspaceStats(app)
                }
            }
        }
    }
}

export function diffHtml(text) {
    let html = '', left = 0, right = 0
    for (const raw of text.split('\n')) {
        if (raw.startsWith('diff --git')) continue
        if (raw.startsWith('index ') || raw.startsWith('--- ') || raw.startsWith('+++ ') || raw.startsWith('new file') || raw.startsWith('deleted file')) continue
        const h = raw.match(/^@@ -(\d+)(?:,\d+)? \+(\d+)/)
        if (h) { left = +h[1]; right = +h[2]; html += `<div class="dl hunk">${esc(raw)}</div>`; continue }
        if (raw.startsWith('-')) html += `<div class="dl del"><span class="ln">${left++}</span>- ${esc(raw.slice(1))}</div>`
        else if (raw.startsWith('+')) html += `<div class="dl add"><span class="ln">${right++}</span>+ ${esc(raw.slice(1))}</div>`
        else if (raw.startsWith(' ')) { html += `<div class="dl"><span class="ln">${right}</span>  ${esc(raw.slice(1))}</div>`; left++; right++ }
    }
    return html || `<div class="dl">${tt('无行级差异', 'No textual diff')}</div>`
}
