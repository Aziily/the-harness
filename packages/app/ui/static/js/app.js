// The app: the left column (sidebar.js), the chat with its title bar, transcript (thread.js),
// timeline, composer (composer.js) and status bar (statusbar.js), the tools rail and side panel
// (panel.js), Settings and the calendar over them. This file holds what they share: the state
// read from the host, how it is kept up to date, and the frame's own actions and keys.
//
// The window is Hermes Desktop's: chats on the left, the chat in the middle, tools on the
// right, Settings over all of it, everything reachable from the keyboard (keys.js) and the
// command palette (palette.js). The calendar's entry in the left column, the timeline under
// the chat and the tools rail are the plan's own design.
//
// Following the life. The page asks the host; nothing is pushed to it. The host's event stream
// (/api/stream) carries one task run's trace, not an identity's chats, so it could only be a
// second source beside the chat's record; the record (GET /api/agent/chat?after=N, which also
// carries the reply being written) stays the one source, asked often enough to feel immediate:
// every 250 ms while the open chat is at work or something was just sent, every 1.5 s
// otherwise. The list, the life and the approvals are asked every 1.5 s; usage and the models
// every 10 s. With the page closed the life goes on.
import { get, post, failed, onReach, unreachable, agent, sessionKey } from './api.js'
import { esc, tt, language, setLanguage, onLanguageChange, SECTIONS, sectionName } from './i18n.js'
import { $, ic, tips, toast, said, dialog, closeDialog, dialogOpen, wireDialogs, wireActions, on, press, menu, closeMenu, menuOpen, loading, problem, copy } from './ui.js'
import { icon } from './icons.js'
import * as models from './models.js'
import { sortIdentities, slugifyIdentityId, identitySubtitle } from './settings_logic.js'
import { prefs, perIdentity, resolveRestoredChat } from './prefs.js'
import * as keys from './keys.js'
import { openPalette, closePalette, paletteOpen, openShortcuts, buildViewCommands } from './palette.js'
import * as sidebar from './sidebar.js'
import * as thread from './thread.js'
import { reconcilePending, collectPreviewHandoff, mergeChatRecords, inspectErrorTurn, formatErrorCopy } from './chat.js'
import { attachmentUrl } from './attachments.js'
import * as composer from './composer.js'
import { chatBarState } from './chat-state.js'
import * as statusbar from './statusbar.js'
import * as panel from './panel.js'
import * as settings from './settings.js'
import * as calendar from './calendar.js'
import * as commons from './commons.js'
import * as customizations from './customizations.js'
import * as onboarding from './onboarding.js'
import { openBotWizard } from './bot_wizard.js'
import { renderAvatarHtml } from './avatars.js'
import * as update from './update.js'
import * as titlebar from './titlebar.js'
import * as sash from './sash.js'
import * as contextmenu from './contextmenu.js'
import { mountAttachments, openLightboxFromButton } from './attachments.js'
import { exportChatMarkdown } from './export.js'
import { syncWidgetThemes } from './widget.js'
import { localFileContext, revealInFileManager } from './file-reveal.js'
import * as plugins from './plugins.js'

// Milliseconds between two reads of the open chat: while it is at work, and otherwise; of the
// list, the life and the approvals; of usage and the models.
const LIVE_MS = 250, IDLE_MS = 1500, LIST_MS = 1500, SLOW_MS = 10000
// After something was sent or stopped, the chat is read at the fast pace this long whatever it says.
const EXPECT_MS = 4000
// Standard cursor pagination page size (initial load and scroll-up history fetch).
const INITIAL_CHAT_LIMIT = 200

const DRAFT_CHAT = '__draft__'
const lastChats = perIdentity('identity.lastChat')
const rememberIdentityChat = (identityId, chat) => {
    if (!identityId || !chat || chat === DRAFT_CHAT) return
    lastChats.set(identityId, chat)
}

const app = window.harnessApp = {
    identity: { id: null, name: '' }, identities: [], life: { places: [], busy: [], stopping: [], background: { busy: false, stopping: false, tasks: [] } }, chats: [], chat: 'main',
    draft: null,
    records: {}, pending: {}, handoff: {}, meta: {}, last: {}, live: {}, queue: {}, loaded: {}, problems: {}, context: {},
    hasMore: {}, loadingOlder: {},
    stopping: {},
    usage: {}, view: 'chat', section: null, approvals: [], values: {}, schema: {},
    showTimeline: false, expect: 0, hasQueue: true,
    workspaceStats: {},
}
app.DRAFT_CHAT = DRAFT_CHAT
app.isDraft = (chat = app.chat) => chat === DRAFT_CHAT
app.chatScope = (chat = app.chat) => (
    app.isDraft(chat)
        ? (app.draft && app.draft.place ? { place: app.draft.place } : {})
        : { chat }
)
const lastSseBusyAt = {}
const navHistory = []
let navIndex = -1
let navJumping = false

app.canNavBack = () => navIndex > 0
app.canNavForward = () => navIndex >= 0 && navIndex < navHistory.length - 1
app.navBack = () => {
    if (!app.canNavBack()) return
    navIndex -= 1
    navJumping = true
    openChat(navHistory[navIndex]).finally(() => { navJumping = false })
}
app.navForward = () => {
    if (!app.canNavForward()) return
    navIndex += 1
    navJumping = true
    openChat(navHistory[navIndex]).finally(() => { navJumping = false })
}
app.forgetChat = (chat) => {
    if (!chat) return
    if (app.identity && app.identity.id && lastChats.get(app.identity.id) === chat) {
        lastChats.set(app.identity.id, null)
    }
    revokePendingBlobs(app.pending[chat])
    clearHandoff(chat)
    const pruned = sidebar.pruneNavHistory(navHistory, navIndex, chat)
    navHistory.length = 0
    navHistory.push(...pruned.history)
    navIndex = pruned.index
    for (const bag of [app.records, app.pending, app.handoff, app.meta, app.last, app.live, app.queue, app.loaded, app.problems, app.context, app.hasMore, app.loadingOlder, app.stopping, app.workspaceStats]) {
        if (bag && chat in bag) delete bag[chat]
    }
    delete lastSseBusyAt[chat]
    panel.forgetChat(app, chat)
}
// A turn is at work in the chat: a reply is being written, a message of the owner is being
// answered, a sent message is awaiting its first server frame, or the life says so (its own turns).
app.busy = (chat) => !app.isDraft(chat) && (
    !!app.live[chat]
    || !!(app.queue[chat] && app.queue[chat].running)
    || (app.life.busy || []).includes(chat)
    || !!(app.pending && app.pending[chat] && app.pending[chat].length)
)
app.isStopping = (chat = app.chat) => !app.isDraft(chat) && app.busy(chat) && (Boolean(app.stopping[chat]) || (app.life.stopping || []).includes(chat))
app.setStopping = (chat, on, { forced = false } = {}) => {
    if (!chat || app.isDraft(chat)) return
    if (on) {
        const prev = app.stopping[chat]
        app.stopping[chat] = {
            since: (prev && prev.since) || Date.now(),
            forced: Boolean(forced || (prev && prev.forced)),
        }
    } else {
        delete app.stopping[chat]
    }
}
app.titles = () => Object.fromEntries(app.chats.map((c) => [c.chat, sidebar.title(c)]))
// The list's row of a chat (the open one by default); a chat that is not in the list (an
// archived one that is open) is known from the archive's listing or from its own record.
app.row = (chat = app.chat) => {
    if (chat === DRAFT_CHAT) {
        const d = app.draft || {}
        return {
            chat: DRAFT_CHAT,
            kind: 'new',
            title: tt('新对话', 'New conversation'),
            title_source: 'default',
            place: d.place || null,
            isolation: d.isolation || null,
            branch: d.worktree_branch || '',
            base_branch: d.base_branch || '',
            folder: d.worktree_path || '',
            worktree_managed: d.worktree_path ? false : (d.isolation === 'worktree' ? true : null),
            workspace_locked: false,
            model: d.model || null,
            effort: d.effort || null,
            model_options: d.model_options || null,
            mode: d.mode || null,
            unread: 0,
            busy: false,
            pinned: false,
            archived: false,
            draft: true,
        }
    }
    return app.chats.find((c) => c.chat === chat) || sidebar.known(chat)
        || { chat, kind: (app.meta[chat] || {}).kind || (chat === 'main' ? 'main' : 'new'), title: (app.meta[chat] || {}).title || chat }
}
const row = () => app.row()

app.widgetDraft = (text) => composer.loadText(text)
app.widgetSend = (text) => composer.send(app, text)

function theme(choice) {
    const system = matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark'
    const next = choice === 'light' || choice === 'dark' ? choice : system
    document.documentElement.dataset.theme = next
    syncWidgetThemes(next)
}
const narrow = () => matchMedia('(max-width: 699px)').matches

// ── the frame ──
function frame() {
    document.body.innerHTML = `
<div class="app${prefs.get('side.hidden', false) ? ' side-hidden' : ''}" data-view="chat">
${titlebar.frameHtml()}
<div class="app-body">
${sidebar.frameHtml()}
${sash.sashHtml('side')}
<div class="pg-main">
  <div class="pg-stage">
    <header class="pg-bar">
      ${ic('sidebar', tt('展开左栏', 'Show sidebar'), { act: 'side-toggle', keys: keys.keysOf('sidebar'), cls: 'show-side' })}
      <div class="pg-crumb"><span class="crumb-proj" hidden></span><span class="crumb-sep" hidden>/</span><button type="button" class="crumb-parent" data-act="chat-open" hidden></button><span class="crumb-psep" hidden>/</span><h1 class="title"></h1></div>
      <span class="state"></span>
      <span class="grow"></span>
      ${ic('search', tt('查找', 'Find'), { act: 'find', keys: keys.keysOf('find') })}
      ${ic('timeline', tt('时间线', 'Timeline'), { act: 'timeline', attrs: 'aria-pressed="false"' })}
      ${ic('terminal', tt('底部终端', 'Terminal'), { act: 'terminal-toggle', keys: keys.keysOf('terminal'), cls: 'term-toggle', attrs: 'aria-pressed="false"' })}
      ${ic('moreVert', tt('更多操作', 'More actions'), { act: 'chat-more' })}
      ${ic('overview', tt('右侧边栏', 'Right side panel'), { act: 'tools-toggle', keys: keys.keysOf('tools'), cls: 'overview-toggle', attrs: 'aria-pressed="false"' })}
    </header>
    <div class="pg-reach" hidden></div>
    <div class="pg-canvas">
      <div class="pg-center">
        <section class="pg-chatarea" aria-label="${tt('对话', 'Chat')}">
          ${thread.frameHtml()}
          <div class="pg-composer-dock">
            <div class="pg-diffbar" hidden></div>
            ${composer.frameHtml()}
            ${statusbar.frameHtml()}
          </div>
          <aside class="pg-ov-float" aria-label="${tt('概览', 'Overview')}" hidden></aside>
          <div class="pg-drop" aria-hidden="true"><span>${icon('plus')}${tt('松手，作为下一条消息的附件', 'Drop to attach to your next message')}</span></div>
        </section>
        ${sash.sashHtml('terminal')}
        <section class="pg-term-drawer" aria-label="${tt('终端', 'Terminal')}" hidden></section>
      </div>
    </div>
  </div>
  ${sash.sashHtml('panel')}
  <div class="pg-panel-backdrop" data-act="tools-close" aria-hidden="true"></div>
  <section class="pg-panel" aria-label="${tt('右侧工作栏', 'Side panel')}" hidden>
    <header class="pg-panel-head"></header>
    <div class="pg-panel-stage"><div class="pg-pane"></div></div>
  </section>
</div>
<section class="pc"></section>
<section class="pg-commons" aria-label="${tt('公共空间', 'Commons')}"></section>
<section class="pg-custom" aria-label="${tt('行为树', 'Behavior Tree')}"></section>
<section class="pg-settings" aria-label="${tt('设置', 'Settings')}"><nav></nav>${sash.sashHtml('side')}<div class="pane"></div></section>
<div class="pg-layer"></div>
</div>
</div>`
    wireDialogs()
    mountAttachments()
    titlebar.start(app)
    sidebar.mount(app); thread.mount(app); composer.mount(app)
    reach(unreachable())
}

