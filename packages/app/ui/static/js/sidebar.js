// The left column: New chat, Calendar, the chats, Settings and the identity at the bottom.
// The list is Hermes Desktop's session list ("Sessions & profiles", the left sidebar): search
// (the host looks in titles and in what was said), pinned chats first, archiving to keep the
// list short, rename and delete; each from the row's menu, the right mouse button or the
// keyboard (Shift+F10 the menu, F2 rename, Delete). The chats are the host's
// (GET/POST /api/agent/chats), the same ones the terminal shows; one made there appears here
// with the next reading of the list. The calendar's entry here is the plan's own.
import { esc, tt, when } from './i18n.js'
import { agent, failed } from './api.js'
import { $, $$, ic, on, menu, overlayHost, said, toast, confirm, ask, loading, empty, problem, copy } from './ui.js'
import { icon } from './icons.js'
import { renderAvatarHtml } from './avatars.js'
import { buildInboxModel, markableReadChats, renderInboxHtml } from './inbox.js'
import { prefs } from './prefs.js'
import * as keys from './keys.js'

// Milliseconds after the last key before the host is asked to search.
const SEARCH_MS = 200
const DRAG_THRESHOLD = 5
const PROJECT_KINDS = new Set(['folder', 'ssh'])

let q = '' // what the search field holds
let archived = false // the list shows the archived chats
let found = null // the host's answer for the search or the archived chats; null while it is read
let searching = null
let inboxOpen = false // Codex/T3-style sidebar Priority/Inbox mode
let inboxFilter = 'all' // 'all' | 'approval' | 'unread'
let activeDrag = null // pointer-based project drag session
let deferredDrawApp = null // redraw deferred until drag finishes
let suppressNextClick = false
let lastVisibleProjectIds = [] // current rendered visual order of projects in .pg-list
let openBgPop = null // { node, anchor, app, off } | null

const DEFAULT_VIEW = { groupBy: 'project', sortChats: 'updated', sortProjects: 'custom', filter: 'all' }
const viewPrefs = () => ({ ...DEFAULT_VIEW, ...(prefs.get('side.view', {}) || {}) })
function setViewPref(patch) {
    prefs.set('side.view', { ...viewPrefs(), ...patch })
}
function hasCustomView() {
    const v = viewPrefs()
    return archived || v.groupBy !== 'project' || v.sortChats !== 'updated' || v.sortProjects !== 'custom' || v.filter !== 'all'
}

export const CHAT_GROUP_PREVIEW_LIMIT = 5
export const PROJECT_PREVIEW_LIMIT = CHAT_GROUP_PREVIEW_LIMIT

const CHAT_GROUP_KINDS = {
    project: { closedPref: 'proj.closed' },
    sub: { closedPref: 'chat.collapsedParents' },
}
const expandedGroupKeys = new Set()
const groupKey = (kind, id) => `${kind}:${id}`
const closedGroupSet = (kind) => new Set(prefs.get(CHAT_GROUP_KINDS[kind].closedPref, []))
const isGroupClosed = (kind, id) => closedGroupSet(kind).has(id)
function toggleGroupClosed(kind, id) {
    if (!id || !CHAT_GROUP_KINDS[kind]) return
    const set = closedGroupSet(kind)
    if (set.has(id)) set.delete(id)
    else set.add(id)
    prefs.set(CHAT_GROUP_KINDS[kind].closedPref, [...set])
}
function expandGroup(kind, id) {
    if (!id || !CHAT_GROUP_KINDS[kind]) return
    const set = closedGroupSet(kind)
    if (set.delete(id)) prefs.set(CHAT_GROUP_KINDS[kind].closedPref, [...set])
}
const isGroupExpanded = (kind, id) => expandedGroupKeys.has(groupKey(kind, id))
function toggleGroupExpanded(kind, id) {
    if (!id || !CHAT_GROUP_KINDS[kind]) return
    const key = groupKey(kind, id)
    if (expandedGroupKeys.has(key)) expandedGroupKeys.delete(key)
    else expandedGroupKeys.add(key)
}

export function isEmptyDraftGhost(c, currentChat = null) {
    return !!(c && c.kind === 'new' && c.created_by !== 'agent' && !c.parent_chat && !c.workspace_locked && !c.busy && c.title_source === 'default' && c.chat !== currentChat)
}

export function showProjectPlaceChat(c, { currentChat = null, busy = null } = {}) {
    if (!c || c.kind !== 'place') return false
    const isBusy = !!(c.busy || (busy && busy.has(c.chat)))
    return !!(c.has_turns || isBusy || c.unread || c.chat === currentChat || Number(c.children_count || 0) > 0)
}

export function groupChildChats(chats, parentIds) {
    const validParents = parentIds instanceof Set ? parentIds : new Set(Array.isArray(parentIds) ? parentIds : [])
    const childrenByParent = new Map()
    const topLevel = []
    for (const c of (Array.isArray(chats) ? chats : [])) {
        if (!c) continue
        const pid = c.parent_chat || null
        if (pid && pid !== c.chat && validParents.has(pid)) {
            if (!childrenByParent.has(pid)) childrenByParent.set(pid, [])
            childrenByParent.get(pid).push(c)
        } else {
            topLevel.push(c)
        }
    }
    return { topLevel, childrenByParent }
}

export function isHiddenPlaceShell(c, { projectIds = null, connectedPlaceIds = null, currentChat = null, busy = null } = {}) {
    if (!c || c.kind !== 'place') return false
    // Dedicated top-level Commons view owns local Commons rooms; hide duplicate sidebar rows unless currently opened.
    if (c.place === 'commons' && c.chat !== currentChat) return true
    if (showProjectPlaceChat(c, { currentChat, busy })) return false
    if (projectIds && c.place && projectIds.has(c.place)) return true
    if (connectedPlaceIds && (!c.place || !connectedPlaceIds.has(c.place))) return true
    return false
}

export function sliceChatGroup(chats, { expanded = false, activeChat = null, limit = CHAT_GROUP_PREVIEW_LIMIT, filtering = false } = {}) {
    const list = Array.isArray(chats) ? chats : []
    if (filtering || expanded || list.length <= limit) {
        return { shown: list, hiddenCount: 0, canCollapse: !filtering && expanded && list.length > limit }
    }
    const head = list.slice(0, limit)
    const tail = list.slice(limit)
    const activeInTail = activeChat ? tail.find((c) => c.chat === activeChat) : null
    const shown = activeInTail ? [...head, activeInTail] : head
    return { shown, hiddenCount: list.length - shown.length, canCollapse: false }
}
export const sliceProjectChats = sliceChatGroup

function groupMoreHtml(kind, id, { hiddenCount, canCollapse }, extraCls = '') {
    const cls = extraCls ? `pg-group-more ${extraCls}` : 'pg-group-more'
    if (hiddenCount > 0) {
        return `<button type="button" class="${cls}" data-act="group-more" data-group="${kind}" data-arg="${esc(id)}">${tt('展开显示', 'Show more')}</button>`
    }
    if (canCollapse) {
        return `<button type="button" class="${cls}" data-act="group-more" data-group="${kind}" data-arg="${esc(id)}">${tt('收起显示', 'Show less')}</button>`
    }
    return ''
}

export function pruneNavHistory(history, index, removedChat) {
    const out = []
    let nextIndex = -1
    for (let i = 0; i < history.length; i++) {
        const id = history[i]
        if (id === removedChat) {
            if (i <= index && nextIndex >= 0) nextIndex = out.length - 1
            continue
        }
        if (out.length && out[out.length - 1] === id) {
            if (i <= index) nextIndex = out.length - 1
            continue
        }
        out.push(id)
        if (i <= index) nextIndex = out.length - 1
    }
    if (out.length && nextIndex < 0) nextIndex = 0
    return { history: out, index: nextIndex }
}

// Reorder `draggedId` relative to `targetId` ('before' | 'after') within `visibleIds`,
// then merge back into `allProjectIds` so filtered/hidden projects keep their original slots.
// Returns null when the move is a no-op or invalid.
export function reorderProjectIds(allProjectIds, visibleIds, draggedId, targetId, position = 'before') {
    const all = Array.isArray(allProjectIds) ? [...allProjectIds] : []
    const visible = Array.isArray(visibleIds) ? [...visibleIds] : []
    if (!draggedId || !targetId || draggedId === targetId) return null
    const fromIdx = visible.indexOf(draggedId)
    const toIdx = visible.indexOf(targetId)
    if (fromIdx < 0 || toIdx < 0) return null
    const nextVisible = [...visible]
    nextVisible.splice(fromIdx, 1)
    let insertAt = nextVisible.indexOf(targetId)
    if (position === 'after') insertAt += 1
    nextVisible.splice(insertAt, 0, draggedId)
    if (nextVisible.every((id, i) => id === visible[i])) return null
    const visibleSet = new Set(visible)
    let cursor = 0
    const merged = all.map((id) => (visibleSet.has(id) ? nextVisible[cursor++] : id))
    for (const id of nextVisible.slice(cursor)) {
        if (!merged.includes(id)) merged.push(id)
    }
    return merged
}

export function moveProjectByDelta(allProjectIds, visibleIds, projectId, delta) {
    const visible = Array.isArray(visibleIds) ? visibleIds : []
    const idx = visible.indexOf(projectId)
    if (idx < 0 || !delta) return null
    const targetIdx = idx + delta
    if (targetIdx < 0 || targetIdx >= visible.length) return null
    return reorderProjectIds(allProjectIds, visible, projectId, visible[targetIdx], delta < 0 ? 'before' : 'after')
}

export function applyPlacesOrder(allPlaces, orderedProjectIds) {
    const places = Array.isArray(allPlaces) ? allPlaces : []
    const order = Array.isArray(orderedProjectIds) ? orderedProjectIds : []
    const projectRows = places.filter((p) => p && PROJECT_KINDS.has(p.kind))
    const byId = new Map(projectRows.map((p) => [p.id, p]))
    const ordered = []
    const seen = new Set()
    for (const pid of order) {
        if (byId.has(pid) && !seen.has(pid)) {
            seen.add(pid)
            ordered.push(byId.get(pid))
        }
    }
    for (const p of projectRows) {
        if (!seen.has(p.id)) ordered.push(p)
    }
    let idx = 0
    return places.map((p) => (p && PROJECT_KINDS.has(p.kind) ? ordered[idx++] : p))
}
export function expandProject(id) {
    expandGroup('project', id)
}
export function expandParent(id) {
    expandGroup('sub', id)
}

export const title = (c) => (c.kind === 'main' ? tt('主对话', 'Main') : c.title || c.chat)

export function backgroundTaskLabel(kind) {
    if (kind === 'dream') return tt('整理中', 'Consolidating')
    if (kind === 'review') return tt('学习中', 'Learning')
    return tt('后台运行中', 'Background')
}

export function backgroundSummary(bg) {
    if (!bg || !bg.busy) return null
    const tasks = Array.isArray(bg.tasks) ? bg.tasks : []
    const stopping = Boolean(bg.stopping)
    if (stopping) {
        return { kind: 'stopping', label: tt('正在停止…', 'Stopping…'), stopping: true, count: tasks.length, tasks }
    }
    if (tasks.some((t) => t && t.kind === 'dream')) {
        return { kind: 'dream', label: tt('整理中', 'Consolidating'), stopping: false, count: tasks.length, tasks }
    }
    if (tasks.some((t) => t && t.kind === 'review')) {
        return { kind: 'review', label: tt('学习中', 'Learning'), stopping: false, count: tasks.length, tasks }
    }
    return { kind: 'other', label: tt('后台运行中', 'Background'), stopping: false, count: tasks.length, tasks }
}

export function formatBackgroundElapsed(started, nowSec = Date.now() / 1000) {
    if (!started || !Number.isFinite(Number(started))) return ''
    const secs = Math.max(0, Math.floor(nowSec - Number(started)))
    if (secs < 60) return `${secs}s`
    const mins = Math.floor(secs / 60)
    if (mins < 60) return `${mins}m ${secs % 60}s`
    const hrs = Math.floor(mins / 60)
    return `${hrs}h ${mins % 60}m`
}

export function renderBackgroundPillHtml(bg, { expanded = false } = {}) {
    const summary = backgroundSummary(bg)
    if (!summary) return ''
    return `<button type="button" class="pg-bg-pill${summary.stopping ? ' is-stopping' : ''}" data-act="bg-popover" aria-haspopup="dialog" aria-expanded="${expanded ? 'true' : 'false'}">`
        + `<span class="pg-bg-dot" aria-hidden="true"></span>`
        + `<span class="pg-bg-lbl">${esc(summary.label)}</span>`
        + (summary.count > 1 ? `<span class="pg-bg-cnt">${summary.count}</span>` : '')
        + `</button>`
}

export function renderBackgroundPopoverHtml(app, bg, { nowSec = Date.now() / 1000 } = {}) {
    const summary = backgroundSummary(bg)
    if (!summary) return ''
    const rows = summary.tasks.length
        ? summary.tasks.map((t) => {
            const chatTitle = t && t.target_chat ? title(rowOf(app, t.target_chat)) : ''
            const age = formatBackgroundElapsed(t && t.started, nowSec)
            return `<div class="pg-bg-row">`
                + `<span class="pg-bg-kind">${esc(backgroundTaskLabel(t && t.kind))}</span>`
                + (chatTitle ? `<span class="pg-bg-chat" title="${esc(chatTitle)}">${esc(chatTitle)}</span>` : '')
                + (age ? `<span class="pg-bg-age">${esc(age)}</span>` : '')
                + `</div>`
        }).join('')
        : `<div class="pg-bg-row"><span class="pg-bg-kind">${esc(summary.label)}</span></div>`
    const stopLabel = summary.stopping ? tt('正在停止…', 'Stopping…') : tt('停止', 'Stop')
    return `<div class="pg-bg-list">${rows}</div>`
        + `<div class="pg-bg-pop-foot"><button type="button" class="pg-bg-stop" data-act="bg-stop"${summary.stopping ? ' disabled' : ''}>${esc(stopLabel)}</button></div>`
}

export function closeBgPopover(refocus = false) {
    if (!openBgPop) return false
    const { node, anchor, off } = openBgPop
    openBgPop = null
    if (off) off()
    if (node && typeof node.remove === 'function') node.remove()
    if (anchor && typeof anchor.setAttribute === 'function') anchor.setAttribute('aria-expanded', 'false')
    if (refocus && anchor && typeof document !== 'undefined' && document.contains?.(anchor)) anchor.focus?.()
    return true
}

function positionBgPopover(node, anchor) {
    if (!node || !anchor || typeof anchor.getBoundingClientRect !== 'function') return
    const r = anchor.getBoundingClientRect()
    const w = node.offsetWidth || 240
    const h = node.offsetHeight || 96
    const vw = typeof innerWidth === 'number' ? innerWidth : 1280
    const vh = typeof innerHeight === 'number' ? innerHeight : 800
    const left = Math.max(6, Math.min(vw - w - 6, r.left))
    node.style.left = `${Math.round(left)}px`
    if (r.top - 6 - h >= 6) {
        node.style.bottom = `${Math.round(vh - r.top + 6)}px`
        node.style.top = ''
    } else {
        node.style.top = `${Math.round(r.bottom + 6)}px`
        node.style.bottom = ''
    }
}

export function openBgPopover(app, anchor) {
    const bg = app && app.life ? app.life.background : null
    if (!backgroundSummary(bg)) { closeBgPopover(); return null }
    if (openBgPop && openBgPop.anchor === anchor) { closeBgPopover(true); return null }
    closeBgPopover()
    const node = document.createElement('div')
    node.className = 'pg-bg-pop'
    node.setAttribute('role', 'dialog')
    node.setAttribute('aria-label', tt('后台任务', 'Background tasks'))
    node.innerHTML = renderBackgroundPopoverHtml(app, bg)
    ;(overlayHost() || document.body).append(node)
    if (anchor && typeof anchor.setAttribute === 'function') anchor.setAttribute('aria-expanded', 'true')
    positionBgPopover(node, anchor)
    const onDown = (e) => {
        if (node.contains(e.target) || (anchor && anchor.contains?.(e.target))) return
        closeBgPopover()
    }
    const onKey = (e) => {
        if (e.key === 'Escape') { e.preventDefault(); closeBgPopover(true) }
    }
    const onResize = () => positionBgPopover(node, anchor)
    document.addEventListener('mousedown', onDown, true)
    document.addEventListener('keydown', onKey, true)
    window.addEventListener('resize', onResize)
    openBgPop = {
        node,
        anchor,
        app,
        off: () => {
            document.removeEventListener('mousedown', onDown, true)
            document.removeEventListener('keydown', onKey, true)
            window.removeEventListener('resize', onResize)
        },
    }
    return node
}

export async function stopBackgroundFromUi(app) {
    if (!app || !app.identity || !app.identity.id) return { ok: false }
    const r = await agent.stopBackground(app.identity.id, false)
    if (!r || !r.ok) {
        if (r) said(r)
        return r || { ok: false }
    }
    if (app.life && app.life.background && app.life.background.busy) {
        app.life.background = { ...app.life.background, stopping: true }
    }
    drawFoot(app)
    if (typeof app.kick === 'function') app.kick()
    if (typeof app.refreshList === 'function') app.refreshList()
    return r
}