// The host does not answer: say so over the chat, and keep asking (the polling goes on).
function reach(down) {
    const bar = $('.pg-reach'); if (!bar) return
    bar.hidden = !down
    bar.innerHTML = down ? `${icon('alert')}<span><b>${esc(down.error)}</b> ${esc(down.fix)}</span><button type="button" class="b" data-act="refresh">${esc(tt('重试', 'Try again'))}</button>` : ''
}

// ── the chat ──
function projectLabelForChat(c) {
    const places = (app.life && app.life.places) || []
    const pid = c.place || ((app.meta[c.chat] || {}).place)
    const p = pid ? places.find((x) => x.id === pid) : null
    if (!p) return ''
    return String(p.title || p.id || '').replace(/^(folder|ssh)\s*·\s*/i, '').trim()
}
function drawDiffBar() {
    const bar = $('.pg-diffbar')
    if (!bar) return
    const ws = app.workspaceStats[app.chat]
    const dirty = ws && ws.is_git ? Number(ws.dirty_count || 0) : 0
    if (!dirty) { bar.hidden = true; bar._html = ''; return }
    const added = Number(ws.diff_added || 0), removed = Number(ws.diff_removed || 0)
    const stats = `${added ? `<b class="c-done">+${added}</b>` : ''}${removed ? `<b class="c-failed">-${removed}</b>` : ''}`
    const html = `<button type="button" class="diffbar-btn" data-act="tool" data-arg="changes">`
        + `${icon('changes', 13)}<span class="diffbar-txt">${esc(tt(`${dirty} 个文件已改动`, `${dirty} file${dirty === 1 ? '' : 's'} changed`))}</span>`
        + (stats ? `<span class="diffbar-stat">${stats}</span>` : '')
        + `<span class="grow"></span><span class="diffbar-cta">${esc(tt('审查', 'Review'))}${icon('right', 12)}</span></button>`
    bar.hidden = false
    if (bar._html !== html) { bar._html = html; bar.innerHTML = html }
}
app.updateWorkspaceStats = (chat, ws, identity = app.identity && app.identity.id) => {
    if (!ws) return
    if (identity && app.identity && app.identity.id !== identity) return
    app.workspaceStats[chat] = ws
    if (app.view === 'chat' && app.chat === chat) {
        drawDiffBar()
        statusbar.draw(app)
    }
}
function drawBar() {
    const c = row()
    const proj = projectLabelForChat(c)
    const parentId = c.parent_chat || ((app.meta[c.chat] || {}).parent_chat) || null
    const parentRow = parentId ? (app.chats.find((x) => x.chat === parentId) || sidebar.known(parentId) || { chat: parentId, kind: parentId === 'main' ? 'main' : 'new', title: parentId }) : null
    const parentTitle = parentRow ? sidebar.title(parentRow) : ''
    const projEl = $('.pg-bar .crumb-proj'), sepEl = $('.pg-bar .crumb-sep'), titleEl = $('.pg-bar .title')
    const pEl = $('.pg-bar .crumb-parent'), pSepEl = $('.pg-bar .crumb-psep')
    if (projEl && sepEl) {
        projEl.textContent = proj
        projEl.hidden = !proj
        sepEl.hidden = !proj
    }
    if (pEl && pSepEl) {
        pEl.textContent = parentTitle
        pEl.dataset.arg = parentId || ''
        pEl.hidden = !parentId
        pSepEl.hidden = !parentId
    }
    if (titleEl) titleEl.textContent = sidebar.title(c)
    const s = $('.pg-bar .state'), busy = app.busy(app.chat) || c.busy
    const stopping = app.isStopping(app.chat)
    const wait = app.approvals.some((a) => a.chat === app.chat)
    const presence = (app.life && app.life.presence && typeof app.life.presence.text === 'string') ? app.life.presence.text.trim() : ''
    const { text, kind } = chatBarState({ paused: app.life.paused, wait, stopping, busy, presence })
    s.className = kind ? `state ${kind}` : 'state'
    s.textContent = text
    s.title = kind === 'presence' ? presence : ''
}
function drawChat(opts = {}) {
    cancelStreamDraw()
    if (app.view !== 'chat') return
    drawBar(); drawDiffBar()
    if (app.identity && app.identity.moved) {
        const feed = $('.pg-feed')
        if (feed) {
            feed.innerHTML = `<div class="st-problem"><h3>${esc(app.identity.name || app.identity.id)}</h3><p>${tt('已在此设备停用', 'Retired on this device')}</p><div class="btns"><button type="button" class="b" data-act="identity-unretire">${tt('重新启用', 'Re-enable')}</button></div></div>`
        }
        composer.draw(app); statusbar.draw(app)
        return
    }
    thread.draw(app, opts); composer.draw(app); statusbar.draw(app)
}
app.drawChat = drawChat
app.addPending = (chat, entry) => {
    app.pending[chat] = [...(app.pending[chat] || []), entry]
    if (app.view === 'chat' && app.chat === chat) { drawChat(); thread.toLatest() }
}
app.dropPending = (chat, clientId) => {
    const cur = app.pending[chat]
    if (!cur || !cur.length) return
    const next = cur.filter((p) => p.clientId !== clientId)
    if (next.length) app.pending[chat] = next; else delete app.pending[chat]
    if (app.view === 'chat' && app.chat === chat) drawChat()
}
function revokeBlobUrl(url) {
    if (typeof url === 'string' && url.startsWith('blob:') && typeof URL !== 'undefined' && typeof URL.revokeObjectURL === 'function') {
        try { URL.revokeObjectURL(url) } catch { /* ignore */ }
    }
}
function revokePendingBlobs(entries) {
    for (const entry of (Array.isArray(entries) ? entries : [])) {
        for (const f of (Array.isArray(entry && entry.files) ? entry.files : [])) {
            if (f && f.previewUrl) revokeBlobUrl(f.previewUrl)
        }
    }
}
function clearHandoff(chat) {
    const bag = app.handoff && app.handoff[chat]
    if (!bag) return
    for (const url of Object.values(bag)) revokeBlobUrl(url)
    delete app.handoff[chat]
}
function handOffPending(chat, pending, record) {
    const { handoffs, orphanBlobs } = collectPreviewHandoff(pending, record)
    for (const blobUrl of orphanBlobs) revokeBlobUrl(blobUrl)
    for (const { id, blobUrl, file } of handoffs) {
        const serverUrl = attachmentUrl({ ...file, previewUrl: '' }, { identity: app.identity.id, chat })
        if (!app.handoff[chat]) app.handoff[chat] = {}
        const prev = app.handoff[chat][id]
        if (prev && prev !== blobUrl) revokeBlobUrl(prev)
        app.handoff[chat][id] = blobUrl
        if (!serverUrl || typeof Image === 'undefined') continue
        const img = new Image()
        img.addEventListener('load', () => {
            if (!app.handoff[chat] || app.handoff[chat][id] !== blobUrl) return
            delete app.handoff[chat][id]
            if (!Object.keys(app.handoff[chat]).length) delete app.handoff[chat]
            revokeBlobUrl(blobUrl)
            if (app.view === 'chat' && app.chat === chat) drawChat()
        }, { once: true })
        img.src = serverUrl
    }
}
app.markPendingJob = (chat, clientId, jobId) => {
    const cur = app.pending[chat]
    if (!cur || !cur.length || !jobId) return
    const hit = cur.find((p) => p.clientId === clientId)
    if (!hit) return
    hit.jobId = jobId
    const next = reconcilePending(cur, [], app.queue[chat], {
        onQueued: (p) => revokePendingBlobs([p]),
    })
    if (next.length !== cur.length) {
        if (next.length) app.pending[chat] = next; else delete app.pending[chat]
        if (app.view === 'chat' && app.chat === chat) drawChat()
    }
}
app.updatePendingFiles = (chat, clientId, files) => {
    const cur = app.pending[chat]
    if (!cur || !cur.length || !clientId) return
    const hit = cur.find((p) => p.clientId === clientId)
    if (!hit) return
    hit.files = Array.isArray(files) ? files : []
    if (app.view === 'chat' && app.chat === chat) drawChat()
}