export function drawFoot(app) {
    const bgEl = $('.pg-bg')
    const bg = app && app.life ? app.life.background : null
    if (bgEl) {
        const summary = backgroundSummary(bg)
        if (!summary) {
            if (!bgEl.hidden) bgEl.hidden = true
            if (bgEl._html) { bgEl._html = ''; bgEl.innerHTML = '' }
            closeBgPopover()
        } else {
            const html = renderBackgroundPillHtml(bg, { expanded: !!openBgPop })
            if (bgEl.hidden) bgEl.hidden = false
            if (bgEl._html !== html) { bgEl._html = html; bgEl.innerHTML = html }
            if (openBgPop && openBgPop.node) {
                const nextPop = renderBackgroundPopoverHtml(app, bg)
                if (openBgPop.node._html !== nextPop) {
                    openBgPop.node._html = nextPop
                    openBgPop.node.innerHTML = nextPop
                    const anchor = bgEl.querySelector('.pg-bg-pill')
                    if (anchor) {
                        openBgPop.anchor = anchor
                        positionBgPopover(openBgPop.node, anchor)
                    }
                }
            }
        }
    }
    const me = app && app.identity
    if (!me) return
    const avEl = $('.pg-me .pg-avatar')
    if (avEl) {
        const nextAv = renderAvatarHtml(me, { size: 26 })
        if (avEl._html !== nextAv) { avEl._html = nextAv; avEl.innerHTML = nextAv }
    }
    const bEl = $('.pg-me b'), sEl = $('.pg-me small')
    if (bEl) bEl.textContent = me.name || me.id || ''
    if (sEl) sEl.textContent = me.name && me.name !== me.id ? me.id : ''
}

export function frameHtml() {
    return `<aside class="pg-side" aria-label="${tt('导航', 'Navigation')}">
  <div class="pg-top">
    ${ic('sidebar', tt('收起左栏', 'Hide sidebar'), { act: 'side-toggle', keys: keys.keysOf('sidebar') })}
    ${ic('arrowLeft', tt('上一个对话', 'Back'), { act: 'nav-back', keys: keys.keysOf('nav-back'), cls: 'nav-back', attrs: 'disabled' })}
    ${ic('arrowRight', tt('下一个对话', 'Forward'), { act: 'nav-forward', keys: keys.keysOf('nav-forward'), cls: 'nav-fwd', attrs: 'disabled' })}
    <span class="grow"></span>
    ${ic('inbox', tt('收件箱', 'Inbox'), { act: 'inbox-toggle', keys: keys.keysOf('inbox'), cls: 'inbox-btn', attrs: 'aria-pressed="false"' })}
    ${ic('search', tt('搜索对话', 'Search chats'), { act: 'chats-search', keys: keys.keysOf('search-chats'), cls: 'search-btn', attrs: 'aria-pressed="false"' })}
  </div>
  <div class="pg-nav">
    <button type="button" class="pg-new primary-nav" data-act="chat-new" data-tip="${tt('新对话', 'New Conversation')}" data-keys="${keys.keysOf('new-chat')}">${icon('plus', 15)}<span>${tt('新对话', 'New Conversation')}</span></button>
    <button type="button" class="pg-new cal" data-act="calendar">${icon('calendar', 15)}<span>${tt('日历', 'Calendar')}</span></button>
    <button type="button" class="pg-new commons" data-act="commons">${icon('chat', 15)}<span>${tt('公共空间', 'Commons')}</span></button>
    <button type="button" class="pg-new cust" data-act="tree">${icon('branch', 15)}<span>${tt('行为树', 'Behavior Tree')}</span></button>
  </div>
  <input class="pg-find${q ? ' on' : ''}" type="search" value="${esc(q)}" placeholder="${tt('搜索标题和内容', 'Search titles and messages')}" aria-label="${tt('搜索对话', 'Search chats')}">
  <nav class="pg-list" aria-label="${tt('项目与对话', 'Projects and conversations')}">${loading()}</nav>
  <div class="pg-foot"><div class="pg-bg" hidden></div><div class="pg-upd" hidden></div><button type="button" class="set" data-act="settings" data-tip="${tt('设置', 'Settings')}" data-keys="${keys.keysOf('settings')}">${icon('settings', 15)}<span>${tt('设置', 'Settings')}</span></button>
    <button type="button" class="pg-me" data-act="identity-menu" aria-label="${tt('切换身份', 'Switch identity')}"><div class="pg-avatar"></div><div><b></b><small></small></div></button></div>
</aside>`
}

const filtering = () => !!q || archived
// What the list asks the host for besides the chats themselves: the search or the archived ones.
export const query = () => (filtering() ? { q, archived } : null)
export function results(app, answer) {
    found = answer ? answer.chats || [] : found
    draw(app)
}
// A chat the list knows though it is not among the open ones (an archived chat that is open).
export const known = (chat) => (found || []).find((c) => c.chat === chat) || null
const rowOf = (app, chat) => app.chats.find((c) => c.chat === chat) || known(chat) || { chat, kind: 'new', title: chat }

export function mount(app) {
    const field = $('.pg-find'), list = $('.pg-list')
    field.oninput = () => {
        q = field.value.trim()
        found = filtering() ? null : found
        clearTimeout(searching)
        searching = setTimeout(() => app.refreshList(), SEARCH_MS)
        draw(app)
    }
    // the keyboard in the list: arrows move, F2 renames, Delete deletes, Shift+F10 opens menu,
    // Alt+ArrowUp/Down reorders projects when a project header is focused.
    list.addEventListener('keydown', (e) => {
        const projHead = e.target.closest('.pg-proj-head')
        if (projHead && e.altKey && !e.ctrlKey && !e.metaKey && (e.key === 'ArrowUp' || e.key === 'ArrowDown')) {
            const proj = projHead.closest('.pg-proj')
            const pid = proj && proj.dataset.project
            if (pid) {
                e.preventDefault()
                reorderProjectStep(app, pid, e.key === 'ArrowUp' ? -1 : 1, { refocus: true })
                return
            }
        }
        const row = e.target.closest('.pg-row')
        if (!row || e.isComposing || e.ctrlKey || e.metaKey || e.altKey) return
        const chat = row.dataset.chat, rows = $$('.pg-row', list)
        if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
            e.preventDefault()
            const next = rows[rows.indexOf(row) + (e.key === 'ArrowDown' ? 1 : -1)]
            if (next) next.querySelector('.pg-chat').focus()
        } else if (e.key === 'F2') { e.preventDefault(); rename(app, chat) }
        else if (e.key === 'Delete') { e.preventDefault(); remove(app, chat) }
        else if ((e.key === 'F10' && e.shiftKey) || e.key === 'ContextMenu') { e.preventDefault(); chatMenu(app, chat, row.querySelector('.more')) }
    })
    mountProjectDrag(list, app)
    list.addEventListener('contextmenu', (e) => {
        const projHead = e.target.closest('.pg-proj-head')
        if (projHead) {
            const proj = projHead.closest('.pg-proj')
            if (proj && proj.dataset.project) {
                e.preventDefault()
                projectMenu(app, proj.dataset.project, projHead.querySelector('[data-act="project-menu"]'), { x: e.clientX, y: e.clientY })
                return
            }
        }
        const row = e.target.closest('.pg-row')
        if (!row) return
        e.preventDefault()
        chatMenu(app, row.dataset.chat, row.querySelector('.more'), { x: e.clientX, y: e.clientY })
    })
}
export function actions(app) {
    on('inbox-toggle', () => toggleInbox(app))
    on('inbox-menu', (n) => inboxMenu(app, n))
    on('inbox-filter-reset', () => { inboxFilter = 'all'; draw(app) })
    on('chats-search', () => toggleSearch(app))
    on('chats-archived', () => { archived = !archived; found = filtering() ? null : found; draw(app); return app.refreshList() })
    on('chats-filter', (n) => filterMenu(app, n))
    on('chats-filter-reset', () => { archived = false; prefs.set('side.view', { ...DEFAULT_VIEW }); found = filtering() ? null : found; draw(app); return app.refreshList() })
    on('chat-menu', (n) => chatMenu(app, n.dataset.arg, n))
    on('chats-retry', async () => {
        const why = failed.get('/api/agent/chats')
        if (why && why.code === 'no_life') {
            await agent.recover(app.identity?.id, false)
        }
        await app.refreshList()
    })
    on('chats-diagnose', async () => {
        const r = await agent.recover(app.identity?.id, true)
        if (r.ok && r.data?.recovered) {
            failed.delete('/api/agent/chats')
            await app.refreshList()
            if (typeof app.refreshLife === 'function') await app.refreshLife()
            toast(tt('服务已恢复', 'Service recovered'))
            return
        }
        const cur = failed.get('/api/agent/chats')
        const diag = (r.data && r.data.diagnosis) || (!r.ok && r.error) || ''
        if (cur && diag) {
            failed.set('/api/agent/chats', { ...cur, fix: diag })
        }
        draw(app)
    })
    on('project-toggle', (n) => { toggleGroupClosed('project', n.dataset.arg); draw(app) })
    on('parent-toggle', (n) => { toggleGroupClosed('sub', n.dataset.arg); draw(app) })
    on('group-more', (n) => { toggleGroupExpanded(n.dataset.group, n.dataset.arg); draw(app) })
    on('project-menu', (n) => projectMenu(app, n.dataset.arg, n))
    on('bg-popover', (n) => openBgPopover(app, n))
    on('bg-stop', () => stopBackgroundFromUi(app))
}