// Read the open chat: its record after what is held, the reply being written, its queue.
let identityEpoch = 0
let identityAbort = typeof AbortController === 'function' ? new AbortController() : null
const identitySignal = () => (identityAbort ? identityAbort.signal : undefined)
let pulling = null // { epoch, promise }
function pull(opts = {}) {
    const epoch = identityEpoch
    if (!pulling || pulling.epoch !== epoch) {
        const promise = read({ ...opts, epoch }).finally(() => {
            if (pulling && pulling.promise === promise) pulling = null
        })
        pulling = { epoch, promise }
    }
    return pulling.promise
}
function applyChatPayload(id, chat, got, { fromStream = false, initial = false, epoch = identityEpoch } = {}) {
    if (epoch !== identityEpoch || app.chat !== chat || app.identity.id !== id) return
    delete app.problems[chat]
    app.loaded[chat] = true
    if (got.meta) {
        const prevTitle = (app.meta[chat] || {}).title
        app.meta[chat] = got.meta
        const hit = app.chats.find((c) => c.chat === chat)
        if (hit && got.meta.title && hit.title !== got.meta.title) {
            hit.title = got.meta.title
            if (got.meta.title_source) hit.title_source = got.meta.title_source
            sidebar.draw(app)
        } else if (got.meta.title && got.meta.title !== prevTitle) {
            sidebar.draw(app)
        }
    }
    const wasBusy = app.busy(chat)
    const prevCtx = app.context[chat] || {}
    const fresh = got.records || []
    let unseen = []
    let addedRecords = false
    if (fresh.length) {
        const lastSeq = app.last[chat] || 0
        if (lastSeq === 0 && !fromStream) {
            const prev = app.records[chat] || []
            const same = prev.length === fresh.length
                && prev.every((r, i) => r && fresh[i] && r.seq === fresh[i].seq && r.event === fresh[i].event)
            if (!same) {
                app.records[chat] = mergeChatRecords([], fresh)
                const maxRecSeq = fresh.reduce((m, r) => (typeof r.seq === 'number' && r.seq > m ? r.seq : m), 0)
                app.last[chat] = Math.max(maxRecSeq, typeof got.newest_seq === 'number' ? got.newest_seq : 0)
                unseen = fresh
                addedRecords = true
            }
            if (typeof got.has_more === 'boolean') app.hasMore[chat] = got.has_more
            else if (got.complete === true) app.hasMore[chat] = false
        } else {
            unseen = fresh.filter((r) => r.seq > lastSeq)
            if (unseen.length) {
                app.records[chat] = mergeChatRecords(app.records[chat], unseen)
                app.last[chat] = unseen.reduce((m, r) => (typeof r.seq === 'number' && r.seq > m ? r.seq : m), lastSeq)
                addedRecords = true
            }
        }
    } else if (!fromStream && (app.last[chat] || 0) === 0) {
        if (typeof got.newest_seq === 'number' && got.newest_seq > 0) app.last[chat] = got.newest_seq
        if (typeof got.has_more === 'boolean') app.hasMore[chat] = got.has_more
    }
    app.live[chat] = got.live || null
    if (got.context) app.context[chat] = got.context
    if (got.queue) app.queue[chat] = got.queue
    if (app.pending[chat] && app.pending[chat].length) {
        const nextPending = reconcilePending(app.pending[chat], unseen, app.queue[chat], {
            onAck: (p, r) => handOffPending(chat, p, r),
            onQueued: (p) => revokePendingBlobs([p]),
        })
        if (nextPending.length) app.pending[chat] = nextPending; else delete app.pending[chat]
    }
    if (typeof got.busy === 'boolean') {
        if (fromStream) lastSseBusyAt[chat] = Date.now()
        const curBusy = Array.isArray(app.life.busy) ? app.life.busy : []
        if (got.busy && !curBusy.includes(chat)) app.life.busy = [...curBusy, chat]
        else if (!got.busy && curBusy.includes(chat)) app.life.busy = curBusy.filter((c) => c !== chat)
    }
    const nowBusy = app.busy(chat)
    if (!nowBusy) {
        delete app.stopping[chat]
        if (Array.isArray(app.life.stopping) && app.life.stopping.includes(chat)) {
            app.life.stopping = app.life.stopping.filter((c) => c !== chat)
        }
    } else if (got.stopping === true) {
        app.setStopping(chat, true)
        const curStop = Array.isArray(app.life.stopping) ? app.life.stopping : []
        if (!curStop.includes(chat)) app.life.stopping = [...curStop, chat]
    }
    if (got.background && typeof got.background === 'object') {
        const prevBg = JSON.stringify(app.life.background || null)
        app.life.background = got.background
        if (JSON.stringify(got.background) !== prevBg && typeof sidebar.drawFoot === 'function') {
            sidebar.drawFoot(app)
        }
    }
    const curCtx = app.context[chat] || {}
    const ctxChanged = prevCtx.context_tokens !== curCtx.context_tokens
        || prevCtx.input_tokens !== curCtx.input_tokens
        || prevCtx.window !== curCtx.window
    if (fromStream && !initial && !addedRecords && wasBusy === nowBusy) {
        scheduleStreamDraw(epoch, id, chat)
    } else {
        cancelStreamDraw()
        drawChat()
    }
    if (!initial && addedRecords) {
        for (const rec of unseen) {
            if (rec && rec.event === 'preview' && rec.url) {
                panel.openUrl(app, rec.url, { chat, newTab: !!rec.new_tab })
            }
        }
    }
    if (!initial && (wasBusy !== nowBusy || addedRecords || ctxChanged)) {
        const turnFinished = wasBusy && !nowBusy
        panel.scheduleOverviewRefresh(app, turnFinished ? 300 : 600, { force: turnFinished })
    }
    if (fresh.length) {
        if (!document.hidden) {
            const hit = app.chats.find((c) => c.chat === chat)
            if (hit && (hit.unread || hit.last_error)) { hit.unread = 0; hit.last_error = null; sidebar.draw(app) }
            agent.opened(id, chat).finally(() => tick())
        } else {
            tick()
        }
    }
}

const STREAM_DRAW_MIN_MS = 40
let streamDrawTimer = null, streamDrawRaf = null, lastStreamDrawAt = 0
function cancelStreamDraw() {
    if (streamDrawTimer !== null) { clearTimeout(streamDrawTimer); streamDrawTimer = null }
    if (streamDrawRaf !== null && typeof cancelAnimationFrame === 'function') {
        cancelAnimationFrame(streamDrawRaf)
    }
    streamDrawRaf = null
}
function scheduleStreamDraw(epoch, id, chat) {
    if (typeof requestAnimationFrame !== 'function') {
        drawChat()
        return
    }
    if (streamDrawTimer !== null || streamDrawRaf !== null) return
    const flush = () => {
        streamDrawRaf = null
        if (epoch !== identityEpoch || app.view !== 'chat' || app.chat !== chat || app.identity.id !== id) return
        lastStreamDrawAt = Date.now()
        drawChat()
    }
    const wait = Math.max(0, STREAM_DRAW_MIN_MS - (Date.now() - lastStreamDrawAt))
    if (wait > 0) {
        streamDrawTimer = setTimeout(() => {
            streamDrawTimer = null
            streamDrawRaf = requestAnimationFrame(flush)
        }, wait)
    } else {
        streamDrawRaf = requestAnimationFrame(flush)
    }
}

let chatStream = null, streamKey = '', streamUp = false
function closeChatStream() {
    cancelStreamDraw()
    if (chatStream) { try { chatStream.close() } catch { /* ignore */ } chatStream = null }
    streamKey = ''; streamUp = false
}
function ensureChatStream() {
    const id = app.identity.id, chat = app.chat, epoch = identityEpoch
    if (!id || app.view !== 'chat' || app.isDraft(chat) || typeof EventSource !== 'function') { closeChatStream(); return }
    const want = `${epoch}:${id}/${chat}`
    if (chatStream && streamKey === want && chatStream.readyState !== EventSource.CLOSED) return
    closeChatStream()
    streamKey = want
    const tok = sessionKey()
    const u = `/api/agent/stream?identity=${encodeURIComponent(id)}&chat=${encodeURIComponent(chat)}&after=${app.last[chat] || 0}&slim=1`
        + (tok ? `&token=${encodeURIComponent(tok)}` : '')
    const es = new EventSource(u)
    chatStream = es
    es.onopen = () => { if (chatStream === es && epoch === identityEpoch) streamUp = true }
    es.addEventListener('chat', (ev) => {
        if (chatStream !== es || epoch !== identityEpoch) return
        streamUp = true
        try { applyChatPayload(id, chat, JSON.parse(ev.data), { fromStream: true, epoch }) } catch { /* ignore */ }
    })
    es.onerror = () => { if (chatStream === es) streamUp = false }
}

async function read({ initial = false, epoch = identityEpoch } = {}) {
    const chat = app.chat, id = app.identity.id
    if (!id || app.isDraft(chat)) return
    const after = app.last[chat] || 0
    const bgFlag = app.backgroundActivityMode() === 'collapsed' ? 1 : 0
    const query = after === 0 ? { limit: INITIAL_CHAT_LIMIT, slim: 1, background: bgFlag } : { limit: 0, slim: 1, background: bgFlag }
    const reqOpts = { signal: identitySignal() }
    const [got, queue] = await Promise.all([agent.chat(id, chat, after, query, reqOpts), app.hasQueue ? agent.queue(id, chat, reqOpts) : null])
    if (epoch !== identityEpoch || app.chat !== chat || app.identity.id !== id) return
    // a host without the queue is asked once, not four times a second
    if (app.hasQueue && queue === null && (failed.get('/api/agent/queue') || {}).status === 404) app.hasQueue = false
    if (queue) app.queue[chat] = queue
    if (!got) {
        if (!app.loaded[chat]) app.problems[chat] = failed.get('/api/agent/chat')
        return drawChat()
    }
    applyChatPayload(id, chat, got, { initial, epoch })
}
app.loadOlder = async (chat = app.chat) => {
    const id = app.identity && app.identity.id, epoch = identityEpoch
    if (!id || !chat || app.isDraft(chat) || !app.hasMore[chat] || app.loadingOlder[chat]) return
    let before = null
    for (const r of (app.records[chat] || [])) {
        if (r && typeof r.seq === 'number' && r.seq > 0 && (before === null || r.seq < before)) before = r.seq
    }
    if (before === null || before <= 1) {
        app.hasMore[chat] = false
        if (app.view === 'chat' && app.chat === chat) drawChat()
        return
    }
    app.loadingOlder[chat] = true
    if (app.view === 'chat' && app.chat === chat) drawChat()
    let got = null
    try {
        const bgFlag = app.backgroundActivityMode() === 'collapsed' ? 1 : 0
        got = await agent.chat(id, chat, 0, { before, limit: INITIAL_CHAT_LIMIT, slim: 1, background: bgFlag }, { signal: identitySignal() })
    } finally {
        if (epoch === identityEpoch && app.identity.id === id) delete app.loadingOlder[chat]
    }
    if (epoch !== identityEpoch || app.identity.id !== id) return
    if (!got) {
        if (app.view === 'chat' && app.chat === chat) drawChat()
        return
    }
    const older = Array.isArray(got.records) ? got.records : []
    if (older.length) app.records[chat] = mergeChatRecords(older, app.records[chat])
    app.hasMore[chat] = Boolean(got.has_more) && older.length > 0
    if (app.view === 'chat' && app.chat === chat) drawChat({ anchorPrepend: older.length > 0 })
}
const active = () => app.view === 'chat' && (app.busy(app.chat) || Date.now() < app.expect
    || !!(app.queue[app.chat] && app.queue[app.chat].queued.length && !app.queue[app.chat].held))
let timer = null
function loop() {
    clearTimeout(timer)
    const epoch = identityEpoch
    timer = setTimeout(async () => {
        if (epoch !== identityEpoch) return
        if (app.view === 'chat' && app.identity.id && !streamUp) await pull()
        if (epoch === identityEpoch) loop()
    }, streamUp ? 4000 : (active() && !document.hidden ? LIVE_MS : IDLE_MS))
}
// Something was just sent, stopped or changed: read now, and keep the fast pace for a moment.
app.kick = async () => {
    const epoch = identityEpoch
    app.expect = Date.now() + EXPECT_MS
    if (pulling && pulling.epoch === epoch) await pulling.promise
    if (epoch !== identityEpoch) return
    await pull()
    if (epoch === identityEpoch) loop()
}

let userNavigated = false
async function openChat(chat) {
    userNavigated = true
    if (!navJumping && navHistory[navIndex] !== chat) {
        navHistory.splice(navIndex + 1)
        navHistory.push(chat)
        if (navHistory.length > 50) navHistory.shift()
        navIndex = navHistory.length - 1
    }
    if (app.isDraft(chat)) return newChat(app.draft || {})
    const root = $('.app')
    const prevChat = app.chat
    if (app.view === 'chat') composer.leave(app)
    if (prevChat && prevChat !== chat) clearHandoff(prevChat)
    app.view = 'chat'; app.chat = chat
    rememberIdentityChat(app.identity && app.identity.id, chat)
    const hit = app.chats.find((c) => c.chat === chat)
    if (hit && (hit.unread || hit.last_error)) { hit.unread = 0; hit.last_error = null }
    root.dataset.view = 'chat'; root.classList.remove('side-open')
    settings.closeSettings(app)
    composer.show(app)
    const myEpoch = identityEpoch
    sidebar.draw(app); drawChat(); panel.syncOpen(app)
    if (app.identity && app.identity.moved) return
    if (pulling && pulling.epoch === myEpoch) await pulling.promise
    if (identityEpoch !== myEpoch || app.chat !== chat) return
    await pull({ initial: true })
    if (identityEpoch !== myEpoch || app.chat !== chat) return
    ensureChatStream()
    loop()
    if (identityEpoch === myEpoch && app.chat === chat) { agent.opened(app.identity.id, chat).finally(() => tick()); if (!document.querySelector('.pg-layer.open')) composer.focus() }
}
app.openChat = openChat
app.openFile = (rel, line = null) => panel.openFile(app, rel, line)
app.newChat = () => newChat()
app.say = (text) => composer.send(app, text)
app.focusComposer = () => composer.focus()
app.openSettings = (section, opts = null) => { settings.open(app, section, false, opts); panel.syncNativeBrowser(app) }
app.openSettingsFor = (section, identityId, opts = null) => { settings.openFor(app, section, identityId, opts); panel.syncNativeBrowser(app) }

// Whether a model is usable changed (the first run ended, a model was chosen): the composer says it.
app.modelHint = async () => { await Promise.all([composer.loadSources({ found: true }), loadIdentity()]); if (app.view === 'chat') { composer.draw(app); statusbar.draw(app) } }

// ── the views ──
function openCalendar() {
    userNavigated = true
    const root = $('.app')
    if (app.view === 'chat') composer.leave(app)
    closeChatStream()
    app.view = 'calendar'; root.dataset.view = 'calendar'; root.classList.remove('side-open')
    panel.syncNativeBrowser(app)
    settings.closeSettings(app); sidebar.draw(app)
    return calendar.open(app)
}
function openCommons(tab = null) {
    userNavigated = true
    const root = $('.app')
    if (app.view === 'chat') composer.leave(app)
    closeChatStream()
    app.view = 'commons'; root.dataset.view = 'commons'; root.classList.remove('side-open')
    panel.syncNativeBrowser(app)
    settings.closeSettings(app); sidebar.draw(app)
    return commons.open(app, tab)
}
function openCustomizations(tab = null, opts = {}) {
    userNavigated = true
    const mapped = customizations.settingsTargetForTab(tab)
    if (mapped) {
        return app.openSettings(mapped, opts)
    }
    const root = $('.app')
    if (app.view === 'chat') composer.leave(app)
    closeChatStream()
    app.view = 'customizations'; root.dataset.view = 'customizations'; root.classList.remove('side-open')
    panel.syncNativeBrowser(app)
    settings.closeSettings(app); sidebar.draw(app)
    return customizations.open(app, 'tree', opts)
}
app.openCustomizations = openCustomizations
app.openCommons = openCommons
app.openCalendar = openCalendar
app.openPanel = (tab) => { if (app.view !== 'chat') return openChat(app.chat).then(() => panel.open(app, tab)); panel.open(app, tab) }
app.focusRecord = (seq, stepKey = '') => thread.focusRecord(seq, stepKey)
app.onRecordsDrawn = () => panel.refreshTimeline(app)
app.openContext = () => { const btn = $('.ctx-btn'); if (btn) statusbar.openContextInspector(app, btn) }
app.openHelp = () => openShortcuts()
app.rewindLast = (steps = 1) => {
    const n = Math.max(1, parseInt(steps, 10) || 1)
    const users = (app.records[app.chat] || []).filter((r) => r.event === 'user')
    const target = users[users.length - n]
    if (!target) return toast(tt('当前对话没有可回退的消息', 'No earlier message to rewind to'))
    return rewindTo(target.seq)
}
app.copyLastReply = () => {
    const recs = app.records[app.chat] || []
    for (let i = recs.length - 1; i >= 0; i--) {
        if (recs[i].event === 'reply' && recs[i].text) return copy(recs[i].text, tt('已复制上一条回复', 'Copied last reply'))
    }
    toast(tt('当前对话还没有可复制的回复', 'No reply to copy yet'))
}
app.exportChat = () => {
    const meta = row(), chat = app.chat, id = app.identity && app.identity.id
    return exportChatMarkdown({
        identity: id,
        chat,
        fallbackTitle: meta && meta.title,
        fetchHistory: (identity, chatId) => get('/api/agent/chat', { identity, chat: chatId, after: 0, all: 1 }),
        lastError: () => failed.get('/api/agent/chat'),
        notify: toast,
        t: tt,
    })
}
app.showStatus = () => {
    const m = composer.modelOf(app), meta = row(), at = composer.whereOf(app)
    const place = at && at.place ? (app.life.places || []).find((p) => p.id === at.place) : null
    const mode = meta.mode || ((app.values.approvals || {}).mode) || 'auto'
    const ctx = app.context[app.chat] || {}
    const { used, win } = statusbar.resolveContextUsage(ctx, app.records[app.chat] || [])
    const ctxText = used != null && (used > 0 || ctx.source === 'reported')
        ? `${Number(used).toLocaleString()}${win ? ` / ${Number(win).toLocaleString()}` : ''}`
        : (win ? `— / ${Number(win).toLocaleString()}` : '—')
    const homeWs = (!place && app.chat === 'main') ? (app.life && app.life.workspace) : null
    const rows = [
        [tt('身份', 'Identity'), app.identity.name || app.identity.id],
        [tt('模型', 'Model'), `${m.name || '—'}${m.source ? ` (${m.source})` : ''}`],
        [tt('权限模式', 'Mode'), mode],
        [tt('工作区', 'Workspace'), place ? (place.folder || place.title || place.id) : (homeWs ? homeWs.path : tt('无项目', 'No project'))],
        [tt('上下文', 'Context'), ctxText],
    ]
    const d = dialog(`<h5>${tt('会话状态', 'Session status')}</h5>`
        + `<div class="keys">${rows.map(([k, v]) => `<div class="kr"><span>${esc(k)}</span><span>${esc(String(v))}</span></div>`).join('')}</div>`
        + `<div class="row"><span class="res"></span><button type="button" class="btn" data-default data-dismiss>${tt('关闭', 'Close')}</button></div>`)
    d.querySelector('[data-default]').onclick = closeDialog
}
function sideToggle() {
    const root = $('.app')
    if (narrow()) { root.classList.toggle('side-open'); return }
    const hidden = root.classList.toggle('side-hidden')
    prefs.set('side.hidden', hidden)
    if (hidden && root.querySelector('.pg-side').contains(document.activeElement)) composer.focus()
}
app.showSide = () => {
    const root = $('.app')
    if (narrow()) root.classList.add('side-open')
    else if (root.classList.contains('side-hidden')) sideToggle()
}
async function newChat({ place = null, isolation = null, loose = false, base_branch = null, worktree_path = null } = {}) {
    userNavigated = true
    const here = composer.whereOf(app)
    const targetPlace = loose ? null : (place || (here && here.kind === 'new' ? here.place : null))
    const targetIso = loose ? null : (isolation || (!place && here && here.kind === 'new' ? here.isolation : null))
    const prevDraft = app.isDraft() && app.draft ? app.draft : null
    const keepModel = prevDraft ? { model: prevDraft.model || null, effort: prevDraft.effort || null, model_options: prevDraft.model_options || null, mode: prevDraft.mode || null } : { model: null, effort: null, model_options: null, mode: null }
    const nextDraft = {
        ...keepModel,
        place: targetPlace || null,
        isolation: targetPlace && targetIso === 'worktree' ? 'worktree' : null,
        base_branch: targetPlace && targetIso === 'worktree' ? (base_branch || null) : null,
        worktree_path: targetPlace && targetIso === 'worktree' ? (worktree_path || null) : null,
    }
    const root = $('.app')
    if (app.view === 'chat') composer.leave(app)
    closeChatStream()
    app.draft = nextDraft
    app.view = 'chat'
    app.chat = DRAFT_CHAT
    app.loaded[DRAFT_CHAT] = true
    app.records[DRAFT_CHAT] = []
    delete app.problems[DRAFT_CHAT]
    root.dataset.view = 'chat'
    root.classList.remove('side-open')
    settings.closeSettings(app)
    composer.show(app)
    sidebar.draw(app); drawChat(); panel.syncOpen(app)
    if (!document.querySelector('.pg-layer.open')) composer.focus()
}
app.updateDraft = (patch = {}) => {
    app.draft = { ...(app.draft || {}), ...patch }
    if (app.view === 'chat' && app.isDraft()) drawChat()
}
app.adoptDraft = (realChat, draft = {}, { clientId = null, files = null } = {}) => {
    const movedPending = (clientId && app.pending[DRAFT_CHAT]
        ? app.pending[DRAFT_CHAT].filter((p) => p.clientId === clientId)
        : []).map((p) => (Array.isArray(files) ? { ...p, files } : p))
    if (clientId && app.pending[DRAFT_CHAT]) {
        const rest = app.pending[DRAFT_CHAT].filter((p) => p.clientId !== clientId)
        if (rest.length) app.pending[DRAFT_CHAT] = rest; else delete app.pending[DRAFT_CHAT]
    }
    const now = Date.now() / 1000
    if (!app.chats.some((c) => c.chat === realChat)) {
        app.chats = [
            ...app.chats,
            {
                chat: realChat,
                kind: 'new',
                title: tt('新对话', 'New conversation'),
                title_source: 'default',
                place: draft.place || null,
                isolation: draft.isolation || null,
                base_branch: draft.base_branch || '',
                folder: draft.worktree_path || '',
                worktree_managed: draft.worktree_path ? false : (draft.isolation === 'worktree' ? true : null),
                workspace_locked: true,
                model: draft.model || null,
                effort: draft.effort || null,
                model_options: draft.model_options || null,
                mode: draft.mode || null,
                created: now,
                updated: now,
                unread: 0,
                busy: false,
                pinned: false,
                archived: false,
            },
        ]
    }
    app.loaded[realChat] = true
    app.records[realChat] = app.records[realChat] || []
    if (movedPending.length) app.pending[realChat] = [...(app.pending[realChat] || []), ...movedPending]
    app.draft = null
    if (app.chat === DRAFT_CHAT) {
        if (!navJumping && navHistory[navIndex] !== realChat) {
            navHistory.splice(navIndex + 1)
            navHistory.push(realChat)
            if (navHistory.length > 50) navHistory.shift()
            navIndex = navHistory.length - 1
        }
        app.chat = realChat
        rememberIdentityChat(app.identity && app.identity.id, realChat)
        composer.show(app)
        sidebar.draw(app); drawChat(); panel.syncOpen(app)
        ensureChatStream()
        loop()
    } else {
        sidebar.draw(app)
    }
}
app.newProjectChat = (place, isolation = null, extra = {}) => { sidebar.expandProject(place); return newChat({ place, isolation, ...extra }) }
app.forkChat = async (parentChat, { seq = null, title: customTitle = null } = {}) => {
    const targetParent = parentChat || app.chat
    if (!targetParent || app.isDraft(targetParent)) return
    const baseRow = app.chats.find((c) => c.chat === targetParent) || sidebar.known(targetParent) || { chat: targetParent, kind: targetParent === 'main' ? 'main' : 'new', title: targetParent }
    if (baseRow.parent_chat) {
        toast(tt('子窗口不支持继续嵌套分叉', 'Sub-windows cannot be nested further'))
        return
    }
    const defaultTitle = customTitle || `${sidebar.title(baseRow)} · ${tt('分支', 'Fork')}`
    const r = await agent.newChat(app.identity.id, defaultTitle, {
        parent_chat: targetParent,
        fork: true,
        ...(seq != null ? { fork_from_seq: Number(seq) } : {}),
        ...(baseRow.place ? { place: baseRow.place } : {}),
    })
    if (!r.ok) return said(r)
    sidebar.expandParent(targetParent)
    await refreshList()
    if (r.data && r.data.chat) await openChat(r.data.chat)
}
app.openSshFolder = (placeRow) => composer.openSshProject(app, {
    initialHost: placeRow && (placeRow.target || placeRow.host),
    initialPort: placeRow && placeRow.port ? Number(placeRow.port) : null,
    initialPath: placeRow && placeRow.folder ? placeRow.folder : '~',
    skipHostStep: true,
    then: (place) => app.newProjectChat(place),
})
app.openSshAuthTerminal = (spec) => panel.openSshAuthTerminal(app, spec)
async function toggleTimeline() {
    if (app.view !== 'chat' || app.section) await openChat(app.chat)
    panel.toggleTimeline(app)
}
async function find() {
    if (app.view !== 'chat' || app.section) await openChat(app.chat)
    thread.openFind()
}