const activeChatOf = (app) => (app.view === 'chat' && !app.section ? app.chat : null)

async function markAllRead(app, items) {
    for (const c of items) { c.unread = 0; c.last_error = null }
    draw(app)
    await Promise.all(items.map((c) => agent.opened(app.identity.id, c.chat)))
    await app.refreshList()
    toast(tt('已全部标为已读', 'Marked all as read'))
}

function filterMenu(app, anchor) {
    const v = viewPrefs()
    const pick = (patch) => () => { setViewPref(patch); draw(app) }
    const unread = markableReadChats(app.chats, activeChatOf(app))
    menu(anchor, [
        { head: tt('分组方式', 'Group By') },
        { label: tt('按项目分组', 'Project'), checked: v.groupBy === 'project', run: pick({ groupBy: 'project' }) },
        { label: tt('全部平铺', 'Flat list'), checked: v.groupBy === 'none', run: pick({ groupBy: 'none' }) },
        { head: tt('对话排序', 'Sort Conversations') },
        { label: tt('最近更新', 'Last Updated'), checked: v.sortChats === 'updated', run: pick({ sortChats: 'updated' }) },
        { label: tt('创建时间', 'Created'), checked: v.sortChats === 'created', run: pick({ sortChats: 'created' }) },
        { label: tt('标题名称', 'Title'), checked: v.sortChats === 'title', run: pick({ sortChats: 'title' }) },
        { head: tt('项目排序', 'Sort Projects') },
        { label: tt('默认顺序', 'Custom Order'), checked: v.sortProjects === 'custom', run: pick({ sortProjects: 'custom' }) },
        { label: tt('最近活跃', 'Last Updated'), checked: v.sortProjects === 'updated', run: pick({ sortProjects: 'updated' }) },
        { label: tt('名称排序', 'Name'), checked: v.sortProjects === 'name', run: pick({ sortProjects: 'name' }) },
        { head: tt('筛选', 'Filter') },
        { label: tt('全部对话', 'All'), checked: v.filter === 'all', run: pick({ filter: 'all' }) },
        { label: tt('待批准', 'Needs approval'), checked: v.filter === 'approval', run: pick({ filter: 'approval' }) },
        { label: tt('仅未读', 'Unread'), checked: v.filter === 'unread', run: pick({ filter: 'unread' }) },
        { label: tt('进行中', 'Running'), checked: v.filter === 'busy', run: pick({ filter: 'busy' }) },
        { label: tt('仅置顶', 'Pinned'), checked: v.filter === 'pinned', run: pick({ filter: 'pinned' }) },
        '-',
        { label: tt('仅看已归档', 'Archived Only'), checked: archived, run: () => { archived = !archived; found = filtering() ? null : found; draw(app); app.refreshList() } },
        ...(hasCustomView() ? [{ label: tt('重置筛选与排序', 'Reset filters'), icon: 'retry', run: () => { archived = false; prefs.set('side.view', { ...DEFAULT_VIEW }); found = filtering() ? null : found; draw(app); app.refreshList() } }] : []),
        '-',
        { label: unread.length ? tt(`全部标为已读 (${unread.length})`, `Mark All as Read (${unread.length})`) : tt('全部标为已读', 'Mark All as Read'), icon: 'check', disabled: !unread.length, run: () => markAllRead(app, unread) },
    ], { align: 'end', label: tt('筛选与排序', 'Filter & Sort') })
}

function inboxMenu(app, anchor) {
    const unread = markableReadChats(app.chats, activeChatOf(app))
    menu(anchor, [
        { head: tt('筛选', 'Filter') },
        { label: tt('全部优先事项', 'All priority'), checked: inboxFilter === 'all', run: () => { inboxFilter = 'all'; draw(app) } },
        { label: tt('仅待批准', 'Approvals only'), checked: inboxFilter === 'approval', run: () => { inboxFilter = 'approval'; draw(app) } },
        { label: tt('仅未读', 'Unread only'), checked: inboxFilter === 'unread', run: () => { inboxFilter = 'unread'; draw(app) } },
        '-',
        { label: unread.length ? tt(`全部标为已读 (${unread.length})`, `Mark All as Read (${unread.length})`) : tt('全部标为已读', 'Mark All as Read'), icon: 'check', disabled: !unread.length, run: () => markAllRead(app, unread) },
        '-',
        { label: tt('返回项目列表', 'Back to projects'), icon: 'folder', run: () => closeInbox(app) },
    ], { align: 'end', label: tt('收件箱选项', 'Inbox options') })
}

function compactAge(seconds) {
    if (!seconds) return ''
    const diff = Math.max(0, Math.floor(Date.now() / 1000 - seconds))
    if (diff < 60) return tt('刚刚', 'now')
    if (diff < 3600) return `${Math.floor(diff / 60)}m`
    if (diff < 86400) return `${Math.floor(diff / 3600)}h`
    if (diff < 86400 * 7) return `${Math.floor(diff / 86400)}d`
    return when(seconds)
}

function rowHtml(app, c, busy, extraCls = '', { children = null, filtering = false } = {}) {
    const pendingForChat = (app.approvals || []).filter((a) => (a.chat || 'main') === c.chat).length
    const approvalCount = Math.max(pendingForChat, Number(c.approval_count || 0))
    const isApproval = approvalCount > 0 || c.waiting === 'approval'
    const waiting = isApproval
        ? (approvalCount > 1 ? tt(`待批准 ${approvalCount}`, `approval ${approvalCount}`) : tt('待批准', 'approval'))
        : c.needs_plan_approval
            ? tt('待确认', 'plan')
            : c.waiting === 'desktop'
                ? tt('等待桌面', 'desktop')
                : ''
    const shown = app.view === 'chat' && !app.section && c.chat === app.chat
    const name = title(c)
    const isBusy = !!(c.busy || busy.has(c.chat))
    const isUnread = !!(c.unread && !shown)
    const tag = c.isolation === 'worktree'
        ? `<span class="wt-tag" data-tip="${esc(c.branch || 'worktree')}">${icon('branch', 11)}</span>`
        : c.kind === 'place'
            ? `<span class="wt-tag" data-tip="${tt('自主运行', 'Autonomous')}">${icon('bolt', 11)}</span>`
            : ''
    const childList = Array.isArray(children) ? children : []
    const isCollapsed = childList.length > 0 && isGroupClosed('sub', c.chat)
    const childWait = isCollapsed && childList.some((ch) => (
        ch.waiting === 'approval' || Number(ch.approval_count || 0) > 0 || ch.needs_plan_approval
    ))
    const childBusy = isCollapsed && childList.some((ch) => ch.busy || busy.has(ch.chat))
    const childActive = isCollapsed && childList.some((ch) => ch.chat === app.chat)
    const childUnread = isCollapsed && childList.some((ch) => ch.unread && ch.chat !== app.chat)
    const cueCls = childWait ? ' has-wait' : childBusy ? ' has-busy' : childActive ? ' has-active' : childUnread ? ' has-unread' : ''
    const subTip = isCollapsed
        ? tt(`展开 ${childList.length} 个子对话`, `Expand ${childList.length} sub-chat${childList.length === 1 ? '' : 's'}`)
        : tt(`折叠 ${childList.length} 个子对话`, `Collapse ${childList.length} sub-chat${childList.length === 1 ? '' : 's'}`)
    const subToggle = childList.length > 0
        ? `<button type="button" class="sub-tog${isCollapsed ? ' is-closed' : ''}${cueCls}" data-act="parent-toggle" data-arg="${esc(c.chat)}" aria-expanded="${!isCollapsed}" aria-label="${esc(subTip)}" data-tip="${esc(subTip)}">${icon(isCollapsed ? 'right' : 'down', 10)}<span>${childList.length}</span></button>`
        : ''
    const moreBtn = c.kind === 'main' ? '' : ic('more', tt(`“${name}”的菜单`, `Menu of "${name}"`), { act: 'chat-menu', cls: 'more', attrs: `data-arg="${esc(c.chat)}"` })
    const rowControls = childList.length > 0
        ? `<span class="pg-row-end">${moreBtn}${subToggle}</span>`
        : moreBtn
    const rightMeta = waiting
        ? `<span class="chat-meta is-wait">${esc(waiting)}</span>`
        : isBusy
            ? `<span class="chat-meta is-busy" aria-label="${tt('运行中', 'Running')}">⠿</span>`
            : isUnread
                ? `<span class="chat-meta"><span class="dot"></span></span>`
                : `<span class="chat-meta">${esc(compactAge(c.updated))}</span>`
    const matchLine = q && c.match && c.match !== name ? `<small class="chat-match">${esc(c.match)}</small>` : ''
    const selfRow = `<div class="pg-row${shown ? ' on' : ''}${extraCls ? ' ' + extraCls : ''}${childList.length ? ' has-subs' : ''}" data-chat="${esc(c.chat)}">`
        + `<button type="button" class="pg-chat${shown ? ' on' : ''}${isUnread ? ' unread' : ''}${isBusy ? ' busy' : ''}${waiting ? ' waiting' : ''}${c.kind === 'earlier' ? ' earlier' : ''}${matchLine ? ' has-match' : ''}" data-act="chat-open" data-arg="${esc(c.chat)}"${shown ? ' aria-current="page"' : ''}>`
        + `<span class="chat-line">${c.pinned ? `<span class="pin-ic">${icon('pin', 11)}</span>` : ''}${tag}<span class="chat-name">${esc(name)}</span>${rightMeta}</span>${matchLine}</button>`
        + rowControls + `</div>`
    if (!childList.length || isCollapsed) return selfRow
    const childCls = extraCls.includes('in-proj') ? 'in-proj is-sub' : 'is-sub'
    const subSlice = sliceChatGroup(childList, {
        expanded: isGroupExpanded('sub', c.chat),
        activeChat: activeChatOf(app),
        filtering,
    })
    const subMoreBtn = groupMoreHtml('sub', c.chat, subSlice, 'pg-sub-more')
    return selfRow + `<div class="pg-sublist" data-parent="${esc(c.chat)}">${subSlice.shown.map((ch) => rowHtml(app, ch, busy, childCls)).join('')}${subMoreBtn}</div>`
}