// ── the identity ──
function resetIdentitySessionState(nextIdentity = null) {
    identityEpoch += 1
    if (identityAbort) { try { identityAbort.abort() } catch { /* ignore */ } }
    identityAbort = typeof AbortController === 'function' ? new AbortController() : null
    clearTimeout(timer)
    closeChatStream()
    pulling = null
    ticking = null
    for (const k of Object.keys(lastSseBusyAt)) delete lastSseBusyAt[k]
    for (const list of Object.values(app.pending || {})) revokePendingBlobs(list)
    for (const c of Object.keys(app.handoff || {})) clearHandoff(c)
    if (nextIdentity) app.identity = nextIdentity
    Object.assign(app, { draft: null, records: {}, pending: {}, handoff: {}, last: {}, meta: {}, live: {}, queue: {}, loaded: {}, problems: {}, context: {}, hasMore: {}, loadingOlder: {}, stopping: {}, workspaceStats: {}, chats: [], approvals: [], chat: 'main' })
    navHistory.length = 0; navIndex = -1
    return identityEpoch
}

async function loadIdentity(preloaded) {
    const rows = (arguments.length ? preloaded : await get('/api/agent/identities')) || []
    const raw = Array.isArray(rows) ? rows : rows.identities || []
    const current = raw.find((i) => i.current && !i.moved) || raw.find((i) => !i.moved) || raw.find((i) => i.current) || raw[0]
    if (current) {
        const prevId = app.identity && app.identity.id
        const prevName = app.identity && app.identity.name
        const next = {
            id: current.id,
            name: current.name || current.id,
            model: current.model || '',
            effort: current.effort || '',
            model_options: current.model_options || null,
            avatar_preset: current.avatar_preset,
            has_avatar: !!current.has_avatar,
            avatar_mtime: current.avatar_mtime || 0,
            moved: !!current.moved,
        }
        if (prevId && prevId !== current.id) resetIdentitySessionState(next)
        else app.identity = next
        if (prevId && (prevId !== next.id || prevName !== next.name)) {
            plugins.notifyIdentityChanged(app.identity)
        }
    }
    app.identities = sortIdentities(raw, app.identity.id)
}

function idMenu(anchor) {
    const lang = language()
    const upd = update.menuItem(app)
    menu(anchor, [
        { head: tt('Ghost Bot', 'Ghost Bots') },
        ...app.identities.map((i) => ({ label: i.name || i.id, checked: i.id === app.identity.id,
            avatarHtml: renderAvatarHtml(i, { size: 22 }),
            right: i.moved ? tt('已停用', 'Retired') : '',
            sub: identitySubtitle(i, { lang }),
            run: () => {
                if (i.moved) { app.openSettingsFor('profile', i.id); return }
                if (i.id !== app.identity.id) useIdentity(i.id)
            } })),
    ], {
        side: 'top',
        label: tt('Ghost Bot', 'Ghost Bots'),
        filter: app.identities.length > 4 ? tt('搜索 Ghost Bot…', 'Search Ghost Bots…') : '',
        footer: [
            upd,
            { label: tt('编辑当前 Ghost Bot 与人设…', 'Edit Ghost Bot & persona…'), icon: 'edit', run: () => settings.open(app, 'profile') },
            { label: tt('新建 Ghost Bot…', 'New Ghost Bot…'), icon: 'plus', run: () => newIdentity() },
            { label: tt('从 OpenClaw 或 Hermes 导入…', 'Import from OpenClaw or Hermes…'), icon: 'latest', run: () => onboarding.importDialog(app) },
        ].filter(Boolean),
    })
}

async function useIdentity(id) {
    const r = await post('/api/agent/identity', { action: 'use', id })
    if (!r.ok) return said(r)
    rememberIdentityChat(app.identity && app.identity.id, app.chat)
    if (app.view === 'chat') composer.leave(app)
    const target = (app.identities || []).find((i) => i.id === id)
    const savedChat = resolveRestoredChat(lastChats.get(id), null, { draftId: DRAFT_CHAT })
    const epoch = resetIdentitySessionState({ id, name: (target && target.name) || id, model: (target && target.model) || '', effort: (target && target.effort) || '', model_options: (target && target.model_options) || null })
    settings.follow()
    const preloaded = r.data && (Array.isArray(r.data) || Array.isArray(r.data.identities)) ? r.data : null
    if (preloaded) await loadIdentity(preloaded)
    else await loadIdentity()
    if (identityEpoch !== epoch) return
    plugins.notifyIdentityChanged(app.identity)
    const listTask = refreshList()
    const chatTask = openChat(savedChat)
    slow({ skipIdentities: true })
    await Promise.all([listTask, chatTask])
    if (identityEpoch !== epoch || app.identity.id !== id || app.chat !== savedChat || savedChat === 'main') return
    if (Array.isArray(app.chats) && app.chats.length > 0 && resolveRestoredChat(savedChat, app.chats, { draftId: DRAFT_CHAT }) !== savedChat) {
        lastChats.set(id, null)
        await openChat('main')
    }
}
app.switchIdentity = useIdentity
// The identities changed (one was renamed, restored or made): the list of them again.
app.reloadIdentities = async () => { await loadIdentity(); sidebar.draw(app); settings.syncIdentityChrome(app); if (app.view === 'chat') composer.draw(app) }
app.afterRetire = async (id) => {
    const wasActive = app.identity.id === id
    await loadIdentity()
    if (wasActive && app.identity.id && app.identity.id !== id && !app.identity.moved) {
        await post('/api/agent/identity', { action: 'use', id: app.identity.id })
    }
    sidebar.draw(app)
    if (app.view === 'chat') drawChat()
    await settings.openFor(app, 'profile', id)
    panel.syncNativeBrowser(app)
    if (!app.identity.moved) app.refresh()
}
app.afterUnretire = async (id) => {
    await loadIdentity()
    sidebar.draw(app)
    settings.syncIdentityChrome(app)
    if (app.section) {
        await settings.openFor(app, app.section, id)
    } else if (app.identity.id === id) {
        const restored = resolveRestoredChat(lastChats.get(id), app.chats, { draftId: DRAFT_CHAT })
        await openChat(restored)
    }
    if (!app.identity.moved) app.refresh()
}
// An identity was deleted: when it was the one in use, another takes its place.
app.identityGone = async (id) => {
    lastChats.set(id, null)
    settings.follow()
    const rows = (await get('/api/agent/identities')) || []
    const left = (Array.isArray(rows) ? rows : rows.identities || []).filter((i) => i.id !== id)
    if (id !== app.identity.id || !left.length) { await app.reloadIdentities(); return settings.open(app, 'profile') }
    settings.closeSettings(app)
    return useIdentity((left.find((i) => i.current) || left[0]).id)
}

async function newIdentity(initial = {}) {
    return openBotWizard(app, {
        mode: 'new',
        initial,
        onAddProvider: (draft) => onboarding.modelDialog(app, {
            after: async () => {
                await app.modelHint()
                newIdentity(draft)
            },
        }),
    })
}
app.newIdentity = newIdentity

// ── following the life: the list, the life, the approvals ──
let ticking = null
function tick() {
    if (!ticking) {
        const p = list().finally(() => { if (ticking === p) ticking = null })
        ticking = p
    }
    return ticking
}
// the list as it is after what was just done (not a read that was already on its way)
async function refreshList() { if (ticking) await ticking; return tick() }
async function list() {
    const id = app.identity.id
    if (!id) return
    if (app.identity.moved) {
        sidebar.draw(app)
        if (app.view === 'chat') drawChat()
        return
    }
    const more = sidebar.query() // a search, or the archived chats, beside the list itself
    const reqOpts = { signal: identitySignal() }
    const [life, chats, approvals, extra] = await Promise.all([get('/api/agent/life', { identity: id }, reqOpts), agent.chats(id, {}, reqOpts), agent.approvals(id, reqOpts), more ? agent.chats(id, more, reqOpts) : null])
    if (app.identity.id !== id) return
    if (life) {
        // SSE precedence guard: never let a stale 1.5s poll snapshot bounce the open chat's busy state
        if (Date.now() - (lastSseBusyAt[app.chat] || 0) < 3000) {
            const wasBusyInLife = (app.life.busy || []).includes(app.chat)
            const nextBusy = Array.isArray(life.busy) ? life.busy.filter((c) => c !== app.chat) : []
            if (wasBusyInLife) nextBusy.push(app.chat)
            life.busy = nextBusy
            const wasStopInLife = (app.life.stopping || []).includes(app.chat)
            const nextStop = Array.isArray(life.stopping) ? life.stopping.filter((c) => c !== app.chat) : []
            if (wasStopInLife && wasBusyInLife) nextStop.push(app.chat)
            life.stopping = nextStop
        }
        app.life = life
        for (const c of Object.keys(app.stopping)) {
            if (!app.busy(c)) delete app.stopping[c]
        }
        for (const c of (life.stopping || [])) {
            if (app.busy(c)) app.setStopping(c, true)
        }
        const cur = app.identities.find((x) => x.id === id)
        if (cur && Array.isArray(life.places)) cur.places_count = life.places.length
    }
    if (chats) app.chats = chats.chats || []
    if (approvals) app.approvals = approvals.pending || []
    if (more && JSON.stringify(more) === JSON.stringify(sidebar.query())) sidebar.results(app, extra)
    else sidebar.draw(app)
    if (app.view === 'chat') { drawBar(); composer.draw(app); statusbar.draw(app) }
    else if (app.view === 'commons') { commons.refresh(app) }
}
async function slow({ skipIdentities = false } = {}) {
    const id = app.identity.id
    if (!id) return
    if (app.identity.moved) {
        if (!skipIdentities) {
            const idRows = await get('/api/agent/identities')
            if (idRows && app.identity.id === id) {
                const raw = Array.isArray(idRows) ? idRows : idRows.identities || []
                app.identities = sortIdentities(raw, app.identity.id)
                const cur = app.identities.find((x) => x.id === id)
                if (cur) app.identity.moved = !!cur.moved
            }
        }
        sidebar.draw(app)
        return
    }
    const reqOpts = { signal: identitySignal() }
    const [usage, learned, idRows] = await Promise.all([
        get('/api/agent/usage', { identity: id }, reqOpts),
        get('/api/agent/learned', { identity: id }, reqOpts),
        skipIdentities ? null : get('/api/agent/identities', null, reqOpts),
        skipIdentities && composer.hasSources() ? null : composer.loadSources(),
    ])
    if (app.identity.id !== id) return
    app.usage = usage || app.usage
    if (learned && Array.isArray(learned.skills)) app.skills = learned.skills
    if (idRows) {
        const raw = Array.isArray(idRows) ? idRows : idRows.identities || []
        app.identities = sortIdentities(raw, app.identity.id)
    }
    const cur = app.identities.find((x) => x.id === id)
    if (cur && app.usage) {
        if (app.usage.budget_available === false || app.usage.today?.budget_available === false) {
            cur.budget_available = false
            cur.today_cost_usd = null
        } else if (app.usage.today && app.usage.today.cost_usd != null) {
            cur.today_cost_usd = Number(app.usage.today.cost_usd) || 0
        }
    }
    sidebar.draw(app)
    if (app.view === 'chat') { drawBar(); composer.draw(app); statusbar.draw(app) }
    else if (app.view === 'commons') { commons.refresh(app) }
}
app.refresh = async () => {
    await Promise.all([refreshList(), slow()])
    if (app.view === 'chat') await app.kick()
    else if (app.view === 'calendar') await calendar.load(true)
}
// A community language's catalog arrives after the page is drawn: its fixed text is drawn again.
onLanguageChange(() => redraw())
app.refreshList = refreshList
app.redrawChat = () => drawChat()

// A setting changed on a settings page, from the palette or from the status bar: what shows it at once.
app.applied = (section, key, value) => {
    app.values[section] = { ...(app.values[section] || {}), [key]: value }
    if (section === 'general' && key === 'theme') theme(value)
    if (section === 'general' && key === 'language') setLanguage(value)
    plugins.notifySettingApplied(section, key, value)
    if (section === 'general' && key === 'language') redraw()
    if (section === 'general' && key === 'thinking') {
        const feed = $('.pg-feed')
        if (feed) feed._rows = ['']
        if (app.view === 'chat') thread.draw(app)
    }
    if (section === 'general' && key === 'background_activity') {
        app.records = {}
        app.last = {}
        app.loaded = {}
        app.hasMore = {}
        const feed = $('.pg-feed')
        if (feed) feed._rows = ['']
        if (app.view === 'chat' && !app.isDraft()) {
            pull({ initial: true }).finally(() => ensureChatStream())
        }
    }
    if (section === 'approvals' && key === 'mode' && app.view === 'chat') {
        composer.draw(app)
        panel.scheduleOverviewRefresh(app, 0)
    }
    if (app.view === 'chat') statusbar.draw(app)
}
async function setGeneral(key, value) {
    const r = await post('/api/app/settings', { general: { [key]: value } })
    if (!r.ok) return said(r)
    app.applied('general', key, value)
}
app.saveSetting = async (section, key, value) => {
    const spec = (app.schema && app.schema[section] && app.schema[section][key]) || {}
    const isIdentity = spec.scope === 'identity' && app.identity && app.identity.id
    const r = isIdentity
        ? await post('/api/agent/settings', { identity: app.identity.id, key: `${section}.${key}`, value })
        : await post('/api/app/settings', { [section]: { [key]: value } })
    if (!r.ok) return r
    settings.invalidateCache()
    if (isIdentity) {
        if (app.reloadIdentities) app.reloadIdentities()
    } else {
        app.applied(section, key, value)
    }
    return r
}
app.reopenSettings = (pageId) => {
    if (app.section === pageId) settings.open(app, pageId, true)
}
app.reloadSettings = async () => {
    const s = await get('/api/app/settings')
    if (s) {
        app.values = s.values || {}
        app.schema = s.schema || {}
        app.uiPlugins = s.ui_plugins || []
        app.chatCommands = s.chat_commands || []
        settings.invalidateCache()
        composer.invalidateSlashCommands()
        await plugins.sync(app)
    }
    return s
}
// Thinking display mode: SSOT from general.thinking ('collapsed' | 'expanded' | 'hidden').
app.thinkingMode = () => {
    const v = app.values && app.values.general && app.values.general.thinking
    if (v === 'collapsed' || v === 'expanded' || v === 'hidden') return v
    if (prefs.get('thinking.show', null) === false) return 'hidden'
    return 'collapsed'
}
// Background checks display mode: SSOT from general.background_activity ('hidden' | 'collapsed').
app.backgroundActivityMode = () => {
    const v = app.values && app.values.general && app.values.general.background_activity
    return v === 'collapsed' ? 'collapsed' : 'hidden'
}
app.editingQueueId = (chat = app.chat) => composer.editingQueueId(app, chat)

// The frame again in the page's language, on the view that was open.
function redraw() {
    const section = app.section
    if (app.view === 'chat') composer.leave(app)
    frame()
    composer.show(app)
    sidebar.draw(app); drawChat(); panel.render(app); panel.syncTerminal(app)
    if (app.view === 'calendar') openCalendar()
    else if (app.view === 'customizations') openCustomizations()
    if (section) settings.open(app, section)
    update.draw(app)
}

// ── approvals and failed turns ──
async function answer(code, accept, reason = '', scope = 'once') {
    const r = await agent.answer(app.identity.id, code, accept, reason, scope)
    if (!r.ok) said(r)
    else if (r.data && r.data.handled_elsewhere) toast(tt('这个请求已经在别处回答过了。', 'This request was already answered elsewhere.'))
    await Promise.all([refreshList(), app.kick()])
    composer.focus()
}
const record = (seq) => (app.records[app.chat] || []).find((r) => String(r.seq) === String(seq))
// Undo to a user message: truncate transcript + model context to strictly before `seq`,
// optionally restore the git checkpoint, and place the message back into the composer.
async function rewindTo(seq, { resend = false } = {}) {
    const r = record(seq)
    if (!r) return
    const cpRec = (app.records[app.chat] || []).find((x) => x.event === 'checkpoint' && String(x.target_seq) === String(seq) && x.checkpoint && x.checkpoint.sha)
    const hasCp = !!((r.checkpoint && r.checkpoint.sha) || cpRec)
    let restoreFiles = hasCp
    if (!resend) {
        const go = await new Promise((resolve) => {
            const d = dialog(`<h5>${tt('回退到此处？', 'Undo to this point?')}</h5>`
                + `<p class="say">${tt('此消息及之后的所有对话记录将被回退，该消息会放回输入框方便修改重发。', 'This message and everything after it will be undone, and the message will be placed back in the composer.')}</p>`
                + (hasCp ? `<label class="check"><input type="checkbox" data-rf checked><span>${tt('同时恢复项目文件到此消息前的检查点', 'Also restore project files to the checkpoint before this message')}</span></label>` : '')
                + `<div class="row"><span class="res"></span><button type="button" class="btn quiet" data-no>${tt('取消', 'Cancel')}</button><button type="button" class="btn danger" data-default>${tt('回退', 'Undo')}</button></div>`)
            d.querySelector('[data-no]').onclick = () => { closeDialog(); resolve(null) }
            d.querySelector('[data-default]').onclick = () => {
                const rf = d.querySelector('[data-rf]')
                const choice = rf ? rf.checked : false
                closeDialog(); resolve({ restoreFiles: choice })
            }
        })
        if (!go) return
        restoreFiles = go.restoreFiles
    }
    const chat = app.chat
    const res = await agent.chatsAct(app.identity.id, 'rewind', chat, { seq: Number(seq), restore_files: restoreFiles })
    if (!res.ok) return said(res, tt('回退失败', 'Undo failed'))
    const rw = (res.data && res.data.rewound) || {}
    if (res.data && Array.isArray(res.data.chats)) app.chats = res.data.chats
    const kept = Array.isArray(rw.records) ? rw.records : []
    app.records[chat] = kept
    revokePendingBlobs(app.pending[chat])
    clearHandoff(chat)
    delete app.pending[chat]
    app.last[chat] = kept.length ? kept[kept.length - 1].seq : 0
    app.live[chat] = null
    closeChatStream()
    drawChat(); sidebar.draw(app); panel.render(app, { force: true })
    ensureChatStream()
    if (resend && rw.text) {
        await composer.send(app, rw.text)
    } else if (rw.text) {
        composer.loadText(rw.text)
        toast(rw.files_restored ? tt('已回退对话并恢复文件', 'Undone and files restored') : tt('已回退到此处', 'Undone to this point'))
    }
}

async function regenerate(seq) {
    const recs = app.records[app.chat] || []
    let i = recs.findIndex((x) => String(x.seq) === String(seq))
    while (i >= 0 && recs[i].event !== 'user') i--
    if (i < 0) return toast(tt('找不到对应的提问，无法重新生成', 'Could not find the prompt to regenerate'), { error: true })
    return rewindTo(recs[i].seq, { resend: true })
}

// Retry a failed turn: if actions already ran in that turn, continue from where it stopped
// rather than re-sending the entire original prompt from scratch.
function retry(seq) {
    const recs = app.records[app.chat] || []
    const errIdx = recs.findIndex((r) => String(r.seq) === String(seq))
    const { canContinue, canRetry, retryText, retryFiles } = inspectErrorTurn(recs, errIdx)
    if (canContinue) return composer.send(app, tt('继续', 'Continue'), { files: [], skipSlash: true, place: null })
    if (!canRetry) return toast(tt('未找到对应消息记录，无法重试，请重新发送。', 'Original message not found; please send it again.'), { error: true })
    return composer.send(app, retryText, { files: retryFiles, skipSlash: true, place: null })
}
function copyError(seq) {
    const r = record(seq) || {}
    return copy(formatErrorCopy(r, {
        chat: app.chat,
        fallbackModel: composer.modelOf(app),
        formatProvider: (provider) => models.providerDisplay(provider).title || provider,
    }), tt('错误已复制', 'Error copied'))
}
// Open logs: the end of the host's log, in the window (the page may be on another computer than the log).
async function openLogs(seq) {
    const r = record(seq) || {}
    const close = `<div class="row"><span class="res"></span><button type="button" class="btn quiet" data-copy hidden>${tt('复制', 'Copy')}</button><button type="button" class="btn" data-default data-dismiss>${tt('关闭', 'Close')}</button></div>`
    const d = dialog(`<h5>${tt('日志', 'Logs')}</h5><div class="logs">${loading()}</div>${close}`)
    d.classList.add('wide')
    d.querySelector('[data-default]').onclick = closeDialog
    const got = await get('/api/app/log', { lines: 200 })
    if (!document.contains(d)) return
    const box = d.querySelector('.logs'), copyButton = d.querySelector('[data-copy]')
    let text = ''
    if (got && Array.isArray(got.lines)) {
        text = got.lines.join('\n')
        box.innerHTML = `<p class="note">${esc(got.path || '')}</p><pre class="logtail" tabindex="0">${esc(text) || esc(tt('（日志是空的）', '(the log is empty)'))}</pre>`
        const pre = box.querySelector('pre'); pre.scrollTop = pre.scrollHeight
    } else {
        const why = failed.get('/api/app/log') || {}
        const missing = why.status === 404
        text = r.log || ''
        box.innerHTML = problem(missing ? { error: tt('当前后台版本不支持在窗口查看日志。', 'This host version does not support viewing logs in-app.'), fix: tt('日志文件位于数据目录的 logs/host.log。', 'Log file: logs/host.log in the data directory.') } : why, { title: tt('无法加载日志', 'Failed to load logs') })
            + (r.log ? `<p class="note">${esc(tt('日志文件：', 'Log file: '))}<code>${esc(r.log)}</code></p>` : '')
    }
    copyButton.hidden = !text
    copyButton.onclick = () => copy(text)
}