async function commitProjectReorder(app, nextOrder, { refocusId = null } = {}) {
    if (!nextOrder || !nextOrder.length) return false
    const v = viewPrefs()
    if (v.sortProjects !== 'custom') setViewPref({ sortProjects: 'custom' })
    if (app.life && Array.isArray(app.life.places)) {
        app.life.places = applyPlacesOrder(app.life.places, nextOrder)
    }
    draw(app)
    if (refocusId) {
        const list = $('.pg-list')
        const btn = list && list.querySelector(`.pg-proj[data-project="${refocusId}"] .proj-tog`)
        if (btn && typeof btn.focus === 'function') btn.focus()
    }
    const r = await agent.places(app.identity.id, { action: 'reorder', order: nextOrder })
    if (!r.ok) {
        said(r)
        await app.refreshList()
        return false
    }
    if (r.data && Array.isArray(r.data.places) && app.life) {
        app.life.places = r.data.places
        draw(app)
    }
    return true
}

function currentAllProjectIds(app) {
    const raw = (app.life && app.life.places) || []
    return raw.filter((p) => p && PROJECT_KINDS.has(p.kind)).map((p) => p.id)
}

function reorderProjectStep(app, placeId, delta, { refocus = false } = {}) {
    const visible = lastVisibleProjectIds.length ? lastVisibleProjectIds : currentAllProjectIds(app)
    const allIds = viewPrefs().sortProjects === 'custom' ? currentAllProjectIds(app) : visible
    const nextOrder = moveProjectByDelta(allIds, visible, placeId, delta)
    if (!nextOrder) return
    commitProjectReorder(app, nextOrder, { refocusId: refocus ? placeId : null })
}

function canReorderProjects(list) {
    if (filtering() || inboxOpen) return false
    if (viewPrefs().groupBy !== 'project') return false
    return $$('.pg-proj[data-project]', list).length > 1
}

function mountProjectDrag(list, app) {
    // Capture-phase click suppressor so releasing a drag never toggles project collapse.
    list.addEventListener('click', (e) => {
        if (!suppressNextClick) return
        suppressNextClick = false
        e.preventDefault()
        e.stopPropagation()
    }, true)

    list.addEventListener('pointerdown', (e) => {
        if (e.button !== 0 || e.ctrlKey || e.metaKey || e.altKey || e.shiftKey) return
        if (e.target.closest('.proj-acts')) return
        const head = e.target.closest('.pg-proj-head')
        if (!head) return
        const sourceEl = head.closest('.pg-proj[data-project]')
        if (!sourceEl || !canReorderProjects(list)) return
        const draggedId = sourceEl.dataset.project
        if (!draggedId) return

        const headRect = head.getBoundingClientRect()
        const state = {
            pointerId: e.pointerId,
            draggedId,
            sourceEl,
            head,
            startX: e.clientX,
            startY: e.clientY,
            offsetY: e.clientY - headRect.top,
            left: headRect.left,
            width: headRect.width,
            active: false,
            ghost: null,
            dropLine: null,
            dropTargetId: null,
            dropPos: null,
            lastClientX: e.clientX,
            lastClientY: e.clientY,
            rafScroll: 0,
        }

        const positionGhost = () => {
            if (!state.ghost) return
            const x = Math.max(8, Math.min(state.lastClientX + 14, window.innerWidth - 220))
            const y = Math.max(8, Math.min(state.lastClientY + 14, window.innerHeight - 36))
            state.ghost.style.left = `${Math.round(x)}px`
            state.ghost.style.top = `${Math.round(y)}px`
        }

        const updateDropTarget = (clientY) => {
            const items = $$('.pg-proj[data-project]', list)
            if (items.length < 2) return
            let targetEl = null
            let pos = 'before'
            for (let i = 0; i < items.length; i++) {
                const r = items[i].getBoundingClientRect()
                const mid = r.top + r.height / 2
                if (clientY < mid) {
                    targetEl = items[i]
                    pos = 'before'
                    break
                }
            }
            if (!targetEl) {
                targetEl = items[items.length - 1]
                pos = 'after'
            }
            const visible = items.map((el) => el.dataset.project)
            const targetId = targetEl.dataset.project
            const allIds = viewPrefs().sortProjects === 'custom' ? currentAllProjectIds(app) : visible
            const preview = reorderProjectIds(allIds, visible, draggedId, targetId, pos)
            if (!preview) {
                state.dropTargetId = null
                state.dropPos = null
                if (state.dropLine) state.dropLine.hidden = true
                return
            }
            state.dropTargetId = targetId
            state.dropPos = pos
            if (state.dropLine) {
                const listRect = list.getBoundingClientRect()
                const tr = targetEl.getBoundingClientRect()
                const y = (pos === 'before' ? tr.top : tr.bottom) - listRect.top + list.scrollTop
                state.dropLine.style.top = `${Math.max(0, Math.round(y))}px`
                state.dropLine.hidden = false
            }
        }

        const stepAutoScroll = () => {
            if (!state.active) { state.rafScroll = 0; return }
            const lr = list.getBoundingClientRect()
            const edge = 32
            let delta = 0
            if (state.lastClientY < lr.top + edge) delta = -Math.max(2, Math.round((lr.top + edge - state.lastClientY) / 3))
            else if (state.lastClientY > lr.bottom - edge) delta = Math.max(2, Math.round((state.lastClientY - (lr.bottom - edge)) / 3))
            if (delta !== 0) {
                list.scrollTop += delta
                updateDropTarget(state.lastClientY)
                state.rafScroll = requestAnimationFrame(stepAutoScroll)
            } else {
                state.rafScroll = 0
            }
        }

        const startDrag = () => {
            state.active = true
            activeDrag = state
            sourceEl.classList.add('is-dragging')
            document.body.classList.add('proj-dragging')
            const ghost = document.createElement('div')
            ghost.className = 'pg-proj-ghost'
            const tog = head.querySelector('.proj-tog')
            const labelEl = tog && tog.querySelector('span')
            const isSsh = !!(app.life && (app.life.places || []).find((p) => p.id === draggedId && p.kind === 'ssh'))
            ghost.innerHTML = `${icon(isSsh ? 'server' : 'folder', 13)}<span>${esc(labelEl ? labelEl.textContent : draggedId)}</span>`
            ;(overlayHost() || document.body).appendChild(ghost)
            state.ghost = ghost
            positionGhost()

            const dropLine = document.createElement('div')
            dropLine.className = 'pg-proj-drop-line'
            dropLine.hidden = true
            list.appendChild(dropLine)
            state.dropLine = dropLine
            updateDropTarget(state.lastClientY)
        }

        const cleanup = (commit) => {
            if (state.rafScroll) cancelAnimationFrame(state.rafScroll)
            window.removeEventListener('pointermove', onMove)
            window.removeEventListener('pointerup', onUp)
            window.removeEventListener('pointercancel', onCancel)
            window.removeEventListener('keydown', onKey, true)
            window.removeEventListener('blur', onCancel)
            const wasActive = state.active
            const targetId = state.dropTargetId
            const pos = state.dropPos
            state.active = false
            if (activeDrag === state) activeDrag = null
            sourceEl.classList.remove('is-dragging')
            document.body.classList.remove('proj-dragging')
            if (state.ghost) state.ghost.remove()
            if (state.dropLine) state.dropLine.remove()
            if (wasActive) {
                suppressNextClick = true
                setTimeout(() => { suppressNextClick = false }, 0)
            }
            const items = $$('.pg-proj[data-project]', list)
            const visible = items.map((el) => el.dataset.project)
            const allIds = viewPrefs().sortProjects === 'custom' ? currentAllProjectIds(app) : visible
            const nextOrder = (commit && wasActive && targetId && pos)
                ? reorderProjectIds(allIds, visible, draggedId, targetId, pos)
                : null
            if (nextOrder) {
                deferredDrawApp = null
                commitProjectReorder(app, nextOrder)
            } else if (deferredDrawApp) {
                const pending = deferredDrawApp
                deferredDrawApp = null
                draw(pending)
            }
        }

        const onMove = (ev) => {
            if (ev.pointerId !== state.pointerId) return
            state.lastClientX = ev.clientX
            state.lastClientY = ev.clientY
            if (!state.active) {
                if (Math.hypot(ev.clientX - state.startX, ev.clientY - state.startY) < DRAG_THRESHOLD) return
                startDrag()
            }
            ev.preventDefault()
            positionGhost()
            updateDropTarget(ev.clientY)
            if (!state.rafScroll) {
                const lr = list.getBoundingClientRect()
                if (ev.clientY < lr.top + 32 || ev.clientY > lr.bottom - 32) {
                    state.rafScroll = requestAnimationFrame(stepAutoScroll)
                }
            }
        }
        const onUp = (ev) => {
            if (ev.pointerId !== state.pointerId) return
            cleanup(true)
        }
        const onCancel = () => cleanup(false)
        const onKey = (ev) => {
            if (ev.key === 'Escape' && state.active) {
                ev.preventDefault()
                ev.stopPropagation()
                cleanup(false)
            }
        }

        window.addEventListener('pointermove', onMove)
        window.addEventListener('pointerup', onUp)
        window.addEventListener('pointercancel', onCancel)
        window.addEventListener('keydown', onKey, true)
        window.addEventListener('blur', onCancel)
    })
}

function projectMenu(app, placeId, anchor, point) {
    const p = (app.life.places || []).find((x) => x.id === placeId)
    if (!p) return
    const pathText = p.kind === 'ssh' ? `${p.target || p.host || ''}:${p.folder || '~'}` : (p.folder || '')
    const visible = lastVisibleProjectIds.length ? lastVisibleProjectIds : currentAllProjectIds(app)
    const idx = visible.indexOf(placeId)
    const canMove = !filtering() && !inboxOpen && viewPrefs().groupBy === 'project' && visible.length > 1 && idx >= 0
    menu(anchor, [
        { label: tt('在此项目新建对话', 'New conversation'), icon: 'plus', run: () => app.newProjectChat(placeId) },
        ...(p.git ? [{ label: tt('新建隔离分支对话 (Worktree)', 'New worktree conversation'), icon: 'branch', run: () => app.newProjectChat(placeId, 'worktree') }] : []),
        ...(pathText ? [{ label: tt('复制路径', 'Copy path'), icon: 'copy', run: () => copy(pathText, tt('路径已复制', 'Path copied')) }] : []),
        ...(p.kind === 'ssh' ? [{ label: tt('在此主机打开其他目录…', 'Open folder on this host…'), icon: 'folderPlus', run: () => app.openSshFolder && app.openSshFolder(p) }] : []),
        ...(canMove ? [
            '-',
            { label: tt('上移', 'Move up'), icon: 'up', keys: 'Alt+↑', disabled: idx === 0, run: () => reorderProjectStep(app, placeId, -1) },
            { label: tt('下移', 'Move down'), icon: 'down', keys: 'Alt+↓', disabled: idx === visible.length - 1, run: () => reorderProjectStep(app, placeId, 1) },
        ] : []),
        '-',
        { label: tt('从项目列表移除', 'Remove project'), icon: 'trash', danger: true, run: async () => {
            const r = await agent.places(app.identity.id, { action: 'disconnect', place: placeId })
            if (!r.ok) return said(r)
            await app.refreshList()
        } },
    ], { label: p.title || placeId, point })
}