// ── the palette: every place and action by name ──
function commands() {
    const go = tt('前往', 'Go to'), act = tt('操作', 'Action'), look = tt('外观', 'Appearance')
    const inChat = app.view === 'chat' && !app.section
    const tool = (id) => ({ title: tt(`打开${panel.toolName(id)}`, `Open ${panel.toolName(id)}`), group: tt('工具', 'Tools'), icon: id, run: async () => { if (!inChat) await openChat(app.chat); panel.open(app, id) } })
    const themes = [['system', '跟随系统', 'follow the system'], ['light', '亮色', 'light'], ['dark', '暗色', 'dark']]
    const languages = [['system', '跟随系统', 'follow the system'], ['zh', '中文', '中文'], ['en', 'English', 'English']]
    const thinkingModes = [['collapsed', '默认折叠', 'collapsed'], ['expanded', '展开', 'expanded'], ['hidden', '隐藏', 'hidden']]
    return [
        { title: tt('新对话', 'New chat'), group: act, icon: 'edit', keys: keys.keysOf('new-chat'), run: newChat },
        ...(inChat && app.busy(app.chat) ? [{ title: tt('停止生成', 'Stop generation'), group: act, icon: 'stop', keys: 'Esc', run: () => composer.stop(app) }] : []),
        { title: tt('在当前对话中查找', 'Find in this chat'), group: act, icon: 'search', keys: keys.keysOf('find'), run: find },
        { title: tt('搜索对话', 'Search chats'), group: act, icon: 'search', keys: keys.keysOf('search-chats'), run: () => sidebar.search(app) },
        { title: tt('收件箱（优先事项）', 'Inbox (Priority)'), group: go, icon: 'inbox', keys: keys.keysOf('inbox'), also: 'inbox priority approvals 通知 待批准 收件箱 优先事项', run: () => sidebar.toggleInbox(app) },
        { title: tt('切换当前对话模型…', 'Switch conversation model…'), group: act, icon: 'model', also: 'model 模型', run: async () => { if (!inChat) await openChat(app.chat); composer.pickModel(app) } },
        ...sidebar.commands(app),
        ...buildViewCommands({
            tt,
            go,
            commonsTabs: commons.TABS,
            openCalendar,
            openCommons,
            openTree: () => openCustomizations('tree'),
            openCustomizations,
            openSettings: () => settings.open(app, app.section || 'general'),
            settingsKeys: keys.keysOf('settings'),
        }),
        { title: tt('收起或展开左栏', 'Hide or show the sidebar'), group: act, icon: 'sidebar', keys: keys.keysOf('sidebar'), run: sideToggle },
        { title: tt('打开或收起概览面板', 'Toggle Overview panel'), group: act, icon: 'overview', keys: keys.keysOf('tools'), run: () => panel.toggle(app) },
        { title: tt('打开或收起底部终端', 'Toggle bottom terminal'), group: act, icon: 'terminal', keys: keys.keysOf('terminal'), run: async () => { if (!inChat) await openChat(app.chat); panel.toggleTerminal(app) } },
        ...panel.RAIL.filter(([id]) => id !== 'terminal').map(([id]) => tool(id)),
        { title: tt('显示或隐藏时间线', 'Show or hide the timeline'), group: act, icon: 'timeline', run: toggleTimeline },
        ...thinkingModes.map(([id, zh, en]) => ({ title: tt(`思考过程：${zh}`, `Thinking display: ${en}`), group: look, also: 'thinking reasoning 思考', run: () => setGeneral('thinking', id) })),
        { title: tt('快捷键', 'Keyboard shortcuts'), group: go, icon: 'keyboard', keys: keys.keysOf('shortcuts'), run: openShortcuts },
        ...SECTIONS.map(([id]) => ({ title: `${tt('设置', 'Settings')} › ${sectionName(id)}`, group: go, icon: 'settings', run: () => settings.open(app, id) })),
        ...themes.map(([id, zh, en]) => ({ title: tt(`主题：${zh}`, `Theme: ${en}`), group: look, also: 'theme dark light 主题', run: () => setGeneral('theme', id) })),
        ...plugins.paletteCommands(),
        ...languages.map(([id, zh, en]) => ({ title: tt(`语言：${zh}`, `Language: ${en}`), group: look, also: 'language 语言', run: () => setGeneral('language', id) })),
        ...app.identities.filter((i) => i.id !== app.identity.id).map((i) => (i.moved
            ? { title: tt(`重新启用身份 ${i.name || i.id}`, `Re-enable identity ${i.name || i.id}`), group: tt('身份', 'Identity'), also: i.id, run: () => app.openSettingsFor('profile', i.id) }
            : { title: tt(`切换到身份 ${i.name || i.id}`, `Switch to identity ${i.name || i.id}`), group: tt('身份', 'Identity'), also: i.id, run: () => useIdentity(i.id) })),
        ...app.chats.map((c) => ({ title: sidebar.title(c), group: tt('对话', 'Chat'), also: c.chat, run: () => openChat(c.chat) })),
    ]
}

// ── actions and keys ──
function actions() {
    on('chat-open', (n) => openChat(n.dataset.arg))
    on('chat-new', () => newChat())
    on('chat-new-loose', () => newChat({ loose: true }))
    on('project-new-chat', (n) => app.newProjectChat(n.dataset.arg))
    on('project-open-folder', () => composer.openFolder(app, { then: (place) => app.newProjectChat(place) }))
    on('project-open-ssh', () => composer.openSshProject(app, { then: (place) => app.newProjectChat(place) }))
    on('calendar', openCalendar)
    on('commons', (n) => openCommons((n && n.dataset && n.dataset.arg) || null))
    on('tree', () => openCustomizations('tree'))
    on('customizations', (n) => openCustomizations((n && n.dataset && n.dataset.arg) || null))
    settings.actions(app)
    calendar.actions(app, { blocked: () => dialogOpen() || menuOpen() || paletteOpen() })
    commons.actions(app)
    customizations.actions(app)
    on('copy-text', (n) => copy(n.dataset.arg))
    on('identity-menu', (n) => idMenu(n))
    on('identity-unretire', async () => {
        const id = app.identity && app.identity.id
        if (!id) return
        const r = await post('/api/agent/take', { identity: id, action: 'unretire' })
        if (!r.ok) return said(r)
        toast(tt('已重新启用', 'Re-enabled'))
        await app.afterUnretire(id)
    })
    on('approvals-next', () => sidebar.openInbox(app))
    on('approval-jump', (n) => thread.focusApproval((n && n.dataset && n.dataset.arg) || null))
    on('side-toggle', sideToggle)
    on('timeline', toggleTimeline)
    on('find', find)
    on('find-next', () => thread.step(1))
    on('find-prev', () => thread.step(-1))
    on('find-close', () => thread.closeFind())
    on('latest', () => thread.toLatest())
    on('feed-older', () => app.loadOlder(app.chat))
    on('copy-code', (n) => copy(n.closest('.cb').querySelector('pre').textContent))
    on('open-file', (n) => {
        const baseHost = n && typeof n.closest === 'function' ? n.closest('[data-base-path]') : null
        const basePath = baseHost ? (baseHost.dataset.basePath || '') : ''
        return panel.openFile(
            app,
            n.dataset.path || n.dataset.arg,
            n.dataset.line ? Number(n.dataset.line) : null,
            basePath ? { basePath } : {},
        )
    })
    on('artifact-open', (n) => panel.openArtifact(app, n.dataset.arg))
    on('open-preview', async (n) => {
        const previewPath = n.dataset.previewPath || ''
        if (previewPath) {
            const previewRoot = n.dataset.previewRoot || ''
            const payload = {
                action: 'mount',
                identity: app.identity.id,
                chat: app.chat,
                path: previewPath,
                title: n.dataset.previewTitle || '',
            }
            if (previewRoot) payload.root = previewRoot
            const r = await post('/api/app/previews', payload)
            const mountedUrl = r && r.ok && r.data && r.data.preview && r.data.preview.url
            if (mountedUrl) { panel.openUrl(app, mountedUrl); return }
            if (r && !r.ok && !n.dataset.arg) { said(r); return }
        }
        panel.openUrl(app, n.dataset.arg)
    })
    on('artifact-copy', () => panel.copyViewingArtifact(app))
    on('artifact-open-external', (n) => panel.openViewingArtifactExternal(n.dataset.full))
    on('reveal-local-path', (n) => revealInFileManager(n.dataset.arg))
    on('open-local-path', async (n) => {
        const baseHost = n && typeof n.closest === 'function' ? n.closest('[data-base-path]') : null
        const basePath = baseHost ? (baseHost.dataset.basePath || '') : ''
        const r = await post('/api/app/open_path', { path: n.dataset.arg, ...localFileContext(app, basePath) })
        if (!r.ok) said(r)
    })
    on('artifact-approve', async (n) => {
        const row = app.row()
        if ((row.mode || ((app.values.approvals || {}).mode) || 'auto') === 'plan') {
            await agent.chatsAct(app.identity.id, 'mode', app.chat, { mode: 'auto' })
            await app.refreshList()
        }
        const name = n.dataset.arg || 'implementation_plan.md'
        await composer.send(app, tt(`已批准 ${name}，请按方案开始实施。`, `Approved ${name}. Please proceed with implementation.`))
    })
    on('msg-copy', (n) => { const r = record(n.dataset.arg); if (r && r.text) copy(r.text, tt('已复制', 'Copied')) })
    on('msg-fork', (n) => app.forkChat(app.chat, { seq: n.dataset.arg }))
    on('msg-rewind', (n) => rewindTo(n.dataset.arg))
    on('msg-regen', (n) => regenerate(n.dataset.arg))
    on('model-pick', (n) => composer.pickModel(app, n))
    on('effort-pick', (n) => composer.pickEffort(app, n))
    on('mode-pick', (n) => composer.pickMode(app, n))
    on('where-pick', (n) => composer.pickWhere(app, n))
    on('worktree-pick', (n) => composer.pickWorktree(app, n))
    on('approvals-level', (n) => statusbar.approvalsMenu(app, n))
    on('reload', () => location.reload())
    on('refresh', () => app.refresh())
    on('starter', (n) => composer.send(app, n.dataset.arg))
    on('turn-stop', () => composer.stop(app))
    on('attach', () => composer.attachPick())
    on('attach-remove', (n) => composer.attachRemove(app, +n.dataset.arg))
    on('attach-retry', (n) => composer.attachRetry(app, +n.dataset.arg))
    on('queue-toggle', () => composer.queueToggle(app))
    on('queue-edit', (n) => composer.queueEdit(app, n.dataset.arg))
    on('queue-save', () => composer.queueSave(app))
    on('queue-cancel', () => composer.queueCancel(app))
    on('queue-remove', (n) => composer.queueRemove(app, n.dataset.arg))
    on('queue-now', (n) => composer.queueNow(app, n.dataset.arg))
    on('queue-resume', () => composer.queueResume(app))
    on('queue-clear', () => composer.queueClear(app))
    on('att-lightbox', (n) => openLightboxFromButton(n))
    on('att-preview', (n) => {
        if (n.dataset.scope === 'composer') composer.attachPreview(app, +n.dataset.idx)
        else openLightboxFromButton(n)
    })
    on('tool', (n) => panel.open(app, n.dataset.arg || 'home'))
    on('tool-close', (n) => panel.close(app, n.dataset.arg))
    on('tool-tab', (n) => panel.open(app, n.dataset.arg))
    on('tools-toggle', () => panel.toggle(app))
    on('tools-close', () => panel.closePanel(app))
    on('panel-expand', () => panel.toggleExpand(app))
    on('terminal-toggle', () => panel.toggleTerminal(app))
    on('terminal-close', () => panel.closeTerminal(app))
    on('overview-back', () => panel.backToOverview(app))
    on('tab-select', (n) => n.dataset.tabId && panel.activateTab(app, n.dataset.tabId))
    on('tab-close', (n) => n.dataset.tabId && panel.closeTab(app, n.dataset.tabId))
    on('tab-new', () => panel.openNewTab(app, { focusInput: true }))
    on('tab-new-browser', () => panel.openBrowserTab(app, '', { focusInput: true }))
    on('overview-refresh', () => panel.render(app, { force: true }))
    on('overview-menu', (n) => panel.overviewMenu(app, n))
    on('overview-card-toggle', () => panel.setOverviewCardVisible(app, !panel.isOverviewCardVisible()))
    on('tool-retry', () => panel.render(app, { force: true }))
    on('nav-back', () => app.navBack())
    on('nav-forward', () => app.navForward())
    on('ctx-inspect', (n) => statusbar.openContextInspector(app, n))
    on('ctx-compact', async () => {
        const r = await post('/api/agent/compact', { identity: app.identity.id, chat: app.chat })
        if (!r.ok) return said(r)
        toast(tt('已压缩上下文', 'Context compacted'))
        app.kick()
    })
    on('chat-more', (n) => {
        const c = row()
        menu(n, [
            { label: tt('在对话中查找', 'Find in conversation'), icon: 'search', keys: keys.keysOf('find'), run: find },
            { label: tt('切换时间线', 'Toggle timeline'), icon: 'timeline', checked: panel.isTimelineOpen(app), run: toggleTimeline },
            { label: tt('切换底部终端', 'Toggle terminal'), icon: 'terminal', keys: keys.keysOf('terminal'), checked: panel.isTerminalOpen(), run: () => panel.toggleTerminal(app) },
            { label: tt('切换右侧边栏', 'Toggle side panel'), icon: 'overview', keys: keys.keysOf('tools'), checked: panel.isOpen(), run: () => panel.toggle(app) },
            ...(!panel.isOpen() ? [{ label: tt('显示悬浮概览卡', 'Show Overview card'), checked: panel.isOverviewCardVisible(), run: () => panel.setOverviewCardVisible(app, !panel.isOverviewCardVisible()) }] : []),
            '-',
            { label: tt('查看上下文分析', 'Inspect context'), icon: 'context', run: () => statusbar.openContextInspector(app, $('.ctx-btn')) },
            ...(!c.parent_chat && !app.isDraft(c.chat) ? [{ label: tt('分叉子对话', 'Fork sub-chat'), icon: 'branch', run: () => app.forkChat(c.chat) }] : []),
            ...(c.kind !== 'main' ? [
                { label: tt('重命名对话…', 'Rename conversation…'), icon: 'edit', run: () => sidebar.rename(app, c.chat) },
                { label: tt('删除对话…', 'Delete conversation…'), icon: 'trash', danger: true, run: () => sidebar.remove(app, c.chat) },
            ] : []),
        ], { align: 'end', label: tt('对话操作', 'Conversation actions') })
    })
    on('mention-open', (n) => {
        const scope = n.dataset.scope, ref = n.dataset.arg || ''
        if (scope === 'file') panel.openFile(app, ref)
        else if (scope === 'artifact') panel.openArtifact(app, ref)
        else if (scope === 'chat') openChat(ref)
        else if (scope === 'rule') app.openSettings('rules')
        else if (scope === 'memory') app.openSettings('learned')
        else if (scope === 'skill') app.openSettings('skills')
    })
    on('update-go', () => update.restart(app))
    on('update-interrupt', () => update.restart(app, true))
    on('update-cancel', () => update.cancel(app))
    on('update-hide', () => update.dismiss(app))
    on('update-check', () => update.check(app))
    on('approve', (n) => answer(n.dataset.arg, true))
    on('approve-session', (n) => answer(n.dataset.arg, true, '', 'session'))
    on('approve-place', (n) => answer(n.dataset.arg, true, '', 'place'))
    on('decline-why', (n) => thread.declineWhy(n))
    on('decline', (n) => answer(n.dataset.arg, false, thread.reasonOf(n)))
    on('card-dismiss', (n) => n.closest('.pe').remove())
    on('pair', async (n) => {
        const r = await post('/api/agent/channels', { identity: app.identity.id, action: 'pair', account: n.dataset.arg, code: n.dataset.code })
        if (!r.ok) return said(r)
        toast(tt('已批准', 'Approved'))
    })
    on('turn-continue', () => composer.send(app, tt('继续', 'Continue'), { files: [], skipSlash: true, place: null }))
    on('turn-retry', (n) => retry(n.dataset.arg))
    on('turn-model', () => composer.pickModel(app))
    on('turn-logs', (n) => openLogs(n.dataset.arg))
    on('turn-copy', (n) => copyError(n.dataset.arg))
    sidebar.actions(app)
}