export function draw(app) {
    const list = $('.pg-list'); if (!list) return
    const busy = new Set(app.life.busy || [])
    const allPlaces = app.life.places || []
    const connectedPlaceIds = new Set(allPlaces.map((p) => p.id))
    const rawProjects = allPlaces.filter((p) => p.kind === 'folder' || p.kind === 'ssh')
    const projectIds = new Set(rawProjects.map((p) => p.id))
    const activeChat = activeChatOf(app)
    const inboxModel = buildInboxModel({
        chats: app.chats,
        approvals: app.approvals,
        places: allPlaces,
        busy,
        currentChat: activeChat,
        filter: inboxFilter,
        isHidden: (c) => isEmptyDraftGhost(c, app.chat) || isHiddenPlaceShell(c, { projectIds, connectedPlaceIds, currentChat: app.chat, busy }),
    })
    let html
    if (filtering()) {
        const hdr = `<div class="pg-sec"><span>${archived ? tt('已归档', 'Archived') : tt('搜索结果', 'Search results')}</span><button type="button" class="sec-txt" data-act="chats-archived" aria-pressed="${archived}">${archived ? tt('返回', 'Back') : tt('已归档', 'Archived')}</button></div>`
        html = hdr + (found === null ? loading(tt('搜索中…', 'Searching…'))
            : found.length ? found.map((c) => rowHtml(app, c, busy)).join('')
                : q ? empty(tt(`没有对话匹配“${q}”`, `No matches for "${q}"`), '')
                    : empty(tt('没有已归档的对话', 'No archived conversations'), ''))
    } else if (!app.chats.length) {
        const why = failed.get('/api/agent/chats')
        const more = why && why.code === 'no_life'
            ? `<button type="button" class="b" data-act="chats-diagnose">${esc(tt('自动诊断修复', 'Diagnose & fix'))}</button>`
            : ''
        html = why ? problem(why, { title: tt('无法加载对话列表', 'Could not load conversations'), retry: 'chats-retry', more }) : loading()
    } else if (inboxOpen) {
        html = renderInboxHtml(inboxModel, {
            currentChat: app.chat,
            view: app.view,
            section: app.section,
            filter: inboxFilter,
            titleOf: title,
        })
    } else {
        const v = viewPrefs()
        const approvalChatIds = new Set((app.approvals || []).map((a) => a.chat || 'main'))
        const matchesFilter = (c) => {
            if (v.filter === 'approval') return !!(c.waiting === 'approval' || Number(c.approval_count || 0) > 0 || approvalChatIds.has(c.chat) || c.needs_plan_approval)
            if (v.filter === 'unread') return !!((c.unread || c.last_error) && c.chat !== activeChat)
            if (v.filter === 'busy') return !!(c.busy || busy.has(c.chat))
            if (v.filter === 'pinned') return !!c.pinned
            return true
        }
        const sortChatsList = (arr) => [...arr].sort((a, b) => {
            if (v.sortChats === 'title') return title(a).localeCompare(title(b))
            if (v.sortChats === 'created') return (b.created || b.updated || 0) - (a.created || a.updated || 0)
            return (b.updated || 0) - (a.updated || 0)
        })
        const mainRows = app.chats.filter((c) => c.kind === 'main')
        const visibleNonMain = app.chats
            .filter((c) => c.kind !== 'main' && !isEmptyDraftGhost(c, app.chat))
            .filter((c) => !isHiddenPlaceShell(c, { projectIds, connectedPlaceIds, currentChat: app.chat, busy }))
        const candidateParentIds = new Set([
            ...mainRows.map((c) => c.chat),
            ...visibleNonMain.filter((c) => !c.parent_chat).map((c) => c.chat),
        ])
        const { topLevel: topNonMainRaw, childrenByParent } = groupChildChats(visibleNonMain, candidateParentIds)
        for (const [pid, kids] of childrenByParent.entries()) {
            const matchedKids = kids.filter(matchesFilter)
            if (matchedKids.length) childrenByParent.set(pid, sortChatsList(matchedKids))
            else childrenByParent.delete(pid)
        }
        const nonMain = topNonMainRaw.filter((c) => matchesFilter(c) || childrenByParent.has(c.chat))
        // All connected local folders and SSH remote projects are first-class items
        const byProject = new Map(rawProjects.map((p) => [p.id, []]))
        const loosePinned = []
        const loose = []
        const pinnedFirst = (arr) => [...sortChatsList(arr.filter((c) => c.pinned)), ...sortChatsList(arr.filter((c) => !c.pinned))]
        for (const c of nonMain) {
            if (c.place && byProject.has(c.place)) byProject.get(c.place).push(c)
            else if (c.pinned) loosePinned.push(c)
            else loose.push(c)
        }
        for (const [pid, arr] of byProject.entries()) byProject.set(pid, pinnedFirst(arr))
        const pinnedLoose = sortChatsList(loosePinned)
        const restLoose = sortChatsList(loose)
        const activeParentId = (() => {
            const curRow = app.chats.find((x) => x.chat === app.chat)
            return curRow && curRow.parent_chat ? curRow.parent_chat : app.chat
        })()
        const folderPlaces = [...rawProjects].sort((a, b) => {
            if (v.sortProjects === 'name') {
                const la = (a.title || a.id).replace(/^(folder|ssh)\s*·\s*/i, '')
                const lb = (b.title || b.id).replace(/^(folder|ssh)\s*·\s*/i, '')
                return la.localeCompare(lb)
            }
            if (v.sortProjects === 'updated') {
                const ua = Math.max(0, ...(byProject.get(a.id) || []).map((c) => c.updated || 0))
                const ub = Math.max(0, ...(byProject.get(b.id) || []).map((c) => c.updated || 0))
                return ub - ua
            }
            return 0
        })
        const filterActive = hasCustomView()
        const filterTagMap = {
            approval: tt('待批准', 'Needs approval'),
            unread: tt('仅未读', 'Unread'),
            busy: tt('进行中', 'Running'),
            pinned: tt('仅置顶', 'Pinned'),
        }
        const activeBits = [
            v.filter !== 'all' ? filterTagMap[v.filter] : '',
            v.groupBy === 'none' ? tt('平铺', 'Flat') : '',
            v.sortChats === 'created' ? tt('按创建', 'Created') : v.sortChats === 'title' ? tt('按名称', 'A–Z') : '',
        ].filter(Boolean)
        const filterBar = activeBits.length
            ? `<div class="pg-filter-bar"><span>${esc(activeBits.join(' · '))}</span><button type="button" data-act="chats-filter-reset">${tt('重置', 'Reset')}</button></div>`
            : ''
        const closed = closedGroupSet('project')
        const isFiltered = v.filter !== 'all'
        const projHeader = `<div class="pg-sec"><span>${tt('项目', 'Projects')}</span>`
            + `<span class="sec-acts">${ic('filter', tt('筛选与排序', 'Filter & Sort'), { act: 'chats-filter', cls: filterActive ? 'filter-btn on' : 'filter-btn' })}${ic('server', tt('连接 SSH 远程项目', 'Connect SSH project'), { act: 'project-open-ssh' })}${ic('folderPlus', tt('打开本地文件夹', 'Open local folder'), { act: 'project-open-folder' })}</span></div>`
        let projectsHtml = ''
        let convsHtml = ''
        if (v.groupBy === 'none') {
            lastVisibleProjectIds = []
            const visibleAll = sortChatsList(visibleNonMain.filter(matchesFilter))
            const flatPinned = visibleAll.filter((c) => c.pinned)
            const flatRest = visibleAll.filter((c) => !c.pinned)
            projectsHtml = projHeader + filterBar
            convsHtml = `<div class="pg-sec"><span>${tt('对话', 'Conversations')}</span>`
                + `<span class="sec-acts">${ic('plus', tt('新建对话', 'New conversation'), { act: 'chat-new-loose' })}</span></div>`
                + (flatPinned.length ? `<div class="pg-sub">${tt('置顶', 'Pinned')}</div>` + flatPinned.map((c) => rowHtml(app, c, busy)).join('') : '')
                + (flatRest.length ? flatRest.map((c) => rowHtml(app, c, busy)).join('') : (!flatPinned.length ? empty(tt('没有符合筛选条件的对话', 'No matching conversations'), '') : ''))
        } else {
            const visibleProjects = folderPlaces.filter((p) => v.filter === 'all' || (byProject.get(p.id) || []).length > 0)
            lastVisibleProjectIds = visibleProjects.map((p) => p.id)
            const draggable = visibleProjects.length > 1
            projectsHtml = projHeader + filterBar
                + (folderPlaces.length
                    ? visibleProjects.map((p) => {
                        const chats = byProject.get(p.id) || []
                        const isClosed = closed.has(p.id)
                        const label = (p.title || p.id).replace(/^(folder|ssh)\s*·\s*/i, '')
                        const tip = p.kind === 'ssh' ? `SSH · ${p.target || p.host}:${p.folder || '~'}` : (p.folder || '')
                        const projSlice = sliceChatGroup(chats, {
                            expanded: isGroupExpanded('project', p.id),
                            activeChat: activeParentId,
                            filtering: isFiltered,
                        })
                        const moreBtn = groupMoreHtml('project', p.id, projSlice, 'pg-proj-more')
                        const bodyRows = isClosed
                            ? ''
                            : chats.length
                                ? projSlice.shown.map((c) => rowHtml(app, c, busy, 'in-proj', { children: childrenByParent.get(c.chat), filtering: isFiltered })).join('') + moreBtn
                                : `<button type="button" class="pg-proj-none" data-act="project-new-chat" data-arg="${esc(p.id)}">${tt('暂无对话', 'No conversations yet')}</button>`
                        return `<div class="pg-proj${isClosed ? ' closed' : ''}${draggable ? ' can-drag' : ''}" data-project="${esc(p.id)}">`
                            + `<div class="pg-proj-head" title="${esc(tip)}">`
                            + `<button type="button" class="proj-tog" data-act="project-toggle" data-arg="${esc(p.id)}" aria-expanded="${!isClosed}">${icon(isClosed ? 'right' : 'down', 11)}${icon(p.kind === 'ssh' ? 'server' : 'folder', 13)}<span>${esc(label)}</span></button>`
                            + `<span class="proj-acts">${ic('plus', tt(`在 ${label} 新建对话`, `New chat in ${label}`), { act: 'project-new-chat', cls: 'pa', attrs: `data-arg="${esc(p.id)}"` })}${ic('more', tt(`${label} 菜单`, `${label} menu`), { act: 'project-menu', cls: 'pa', attrs: `data-arg="${esc(p.id)}"` })}</span></div>`
                            + bodyRows
                            + `</div>`
                    }).join('')
                    : `<button type="button" class="pg-proj-empty" data-act="project-open-folder">${icon('folderPlus', 13)}<span>${tt('打开文件夹…', 'Open folder…')}</span></button>`
                    + `<button type="button" class="pg-proj-empty" data-act="project-open-ssh">${icon('server', 13)}<span>${tt('连接 SSH 项目…', 'Connect SSH…')}</span></button>`)

            convsHtml = `<div class="pg-sec"><span>${tt('对话', 'Conversations')}</span>`
                + `<span class="sec-acts">${ic('plus', tt('新建对话', 'New conversation'), { act: 'chat-new-loose' })}</span></div>`
                + (pinnedLoose.length ? `<div class="pg-sub">${tt('置顶', 'Pinned')}</div>` + pinnedLoose.map((c) => rowHtml(app, c, busy, '', { children: childrenByParent.get(c.chat), filtering: isFiltered })).join('') : '')
                + (restLoose.length ? restLoose.map((c) => rowHtml(app, c, busy, '', { children: childrenByParent.get(c.chat), filtering: isFiltered })).join('') : '')
        }

        html = mainRows.map((c) => rowHtml(app, c, busy, 'main-row', { children: childrenByParent.get(c.chat), filtering: isFiltered })).join('')
            + projectsHtml
            + convsHtml
    }
    if (activeDrag && activeDrag.active) {
        deferredDrawApp = app
    } else if (list._html !== html) {
        // drawn again only when something changed, and the keyboard stays on the row/control it was on
        const at = document.activeElement && list.contains(document.activeElement) ? document.activeElement : null
        const where = at ? (() => {
            const row = at.closest('.pg-row')
            if (row && row.dataset.chat) {
                const sub = at.classList.contains('more') ? '.more' : at.classList.contains('sub-tog') ? '.sub-tog' : '.pg-chat'
                return { kind: 'row', chat: row.dataset.chat, sub }
            }
            const more = at.closest('.pg-group-more')
            if (more && more.dataset.group && more.dataset.arg) {
                return { kind: 'more', group: more.dataset.group, arg: more.dataset.arg }
            }
            return null
        })() : null
        list._html = html; list.innerHTML = html
        if (where) {
            if (where.kind === 'row') {
                const row = $$('.pg-row', list).find((r) => r.dataset.chat === where.chat)
                if (row) (row.querySelector(where.sub) || row.querySelector('.pg-chat'))?.focus()
            } else if (where.kind === 'more') {
                const btn = $$('.pg-group-more', list).find((b) => b.dataset.group === where.group && b.dataset.arg === where.arg)
                if (btn) btn.focus()
            }
        }
    }
    const backBtn = $('.pg-top .nav-back'), fwdBtn = $('.pg-top .nav-fwd')
    if (backBtn) backBtn.disabled = !(app.canNavBack && app.canNavBack())
    if (fwdBtn) fwdBtn.disabled = !(app.canNavForward && app.canNavForward())
    const calBtn = $('.pg-new.cal'), commonsBtn = $('.pg-new.commons'), custBtn = $('.pg-new.cust')
    if (calBtn) calBtn.classList.toggle('on', app.view === 'calendar' && !app.section)
    if (commonsBtn) commonsBtn.classList.toggle('on', app.view === 'commons' && !app.section)
    if (custBtn) custBtn.classList.toggle('on', app.view === 'customizations' && !app.section)
    const inboxBtn = $('.pg-ic.inbox-btn')
    if (inboxBtn) {
        inboxBtn.classList.toggle('on', inboxOpen)
        inboxBtn.setAttribute('aria-pressed', inboxOpen ? 'true' : 'false')
        inboxBtn.classList.toggle('ping', inboxModel.badge.kind === 'unread')
        inboxBtn.classList.toggle('has-approval', inboxModel.badge.kind === 'approval')
        const cntText = inboxModel.badge.kind === 'approval' ? inboxModel.badge.label : ''
        let cntEl = inboxBtn.querySelector('.inbox-cnt')
        if (cntText) {
            if (!cntEl) {
                cntEl = document.createElement('span')
                cntEl.className = 'inbox-cnt'
                inboxBtn.appendChild(cntEl)
            }
            if (cntEl.textContent !== cntText) cntEl.textContent = cntText
        } else if (cntEl) {
            cntEl.remove()
        }
    }
    syncSearchButton()
    drawFoot(app)
}

export function isInboxOpen() { return inboxOpen }
export function openInbox(app) {
    app.showSide()
    const f = $('.pg-find')
    if (f) { f.value = ''; f.classList.remove('on') }
    if (filtering()) {
        q = ''; archived = false; found = null
    }
    syncSearchButton()
    inboxOpen = true
    draw(app)
}
export function closeInbox(app) {
    if (!inboxOpen) return false
    inboxOpen = false
    draw(app)
    return true
}
export function toggleInbox(app) {
    if (inboxOpen) closeInbox(app)
    else openInbox(app)
}

function syncSearchButton() {
    const btn = $('.pg-ic.search-btn')
    if (!btn) return
    const f = $('.pg-find')
    const open = !!(f && f.classList.contains('on'))
    btn.classList.toggle('on', open)
    btn.setAttribute('aria-pressed', open ? 'true' : 'false')
}

// Ctrl+Shift+F: open and focus the search field.
export function search(app) {
    inboxOpen = false
    if (app.showSide) app.showSide()
    const f = $('.pg-find')
    if (!f) return
    f.classList.add('on')
    syncSearchButton()
    if (typeof f.focus === 'function') f.focus()
    if (typeof f.select === 'function') f.select()
}

export function closeSearch(app, { focusChat = false } = {}) {
    const f = $('.pg-find')
    if (!f || !f.classList.contains('on')) return false
    clearTimeout(searching)
    const hadQuery = !!q || !!f.value
    f.value = ''
    q = ''
    f.classList.remove('on')
    if (!filtering()) found = null
    syncSearchButton()
    if (hadQuery) {
        draw(app)
        if (app.refreshList) app.refreshList()
    }
    if (focusChat) {
        const current = $('.pg-chat.on') || $('.pg-chat')
        if (current && typeof current.focus === 'function') current.focus()
    }
    return true
}

export function toggleSearch(app) {
    const f = $('.pg-find')
    if (f && f.classList.contains('on')) {
        closeSearch(app)
        return false
    }
    search(app)
    return true
}

// Esc in the search field or Inbox mode: back to the project list.
export function escape(app) {
    if (closeBgPopover(true)) return true
    const f = $('.pg-find')
    if (f && (document.activeElement === f || f.classList.contains('on'))) {
        return closeSearch(app, { focusChat: document.activeElement === f })
    }
    if (inboxOpen) {
        closeInbox(app)
        return true
    }
    return false
}

// ── what can be done with a chat ──
// One change of the list: the host answers with the list after it.
async function change(app, action, chat, more) {
    const r = await agent.chatsAct(app.identity.id, action, chat, more)
    if (!r.ok) { said(r); return false }
    if (r.data && Array.isArray(r.data.chats)) app.chats = r.data.chats
    if (filtering()) found = (found || []).filter((c) => c.chat !== chat || action === 'rename' || action === 'pin' || action === 'unpin')
    draw(app)
    await app.refreshList()
    return true
}
export async function rename(app, chat) {
    const c = rowOf(app, chat)
    if (c.kind === 'main') return
    const name = await ask({ title: tt('重命名对话', 'Rename conversation'), label: tt('标题', 'Title'), value: title(c), yes: tt('重命名', 'Rename') })
    if (name === null || !name || name === title(c)) return
    if (await change(app, 'rename', chat, { title: name })) app.redrawChat()
}
export async function remove(app, chat) {
    const c = rowOf(app, chat)
    if (c.kind === 'main') return
    const go = await confirm({ title: tt(`删除“${title(c)}”？`, `Delete "${title(c)}"?`), text: tt('该对话记录将被永久删除，无法恢复。', 'This conversation will be permanently deleted.'), yes: tt('删除', 'Delete'), danger: true })
    if (!go) return
    const open = app.chat === chat
    if (await change(app, 'delete', chat)) {
        if (app.forgetChat) app.forgetChat(chat)
        draw(app)
        if (open) await app.openChat('main')
    }
}
async function archive(app, chat, away) {
    const open = app.chat === chat
    if (!(await change(app, away ? 'archive' : 'unarchive', chat))) return
    toast(away ? tt('已归档', 'Archived') : tt('已取消归档', 'Unarchived'))
    if (away && open) await app.openChat('main')
}
function chatMenu(app, chat, anchor, point) {
    const c = rowOf(app, chat)
    if (c.kind === 'main') return
    menu(anchor, [
        c.pinned ? { label: tt('取消置顶', 'Unpin'), icon: 'pin', run: () => change(app, 'unpin', chat) } : { label: tt('置顶', 'Pin'), icon: 'pin', run: () => change(app, 'pin', chat) },
        ...(!c.parent_chat && !c.archived && app.forkChat ? [{ label: tt('分叉子对话', 'Fork sub-chat'), icon: 'branch', run: () => app.forkChat(chat) }] : []),
        { label: tt('重命名…', 'Rename…'), icon: 'edit', keys: 'F2', run: () => rename(app, chat) },
        c.archived ? { label: tt('取消归档', 'Unarchive'), icon: 'archive', run: () => archive(app, chat, false) } : { label: tt('归档', 'Archive'), icon: 'archive', run: () => archive(app, chat, true) },
        '-',
        { label: tt('删除…', 'Delete…'), icon: 'trash', keys: keys.label('delete'), danger: true, run: () => remove(app, chat) },
    ], { label: title(c), point })
}

// The palette's entries for the chat that is open.
export function commands(app) {
    const c = rowOf(app, app.chat)
    if (app.view !== 'chat' || (app.isDraft && app.isDraft(app.chat))) return []
    const group = tt('当前对话', 'Current conversation')
    const forkCmd = (!c.parent_chat && !c.archived && app.forkChat)
        ? [{ title: tt('分叉子对话', 'Fork sub-chat'), group, icon: 'branch', run: () => app.forkChat(c.chat) }]
        : []
    if (c.kind === 'main') return forkCmd
    return [
        ...forkCmd,
        { title: tt('重命名当前对话…', 'Rename conversation…'), group, icon: 'edit', run: () => rename(app, c.chat) },
        { title: c.pinned ? tt('取消置顶', 'Unpin conversation') : tt('置顶对话', 'Pin conversation'), group, icon: 'pin', run: () => change(app, c.pinned ? 'unpin' : 'pin', c.chat) },
        { title: c.archived ? tt('取消归档', 'Unarchive conversation') : tt('归档对话', 'Archive conversation'), group, icon: 'archive', run: () => archive(app, c.chat, !c.archived) },
        { title: tt('删除对话…', 'Delete conversation…'), group, icon: 'trash', run: () => remove(app, c.chat) },
    ]
}