function shortcuts() {
    keys.bind('palette', () => openPalette(commands()))
    keys.bind('shortcuts', openShortcuts)
    keys.bind('settings', () => (app.section ? settings.closeSettings(app) : settings.open(app, 'general')))
    keys.bind('new-chat', newChat)
    keys.bind('sidebar', sideToggle)
    keys.bind('tools', () => { if (app.view === 'chat' && !app.section) panel.toggle(app) })
    keys.bind('terminal', () => { if (app.view === 'chat' && !app.section) panel.toggleTerminal(app) })
    keys.bind('nav-back', () => app.navBack())
    keys.bind('nav-forward', () => app.navForward())
    keys.bind('find', find)
    keys.bind('search-chats', () => sidebar.search(app))
    keys.bind('inbox', () => sidebar.toggleInbox(app))
    // Esc, asked in this order: what is open over the page, then what has the keyboard, then
    // the views, and with nothing left the turn at work
    const within = (selector) => !!(document.activeElement && document.activeElement.closest && document.activeElement.closest(selector))
    keys.onEscape(5, () => plugins.handleEscape())
    keys.onEscape(10, closePalette)
    keys.onEscape(20, () => closeMenu(true))
    keys.onEscape(30, closeDialog)
    keys.onEscape(40, () => within('.pg-findbar') && thread.closeFind())
    keys.onEscape(42, () => thread.escapeCard((code) => answer(code, false)))
    keys.onEscape(44, () => (within('.pe-unread-wrap.editing') || within('.pg-queue')) && composer.queueCancel(app))
    keys.onEscape(46, () => sidebar.escape(app))
    keys.onEscape(50, () => thread.closeFind())
    keys.onEscape(55, () => app.view === 'calendar' && !app.section && calendar.escape())
    keys.onEscape(60, () => { if (!app.section) return false; settings.closeSettings(app); return true })
    keys.onEscape(65, () => { if (!panel.isOpen() || matchMedia('(min-width: 1040px)').matches) return false; panel.closePanel(app); return true })
    keys.onEscape(70, () => { const root = $('.app'); if (!root.classList.contains('side-open')) return false; root.classList.remove('side-open'); return true })
    keys.onEscape(90, () => { if (app.view !== 'chat' || !app.busy(app.chat)) return false; composer.stop(app); return true })
    // with a dialog, a menu or the palette open, the keys are theirs
    keys.start({ blocked: (id) => (plugins.isBlockingKeys() || dialogOpen() || menuOpen() || paletteOpen()) && id !== 'palette' })
}

async function main() {
    const [setRaw, idRows] = await Promise.all([get('/api/app/settings'), get('/api/agent/identities')])
    const set = setRaw || {}
    app.values = set.values || {}; app.schema = set.schema || {}; app.uiPlugins = set.ui_plugins || []; app.chatCommands = set.chat_commands || []
    setLanguage((app.values.general || {}).language)
    theme((app.values.general || {}).theme)
    matchMedia('(prefers-color-scheme: light)').addEventListener('change', () => theme((app.values.general || {}).theme))
    app.record = record
    app.rewindTo = rewindTo
    app.regenerate = regenerate
    app.openLightbox = openLightboxFromButton
    actions(); shortcuts()
    sash.start()
    wireActions(document); tips(document); contextmenu.mount(app)
    onReach(reach)
    frame()
    plugins.initEarly(app)
    // the app's name on this channel (The Harness Dev on the dev channel), where the page shows it
    get('/api/app').then((s) => { if (s && s.product) { document.title = s.product; const mode = $('.pg-mode'); if (mode) mode.textContent = s.product } })
    await loadIdentity(idRows)
    await plugins.sync(app)
    if (!app.identity.id) {
        // No identity to show: the host says why (a package it left out, or the request's own failure).
        const host = (await get('/api/host')) || {}
        const left = Object.values(host.problems || {})
        $('.pg-feed').innerHTML = problem(left.length ? { error: left.join(' · ') }
            : failed.get('/api/agent/identities') || { error: tt('服务未返回身份信息。', 'Host returned no identity.'), fix: tt('在终端运行 the-harness doctor 查看原因。', 'Run the-harness doctor in a terminal to see why.') },
        { title: tt('无法启动', 'Failed to start'), retry: 'reload' })
        return
    }
    await tick()
    const view = new URLSearchParams(location.search).get('view')
    const chat = new URLSearchParams(location.search).get('chat')
    if (!userNavigated) {
        const initialChat = chat || resolveRestoredChat(lastChats.get(app.identity.id), app.chats, { draftId: DRAFT_CHAT })
        await openChat(initialChat)
        if (view === 'calendar') openCalendar()
        else if (view && view.startsWith('commons')) openCommons(view.split(':')[1] || null)
        else if (view === 'tree' || (view && view.startsWith('customizations'))) openCustomizations(view === 'tree' ? 'tree' : (view.split(':')[1] || null))
        else if (view && view.startsWith('settings')) settings.open(app, view.split(':')[1] || 'general')
    }
    const slowInit = slow()
    await slowInit
    setInterval(tick, LIST_MS); setInterval(slow, SLOW_MS)
    let lastFocusOverviewRefreshAt = 0
    const refreshOverviewOnFocus = () => {
        if (document.hidden || app.view !== 'chat' || app.section || !app.identity.id || app.isDraft(app.chat)) return
        const now = Date.now()
        if (now - lastFocusOverviewRefreshAt < 3000) return
        lastFocusOverviewRefreshAt = now
        panel.scheduleOverviewRefresh(app, 250, { force: true })
    }
    document.addEventListener('visibilitychange', () => {
        if (!document.hidden && app.view === 'chat') {
            if (!app.section && app.identity.id && !app.isDraft(app.chat)) {
                const hit = app.chats.find((c) => c.chat === app.chat)
                if (hit && (hit.unread || hit.last_error)) {
                    hit.unread = 0; hit.last_error = null; sidebar.draw(app)
                    agent.opened(app.identity.id, app.chat).finally(() => tick())
                }
            }
            app.kick()
            refreshOverviewOnFocus()
        }
    })
    window.addEventListener('focus', refreshOverviewOnFocus)
    onboarding.start(app)
    update.start(app)
}

main()
