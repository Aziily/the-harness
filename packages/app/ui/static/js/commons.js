// Unified Commons (multi-agent local rooms + shared files + permission policy),
// Showcase (passive works), and Feeds (world subscriptions).
// Consumes the single-source-of-truth host endpoints `/api/agent/commons`, `/api/agent/showcase`,
// and `/api/agent/feeds` identically to TUI (/commons, /showcase, /feeds) and CLI.
import { agent } from './api.js'
import { esc, tt, when } from './i18n.js'
import { $, ic, on, toast, ask, confirm, empty, copy } from './ui.js'
import { icon } from './icons.js'
import { renderMarkdown } from './markdown.js'
import { renderAvatarHtml } from './avatars.js'
import { pageHeader } from './page-header.js'

export const TABS = [
    ['commons', '房间', 'Rooms', 'chat'],
    ['showcase', '作品橱窗', 'Showcase', 'model'],
    ['feeds', '世界订阅', 'Feeds', 'browser'],
]

const POLICIES = [
    ['do', () => tt('自由', 'Allow')],
    ['ask', () => tt('需审批', 'Ask')],
    ['off', () => tt('禁言', 'Off')],
]

const QUICK_REACTIONS = ['👍', '👌', '😂', '✨']

// Pixels from the bottom within which the room feed counts as "at the latest" (matches thread.js).
export const NEAR = 48

const LS_FILES_COLLAPSED = 'harness.commons.files_collapsed'
const LS_DIR_STATE = 'harness.commons.dir_state'
const AUTO_COLLAPSE_THRESHOLD = 8
const IMAGE_EXT_RE = /\.(png|jpe?g|gif|webp|svg|bmp|ico|avif)$/i

function readStoredBool(key, fallback = false) {
    try {
        if (typeof localStorage === 'undefined') return fallback
        const v = localStorage.getItem(key)
        if (v === '1' || v === 'true') return true
        if (v === '0' || v === 'false') return false
    } catch {}
    return fallback
}

function writeStoredBool(key, val) {
    try {
        if (typeof localStorage !== 'undefined') localStorage.setItem(key, val ? '1' : '0')
    } catch {}
}

function readStoredDirState() {
    const map = new Map()
    try {
        if (typeof localStorage === 'undefined') return map
        const raw = localStorage.getItem(LS_DIR_STATE)
        if (!raw) return map
        const obj = JSON.parse(raw)
        if (obj && typeof obj === 'object') {
            for (const [k, v] of Object.entries(obj)) {
                if (typeof v === 'boolean' && k) map.set(k, v)
            }
        }
    } catch {}
    return map
}

function writeStoredDirState(map) {
    try {
        if (typeof localStorage === 'undefined') return
        const obj = {}
        for (const [k, v] of map.entries()) obj[k] = Boolean(v)
        localStorage.setItem(LS_DIR_STATE, JSON.stringify(obj))
    } catch {}
}

let activeTab = 'commons'
let activeRoom = 'lounge'
let selectedFilePath = null
let selectedFileDetail = null
let fileEditMode = false
let filesSectionCollapsed = readStoredBool(LS_FILES_COLLAPSED, false)
let filesFilterOpen = false
let filesFilterQuery = ''
const dirState = readStoredDirState()
let selectedShowcaseId = null
let commonsData = null
let showcaseItems = []
let showcaseDetail = null
let feedsData = { feeds: [], items: [], counts: {} }
let loadingTab = false
let lastRenderKey = ''
let lastMsgKey = ''
let boundApp = null
let replyTarget = null
let jumpFlashTimer = null
const roomScroll = new Map()
const initializedRooms = new Set()

export function createRoomScrollState() {
    return { follow: true, scrollTop: 0, anchorId: null, anchorRelTop: 0, unseen: false, lastMsgId: '' }
}

function getScrollState(roomId = activeRoom) {
    const k = String(roomId || 'lounge')
    let st = roomScroll.get(k)
    if (!st) {
        st = createRoomScrollState()
        roomScroll.set(k, st)
    }
    return st
}

export function feedDistance(feed) {
    if (!feed) return 0
    return Math.max(0, (feed.scrollHeight || 0) - (feed.scrollTop || 0) - (feed.clientHeight || 0))
}

export function isFeedVisible(feed) {
    return Boolean(feed && (feed.clientHeight || 0) > 0)
}

export function captureScrollState(feed, state) {
    if (!isFeedVisible(feed) || !state) return false
    const dist = feedDistance(feed)
    state.follow = dist < NEAR
    state.scrollTop = feed.scrollTop || 0
    if (state.follow) {
        state.unseen = false
        state.anchorId = null
        state.anchorRelTop = 0
        return true
    }
    state.anchorId = null
    state.anchorRelTop = 0
    if (typeof feed.getBoundingClientRect === 'function' && feed.children) {
        const feedTop = feed.getBoundingClientRect().top
        for (const el of feed.children) {
            const mid = el && el.dataset && el.dataset.mid
            if (!mid || typeof el.getBoundingClientRect !== 'function') continue
            const rect = el.getBoundingClientRect()
            if (rect.bottom > feedTop) {
                state.anchorId = String(mid)
                state.anchorRelTop = rect.top - feedTop
                break
            }
        }
    }
    return true
}

export function reconcileRoomMessagesState(state, messages, { roomInitialized = false } = {}) {
    if (!state) return state
    const list = Array.isArray(messages) ? messages : []
    const latestId = list.length ? String((list[list.length - 1] && list[list.length - 1].id) || '') : ''
    if (roomInitialized && state.lastMsgId && latestId && latestId !== state.lastMsgId && !state.follow) {
        state.unseen = true
    }
    if (latestId) state.lastMsgId = latestId
    return state
}

export function applyScrollState(feed, state) {
    if (!feed || !state) return false
    if (state.follow) {
        feed.scrollTop = feed.scrollHeight || 0
        state.scrollTop = feed.scrollTop || 0
        return true
    }
    if (state.anchorId && typeof feed.getBoundingClientRect === 'function' && feed.children) {
        let anchorEl = null
        for (const el of feed.children) {
            if (el && el.dataset && String(el.dataset.mid) === state.anchorId) {
                anchorEl = el
                break
            }
        }
        if (anchorEl && typeof anchorEl.getBoundingClientRect === 'function') {
            const curRelTop = anchorEl.getBoundingClientRect().top - feed.getBoundingClientRect().top
            const delta = curRelTop - state.anchorRelTop
            if (Math.abs(delta) > 0.5) {
                feed.scrollTop = Math.max(0, (feed.scrollTop || 0) + delta)
            }
            state.scrollTop = feed.scrollTop || 0
            return true
        }
    }
    const maxTop = Math.max(0, (feed.scrollHeight || 0) - (feed.clientHeight || 0))
    feed.scrollTop = Math.max(0, Math.min(state.scrollTop || 0, maxTop))
    return true
}

function syncLatest(root, roomId = activeRoom) {
    if (!root) return
    const btn = root.querySelector('.cm-latest')
    const feed = root.querySelector('.cm-feed')
    if (!btn || !feed) return
    const state = getScrollState(roomId)
    const away = isFeedVisible(feed) ? (!state.follow && feedDistance(feed) >= NEAR) : !state.follow
    btn.hidden = !away
    btn.classList.toggle('new', Boolean(state.unseen))
    const label = btn.querySelector('span')
    if (label) label.textContent = state.unseen ? tt('有新消息', 'New messages') : tt('回到最新', 'Jump to latest')
}

function restoreVisibleScroll(root, roomId = activeRoom) {
    if (!root) return
    const feed = root.querySelector('.cm-feed')
    if (!feed) return
    const state = getScrollState(roomId)
    if (isFeedVisible(feed)) {
        applyScrollState(feed, state)
        syncLatest(root, roomId)
    }
    if (typeof requestAnimationFrame === 'function') {
        requestAnimationFrame(() => {
            const curRoot = $('.pg-commons')
            const curFeed = curRoot && curRoot.querySelector('.cm-feed')
            if (!curFeed || curFeed.dataset.room !== String(roomId) || !isFeedVisible(curFeed)) return
            const curState = getScrollState(roomId)
            if (curState.follow && feedDistance(curFeed) >= 1) {
                curFeed.scrollTop = curFeed.scrollHeight
                curState.scrollTop = curFeed.scrollTop
            } else if (!curState.follow && curFeed.scrollTop === 0 && (curState.scrollTop > 0 || curState.anchorId)) {
                applyScrollState(curFeed, curState)
            }
            syncLatest(curRoot, roomId)
        })
    }
}

function bindFeedScroll(root, feed, roomId) {
    if (!feed || feed._scrollBound) return
    feed._scrollBound = true
    feed.addEventListener('scroll', () => {
        if (!isFeedVisible(feed)) return
        const rid = feed.dataset.room || roomId
        const state = getScrollState(rid)
        captureScrollState(feed, state)
        syncLatest(root, rid)
    }, { passive: true })
}

export function toLatest(root = $('.pg-commons'), roomId = activeRoom) {
    if (!root) return
    const feed = root.querySelector('.cm-feed')
    const rid = (feed && feed.dataset && feed.dataset.room) || roomId
    const state = getScrollState(rid)
    state.follow = true
    state.unseen = false
    state.anchorId = null
    state.anchorRelTop = 0
    if (feed) {
        feed.scrollTop = feed.scrollHeight
        state.scrollTop = feed.scrollTop
    }
    syncLatest(root, rid)
}

function fmtClock(ts) {
    if (!ts) return ''
    try {
        return when(ts)
    } catch {
        const d = new Date(Number(ts) * 1000)
        return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`
    }
}

function fmtSize(bytes) {
    const n = Number(bytes || 0)
    if (n < 1024) return `${n} B`
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`
    return `${(n / (1024 * 1024)).toFixed(1)} MB`
}

export function groupReactions(list) {
    const groups = new Map()
    for (const r of list || []) {
        const token = String(r?.reaction || '').trim()
        if (!token || !r.sender) continue
        if (!groups.has(token)) groups.set(token, new Map())
        const people = groups.get(token)
        const previous = people.get(r.sender)
        if (!previous || !Number.isFinite(previous.time) || (Number.isFinite(r.time) && r.time >= previous.time)) {
            people.set(r.sender, r)
        }
    }
    return Array.from(groups, ([reaction, people]) => ({
        reaction, count: people.size, mine: people.has('owner'),
        senders: Array.from(people.values(), r => r.name || r.sender),
    }))
}

// A slow room poll must never restore an older reaction snapshot over a newer read.
export function keepNewerReactions(next, current) {
    if (!current || current.room?.id !== next.room?.id) return next
    const known = new Map((current.messages || []).map(m => [m.id, m]))
    for (const msg of next.messages || []) {
        const old = known.get(msg.id)
        if (old && old.reaction_rev > msg.reaction_rev) {
            msg.reactions = old.reactions
            msg.reaction_rev = old.reaction_rev
        }
    }
    return next
}

const pendingReactions = new Map()

// Only repeated taps on the owner's same reaction depend on the previous acknowledgement.
// Re-read after a conflict or lost ack. Never retry an old intent on top of a newer version.
export async function toggleReaction(room, msg, token, send, reload) {
    if (!Number.isSafeInteger(msg.reaction_rev)) return tt('请更新服务端', 'Update the server')
    const key = JSON.stringify([room, msg.id, token])
    const pending = pendingReactions.get(key)
    if (pending) {
        pending.push(token)
        return
    }
    const queue = [token]
    pendingReactions.set(key, queue)
    let mine = groupReactions(msg.reactions).some(g => g.mine && g.reaction === token)
    let rev = msg.reaction_rev
    try {
        while (queue.length) {
            const reaction = queue.shift()
            const active = !mine
            const res = await send('react', { room, message_id: msg.id, reaction, active, expected_reaction_rev: rev })
            const ack = res.data?.reaction
            if (!res.ok || !Number.isSafeInteger(ack?.reaction_rev) || ack.reaction_rev < rev || ack.active !== active) {
                await reload(room)
                if (res.code === 'stale_reaction') return tt('表情状态已变更，请确认后重试', 'Reaction changed. Check it and try again.')
                return res.error || tt('表情状态已变更，请刷新后重试', 'Reaction changed. Refresh and try again.')
            }
            rev = ack.reaction_rev
            mine = active
            if (!queue.length) await reload(room)
        }
    } finally {
        pendingReactions.delete(key)
    }
}

async function reloadReactions(app, room) {
    if (activeTab !== 'commons' || activeRoom !== room) return
    const res = await agent.commons(room, { identity: app.identity?.id || 'default' })
    if (res?.room?.id !== room || activeRoom !== room || activeTab !== 'commons') return
    commonsData = keepNewerReactions(res, commonsData)
    draw(app)
}

function renderHeader() {
    const tabsHtml = TABS.map(([id, zh, en, icName]) =>
        `<button type="button" role="tab" aria-selected="${activeTab === id}" class="cu-tab${activeTab === id ? ' on' : ''}" data-act="commons-tab" data-arg="${id}">`
        + `${icon(icName, 14)}<span>${esc(tt(zh, en))}</span></button>`
    ).join('')
    return pageHeader(tt('公共空间', 'Commons'), { cls: 'cm-head', tabs: tabsHtml, tabLabel: tt('公共空间分类', 'Commons tabs') })
}

export function resolveSenderIdentity(app, senderId, senderName) {
    const list = (app && Array.isArray(app.identities)) ? app.identities : []
    const found = list.find((i) => i && i.id === senderId)
    if (found) return found
    if (app && app.identity && app.identity.id === senderId) return app.identity
    return { id: senderId, name: senderName }
}

const MENTION_TRIGGER_RE = /(?:^|[\s(\[「（，、。！？:：])@([A-Za-z0-9_\-\u4e00-\u9fff]*)$/
const MENTION_INLINE_RE = /(^|[\s(\[「（，、。！？:：>])(@[A-Za-z0-9_\-\u4e00-\u9fff]{1,48})/g

export function matchMentionTrigger(value, cursor) {
    const text = String(value || '')
    const pos = typeof cursor === 'number' && cursor >= 0 ? Math.min(cursor, text.length) : text.length
    const before = text.slice(0, pos)
    const m = before.match(MENTION_TRIGGER_RE)
    if (!m) return null
    const query = m[1] || ''
    return { start: pos - query.length - 1, end: pos, query }
}

export function mentionCandidates(app, data, query = '') {
    const q = String(query || '').trim().toLowerCase()
    const seen = new Set()
    const out = []
    const pushItem = (item) => {
        const key = String(item.id || '').toLowerCase()
        if (!key || seen.has(key)) return
        seen.add(key)
        const idMatch = key !== 'default' && key.includes(q)
        const nameMatch = String(item.name || '').toLowerCase().includes(q)
        const labelMatch = String(item.label || '').toLowerCase().includes(q)
        if (!q || idMatch || nameMatch || labelMatch) {
            out.push(item)
        }
    }
    pushItem({ id: 'all', name: 'all', label: tt('所有人', 'Everyone'), sub: tt('通知房间内全部成员', 'Notify everyone in room'), isAll: true, online: true })
    const members = (data && Array.isArray(data.members)) ? data.members : []
    for (const m of members) {
        if (!m || !m.id || String(m.id).toLowerCase() === 'owner') continue
        pushItem({
            id: m.id,
            name: m.name || m.id,
            label: m.name || m.id,
            sub: m.presence || '',
            online: !!m.online,
            identity: resolveSenderIdentity(app, m.id, m.name),
        })
    }
    const idents = (app && Array.isArray(app.identities)) ? app.identities : []
    for (const ident of idents) {
        if (!ident || !ident.id) continue
        pushItem({
            id: ident.id,
            name: ident.name || ident.id,
            label: ident.name || ident.id,
            sub: '',
            online: false,
            identity: ident,
        })
    }
    return out
}

export function highlightMentionsHtml(html) {
    // Highlight @mentions in rendered markdown text nodes only (never inside HTML tags or <code>/<pre>).
    const parts = String(html || '').split(/(<pre[\s\S]*?<\/pre>|<code[\s\S]*?<\/code>|<[^>]+>)/gi)
    return parts.map((chunk, idx) => {
        if (idx % 2 === 1) return chunk
        return chunk.replace(MENTION_INLINE_RE, '$1<span class="cm-mention">$2</span>')
    }).join('')
}

function renderPolicyControl(policy) {
    const cur = policy || 'do'
    const pills = POLICIES.map(([id, labelFn]) =>
        `<button type="button" class="cu-scope-pill${cur === id ? ' on' : ''}" data-act="commons-policy" data-arg="${id}">${esc(labelFn())}</button>`
    ).join('')
    return `<div class="cm-policy-wrap" title="${esc(tt('当前身份在公共空间的发言与写文件权限', 'Permission policy for this identity in Commons'))}">
      <span class="cm-policy-lbl">${esc(tt('权限', 'Policy'))}</span>
      <div class="cu-scope-pills">${pills}</div>
    </div>`
}

function renderFileViewer(file) {
    const isBinaryImg = file.kind === 'image' && file.content_b64
    let bodyHtml = ''
    if (fileEditMode && !isBinaryImg) {
        bodyHtml = `<textarea class="cm-file-editor" data-file-editor>${esc(file.content || '')}</textarea>`
    } else if (file.kind === 'markdown' && typeof file.content === 'string') {
        bodyHtml = `<div class="cm-sc-md md">${renderMarkdown(file.content)}</div>`
    } else if (file.kind === 'html' && typeof file.content === 'string') {
        const theme = document.documentElement.dataset.theme || 'light'
        const themeCss = `<style>:root{color-scheme:${theme};--bg:${theme === 'dark' ? '#131926' : '#ffffff'};--fg:${theme === 'dark' ? '#e8edf7' : '#182030'};--border:${theme === 'dark' ? '#2c3750' : '#dde3ee'};}body{margin:12px;background:var(--bg);color:var(--fg);font-family:system-ui,sans-serif;}</style>`
        const doc = file.content.includes('</head>') ? file.content.replace('</head>', `${themeCss}</head>`) : `${themeCss}${file.content}`
        bodyHtml = `<iframe class="cm-sc-iframe" sandbox="allow-scripts" srcdoc="${esc(doc)}"></iframe>`
    } else if (file.mime === 'image/svg+xml' && typeof file.content === 'string') {
        const svgSrc = `data:image/svg+xml;charset=utf-8,${encodeURIComponent(file.content)}`
        bodyHtml = `<div class="cm-sc-img"><img src="${esc(svgSrc)}" alt="${esc(file.name || file.path || '')}"></div>`
    } else if (isBinaryImg) {
        bodyHtml = `<div class="cm-sc-img"><img src="data:${esc(file.mime)};base64,${file.content_b64}" alt="${esc(file.name)}"></div>`
    } else {
        bodyHtml = `<pre class="cm-sc-pre">${esc(file.content || '')}</pre>`
    }
    const meta = [
        fmtSize(file.size),
        file.author_name ? `${tt('作者', 'by')} ${file.author_name}` : '',
        file.updated ? fmtClock(file.updated) : '',
    ].filter(Boolean).join(' · ')
    const acts = isBinaryImg
        ? `<button type="button" class="b sm" data-act="commons-file-delete" data-arg="${esc(file.path)}">${icon('trash', 12)}<span>${esc(tt('删除', 'Delete'))}</span></button>`
        : (fileEditMode
            ? `<button type="button" class="b sm primary" data-act="commons-file-save" data-arg="${esc(file.path)}">${esc(tt('保存', 'Save'))}</button>
               <button type="button" class="b sm" data-act="commons-file-toggle-edit">${esc(tt('预览', 'Preview'))}</button>`
            : `<button type="button" class="b sm" data-act="commons-file-toggle-edit">${icon('edit', 12)}<span>${esc(tt('编辑', 'Edit'))}</span></button>
               <button type="button" class="b sm" data-act="commons-file-delete" data-arg="${esc(file.path)}">${icon('trash', 12)}<span>${esc(tt('删除', 'Delete'))}</span></button>`)
    return `<div class="cm-room-bar">
      ${ic('arrowLeft', tt('返回房间对话', 'Back to room'), { act: 'commons-file-close', cls: 'pa' })}
      <b>${esc(file.path)}</b>
      <span class="cm-muted">${esc(meta)}</span>
      <span class="grow"></span>
      ${acts}
    </div>
    <div class="cm-file-view"><div class="cm-file-view-inner">${bodyHtml}</div></div>`
}

function renderRoomListHtml(rooms, curRoomId) {
    return rooms.map((r) => {
        const isOn = !selectedFilePath && r.id === curRoomId
        return `
      <div class="cm-room-row${isOn ? ' on' : ''}" data-room="${esc(r.id)}">
        <button type="button" class="cm-room-btn${isOn ? ' on' : ''}" data-act="commons-room" data-arg="${esc(r.id)}" data-room="${esc(r.id)}">
          <span class="cm-room-hash">#</span>
          <span class="cm-room-name">${esc(r.title || r.id)}</span>
          <span class="cm-count">${Number(r.message_count || 0)}</span>
        </button>
        ${ic('more', tt('房间操作', 'Room actions'), { act: 'commons-room-menu', arg: r.id, cls: 'cm-room-more' })}
      </div>
    `
    }).join('')
}

export function buildSharedFileTree(files, { query = '' } = {}) {
    const list = Array.isArray(files) ? files : []
    const q = String(query || '').trim().toLowerCase()
    const matched = q
        ? list.filter((f) => String((f && f.path) || '').toLowerCase().includes(q))
        : list

    const root = { kind: 'dir', name: '', path: '', dirs: new Map(), files: [], count: 0, latestUpdated: 0 }
    for (const f of matched) {
        const rawPath = String((f && f.path) || '').replace(/\\/g, '/').replace(/^\/+|\/+$/g, '')
        if (!rawPath) continue
        const parts = rawPath.split('/').filter(Boolean)
        if (!parts.length) continue
        let cur = root
        let acc = ''
        for (let i = 0; i < parts.length - 1; i++) {
            const seg = parts[i]
            acc = acc ? `${acc}/${seg}` : seg
            let next = cur.dirs.get(seg)
            if (!next) {
                next = { kind: 'dir', name: seg, path: acc, dirs: new Map(), files: [], count: 0, latestUpdated: 0 }
                cur.dirs.set(seg, next)
            }
            cur = next
        }
        cur.files.push({
            kind: 'file',
            name: parts[parts.length - 1],
            path: rawPath,
            file: f,
            updated: Number((f && f.updated) || 0),
        })
    }

    const dirPaths = []
    function finalize(node, isRoot = false) {
        let dirs = [...node.dirs.values()].map((d) => finalize(d, false))
        // Compact single-child intermediate folders (e.g. a/b -> single row) when parent holds no direct files.
        if (!isRoot && node.files.length === 0 && dirs.length === 1) {
            const only = dirs[0]
            return {
                kind: 'dir',
                name: `${node.name}/${only.name}`,
                path: only.path,
                dirs: only.dirs,
                files: only.files,
                count: only.count,
                latestUpdated: only.latestUpdated,
            }
        }
        dirs.sort((a, b) => (b.latestUpdated - a.latestUpdated) || a.name.localeCompare(b.name))
        let count = node.files.length
        let latest = 0
        for (const f of node.files) {
            if (f.updated > latest) latest = f.updated
        }
        for (const d of dirs) {
            count += d.count
            if (d.latestUpdated > latest) latest = d.latestUpdated
        }
        return {
            kind: 'dir',
            name: node.name,
            path: node.path,
            dirs,
            files: node.files,
            count,
            latestUpdated: latest,
        }
    }

    const tree = finalize(root, true)
    ;(function collectPaths(node) {
        for (const d of node.dirs) {
            dirPaths.push(d.path)
            collectPaths(d)
        }
    })(tree)

    return {
        dirs: tree.dirs,
        files: tree.files,
        totalFiles: list.length,
        matchedFiles: matched.length,
        dirPaths,
    }
}

export function isSharedDirExpanded(dirPath, { stateMap = dirState, selectedPath = selectedFilePath, query = '', totalFiles = 0 } = {}) {
    const cleanDir = String(dirPath || '').replace(/\\/g, '/').replace(/^\/+|\/+$/g, '')
    if (!cleanDir) return true
    if (String(query || '').trim()) return true
    if (stateMap instanceof Map && stateMap.has(cleanDir)) return Boolean(stateMap.get(cleanDir))
    if (stateMap && typeof stateMap === 'object' && !(stateMap instanceof Map) && Object.prototype.hasOwnProperty.call(stateMap, cleanDir)) {
        return Boolean(stateMap[cleanDir])
    }
    const cleanSel = String(selectedPath || '').replace(/\\/g, '/').replace(/^\/+|\/+$/g, '')
    if (cleanSel && cleanSel.startsWith(`${cleanDir}/`)) return true
    return totalFiles <= AUTO_COLLAPSE_THRESHOLD
}

function expandAncestorsForPath(filePath) {
    const clean = String(filePath || '').replace(/\\/g, '/').replace(/^\/+|\/+$/g, '')
    const parts = clean.split('/').filter(Boolean)
    if (parts.length < 2) return
    let acc = ''
    let changed = false
    for (let i = 0; i < parts.length - 1; i++) {
        acc = acc ? `${acc}/${parts[i]}` : parts[i]
        if (dirState.get(acc) !== true) {
            dirState.set(acc, true)
            changed = true
        }
    }
    if (changed) writeStoredDirState(dirState)
}

function fileIconName(file) {
    if (!file) return 'file'
    if (file.kind === 'image' || IMAGE_EXT_RE.test(String(file.path || ''))) return 'image'
    return 'file'
}

export function renderFilesListHtml(files, opts = {}) {
    const stateMap = opts.stateMap || dirState
    const selPath = opts.selectedPath !== undefined ? opts.selectedPath : selectedFilePath
    const query = opts.query !== undefined ? opts.query : filesFilterQuery
    const list = Array.isArray(files) ? files : []
    if (!list.length) {
        return `<div class="cm-rail-empty">${esc(tt('暂无共享文件', 'No shared files'))}</div>`
    }
    const tree = buildSharedFileTree(list, { query })
    if (!tree.matchedFiles) {
        return `<div class="cm-rail-empty">${esc(tt('无匹配文件', 'No matching files'))}</div>`
    }
    const renderLevel = (node, depth) => {
        const chunks = []
        const pad = 8 + depth * 14
        const hasSiblingDirs = node.dirs.length > 0
        for (const d of node.dirs) {
            const open = isSharedDirExpanded(d.path, {
                stateMap,
                selectedPath: selPath,
                query,
                totalFiles: tree.totalFiles,
            })
            chunks.push(
                `<button type="button" class="cm-dir-btn${open ? ' open' : ''}" style="padding-left:${pad}px" data-act="commons-dir-toggle" data-arg="${esc(d.path)}" aria-expanded="${open ? 'true' : 'false'}" title="${esc(d.path)}">`
                + `<span class="cm-tw">${icon(open ? 'down' : 'right', 11)}</span>`
                + `${icon('folder', 13)}`
                + `<span class="cm-file-name">${esc(d.name)}</span>`
                + `<span class="cm-count">${d.count}</span>`
                + `</button>`
            )
            if (open) chunks.push(renderLevel(d, depth + 1))
        }
        for (const item of node.files) {
            const f = item.file
            const spacer = hasSiblingDirs ? '<span class="cm-tw"></span>' : ''
            chunks.push(
                `<button type="button" class="cm-file-btn${selPath === item.path ? ' on' : ''}" style="padding-left:${pad}px" data-act="commons-file-open" data-arg="${esc(item.path)}" title="${esc(item.path)}">`
                + `${spacer}${icon(fileIconName(f), 13)}`
                + `<span class="cm-file-name">${esc(item.name)}</span>`
                + `<span class="cm-count">${esc(fmtSize(f && f.size))}</span>`
                + `</button>`
            )
        }
        return chunks.join('')
    }
    return renderLevel(tree, 0)
}

function hasAnyExpandedDir(files) {
    const list = Array.isArray(files) ? files : []
    if (!list.length) return false
    const tree = buildSharedFileTree(list, { query: filesFilterQuery })
    return tree.dirPaths.some((p) => isSharedDirExpanded(p, {
        stateMap: dirState,
        selectedPath: selectedFilePath,
        query: filesFilterQuery,
        totalFiles: tree.totalFiles,
    }))
}

function renderFilesHeaderHtml(files) {
    const count = Array.isArray(files) ? files.length : 0
    const showCollapseAll = !filesSectionCollapsed && hasAnyExpandedDir(files)
    const showFilter = count > 5 || filesFilterOpen
    return `<button type="button" class="cm-rail-toggle" data-act="commons-files-toggle" aria-expanded="${filesSectionCollapsed ? 'false' : 'true'}">
      <span class="cm-tw">${icon(filesSectionCollapsed ? 'right' : 'down', 11)}</span>
      <span data-cm-files-head>${esc(tt('共享文件', 'Shared files'))} (${count})</span>
    </button>
    <span class="cm-rail-acts">
      ${showCollapseAll ? ic('minimize', tt('折叠全部文件夹', 'Collapse all folders'), { act: 'commons-dirs-collapse', cls: 'pa' }) : ''}
      ${showFilter ? ic('search', tt('筛选文件', 'Filter files'), { act: 'commons-files-filter-toggle', cls: `pa${filesFilterOpen ? ' on' : ''}` }) : ''}
      ${ic('plus', tt('新建共享文件', 'New shared file'), { act: 'commons-new-file', cls: 'pa' })}
    </span>`
}

function bindFilesFilterInput(root) {
    const inp = root && root.querySelector('.cm-files-filter')
    if (!inp || inp._filterBound) return
    inp._filterBound = true
    inp.addEventListener('input', () => {
        filesFilterQuery = inp.value
        const files = (commonsData && commonsData.files) || []
        syncFilesSection(root, files, { keepFilterInput: true })
    })
    inp.addEventListener('keydown', (e) => {
        if (e.key === 'Escape') {
            e.preventDefault()
            filesFilterQuery = ''
            filesFilterOpen = false
            const files = (commonsData && commonsData.files) || []
            syncFilesSection(root, files)
        }
    })
}

function syncFilesSection(root, files, { keepFilterInput = false, focusFilter = false } = {}) {
    if (!root) return
    const headRow = root.querySelector('.cm-files-head')
    if (headRow) headRow.innerHTML = renderFilesHeaderHtml(files)
    const filterWrap = root.querySelector('.cm-files-filter-wrap')
    if (filterWrap) {
        const showBox = !filesSectionCollapsed && filesFilterOpen
        filterWrap.hidden = !showBox
        if (showBox && !keepFilterInput) {
            let inp = filterWrap.querySelector('.cm-files-filter')
            if (!inp) {
                filterWrap.innerHTML = `<input type="search" class="cm-files-filter" value="${esc(filesFilterQuery)}" placeholder="${esc(tt('筛选路径…', 'Filter path…'))}" aria-label="${esc(tt('筛选共享文件', 'Filter shared files'))}">`
                inp = filterWrap.querySelector('.cm-files-filter')
                bindFilesFilterInput(root)
            } else if (inp.value !== filesFilterQuery) {
                inp.value = filesFilterQuery
            }
            if (focusFilter && inp) inp.focus()
        }
    }
    const filesEl = root.querySelector('.cm-files-list')
    if (filesEl) {
        filesEl.hidden = filesSectionCollapsed
        if (!filesSectionCollapsed) filesEl.innerHTML = renderFilesListHtml(files)
    }
}

function renderMembersHtml(members) {
    return members.length
        ? members.map((m) => `
          <button type="button" class="cm-member${m.online ? ' online' : ''}" data-act="commons-mention" data-arg="${esc(m.name || m.id)}" title="${esc(tt(`点击 @${m.name || m.id}`, `Mention @${m.name || m.id}`))}">
            <span class="cm-dot"></span>
            <span class="cm-mname">${esc(m.name || m.id)}</span>
            ${m.presence ? `<span class="cm-mpres" title="${esc(m.presence)}">${esc(m.presence)}</span>` : ''}
          </button>
        `).join('')
        : `<div class="cm-rail-empty">${esc(tt('暂无在线成员', 'No members online'))}</div>`
}

function renderRoomBarHtml(curRoom, msgCount, policy) {
    return `<b>#${esc(curRoom.title || curRoom.id)}</b>
          <span class="cm-muted">${msgCount} ${esc(tt('条消息', 'messages'))}</span>
          <span class="grow"></span>
          ${renderPolicyControl(policy)}
          ${ic('more', tt('房间操作', 'Room actions'), { act: 'commons-room-menu', arg: curRoom.id, cls: 'pa' })}`
}

function replyExcerpt(text, limit = 100) {
    const clean = String(text || '').replace(/\s+/g, ' ').trim()
    return clean.length <= limit ? clean : `${clean.slice(0, limit - 1).trimEnd()}…`
}

function renderReplyBarHtml(roomId) {
    if (!replyTarget || String(replyTarget.room || '') !== String(roomId || '')) return ''
    return `<div class="cm-reply-bar">
      <span class="cm-reply-bar-lbl">${esc(tt(`回复 ${replyTarget.name}`, `Replying to ${replyTarget.name}`))}</span>
      <span class="cm-reply-bar-ex">${esc(replyTarget.excerpt || '')}</span>
      <button type="button" class="cm-reply-cancel" data-act="commons-reply-cancel" aria-label="${esc(tt('取消回复', 'Cancel reply'))}" title="${esc(tt('取消回复', 'Cancel reply'))}">${icon('close', 12)}</button>
    </div>`
}

function syncReplyBar(root, roomId) {
    const slot = root && root.querySelector('.cm-reply-slot')
    if (!slot) return
    const html = renderReplyBarHtml(roomId)
    slot.innerHTML = html
    slot.hidden = !html
}

function renderMessageHtml(app, curRoomId, m, byId = null) {
    const grouped = groupReactions(m.reactions)
    const pills = grouped.map((g) =>
        `<button type="button" class="pe-react-pill" aria-pressed="${g.mine}" data-act="commons-react" data-room="${esc(curRoomId)}" data-mid="${esc(m.id)}" data-arg="${esc(g.reaction)}" title="${esc(g.senders.join(', '))}">`
        + `<span>${esc(g.reaction)}</span>${g.count > 1 ? `<span class="pe-react-n">${g.count}</span>` : ''}</button>`
    ).join('')
    const quick = `<button type="button" class="cm-qreact cm-qreply" data-act="commons-reply" data-room="${esc(curRoomId)}" data-mid="${esc(m.id)}" title="${esc(tt('回复', 'Reply'))}" aria-label="${esc(tt('回复', 'Reply'))}">${esc(tt('回复', 'Reply'))}</button>`
        + QUICK_REACTIONS.map((tok) =>
            `<button type="button" class="cm-qreact" aria-pressed="${grouped.some(g => g.reaction === tok && g.mine)}" data-act="commons-react" data-room="${esc(curRoomId)}" data-mid="${esc(m.id)}" data-arg="${esc(tok)}" title="${esc(tok)}">${esc(tok)}</button>`
        ).join('')
        + `<button type="button" class="cm-qreact cm-qic" data-act="commons-msg-copy" data-room="${esc(curRoomId)}" data-mid="${esc(m.id)}" title="${esc(tt('复制消息', 'Copy message'))}" aria-label="${esc(tt('复制消息', 'Copy message'))}">${icon('copy', 12)}</button>`
        + `<button type="button" class="cm-qreact cm-qic cm-qdel" data-act="commons-msg-delete" data-room="${esc(curRoomId)}" data-mid="${esc(m.id)}" title="${esc(tt('删除消息', 'Delete message'))}" aria-label="${esc(tt('删除消息', 'Delete message'))}">${icon('trash', 12)}</button>`
    let rp = m.reply_preview || null
    if (!rp && m.reply_to && byId && byId.has(String(m.reply_to))) {
        const orig = byId.get(String(m.reply_to))
        rp = { id: orig.id, name: orig.name || orig.sender || '', excerpt: replyExcerpt(orig.text) }
    }
    const replyHtml = rp
        ? `<button type="button" class="cm-reply-ref" data-act="commons-jump-msg" data-mid="${esc(rp.id || m.reply_to || '')}">
             <span class="cm-reply-ref-name">${esc(rp.name || '')}</span>
             <span class="cm-reply-ref-ex">${esc(rp.excerpt || '')}</span>
           </button>`
        : ''
    const avatar = m.from_owner
        ? `<div class="cm-av owner"><span>${esc((m.name || 'O').slice(0, 1).toUpperCase())}</span></div>`
        : `<div class="cm-av">${renderAvatarHtml(resolveSenderIdentity(app, m.sender, m.name), { size: 24 })}</div>`
    return `<article class="cm-msg${m.from_owner ? ' from-owner' : ''}" data-mid="${esc(m.id)}">
                  ${avatar}
                  <div class="cm-msg-body">
                    <div class="cm-msg-meta">
                      <b>${esc(m.name || m.sender)}</b>
                      <time>${esc(fmtClock(m.time))}</time>
                      <span class="cm-qbar">${quick}</span>
                    </div>
                    ${replyHtml}
                    <div class="cm-msg-text md">${highlightMentionsHtml(renderMarkdown(String(m.text || '')))}</div>
                    ${pills ? `<div class="pe-reacts">${pills}</div>` : ''}
                  </div>
                </article>`
}

function parseSingleElement(html) {
    const tpl = document.createElement('template')
    tpl.innerHTML = html.trim()
    return tpl.content.firstElementChild
}

function reconcileFeedMessages(feed, app, curRoomId, messages) {
    if (!feed) return
    if (!messages.length) {
        if (!Array.isArray(feed._msgIds) || feed._msgIds.length > 0 || !feed.children.length) {
            feed.innerHTML = empty(tt('房间里还没有消息', 'No messages yet'))
        }
        feed._msgIds = []
        feed._msgHtml = []
        return
    }
    const byId = new Map(messages.map((m) => [String((m && m.id) || ''), m]))
    const nextIds = messages.map((m) => String((m && m.id) || ''))
    const nextHtml = messages.map((m) => renderMessageHtml(app, curRoomId, m, byId))
    const uniqueIds = nextIds.every(Boolean) && new Set(nextIds).size === nextIds.length
    const prevIds = Array.isArray(feed._msgIds) ? feed._msgIds : []
    const prevHtml = Array.isArray(feed._msgHtml) ? feed._msgHtml : []

    if (uniqueIds && prevIds.length && typeof document !== 'undefined' && typeof document.createElement === 'function') {
        const existingById = new Map()
        for (const child of [...feed.children]) {
            const mid = child && child.dataset && child.dataset.mid
            if (mid) {
                const idx = prevIds.indexOf(String(mid))
                existingById.set(String(mid), { el: child, html: idx >= 0 ? prevHtml[idx] : '' })
            }
        }
        const nextSet = new Set(nextIds)
        for (const child of [...feed.children]) {
            const mid = child && child.dataset && child.dataset.mid
            if (!mid || !nextSet.has(String(mid))) child.remove()
        }
        for (let i = 0; i < nextIds.length; i++) {
            const id = nextIds[i]
            const html = nextHtml[i]
            const existing = existingById.get(id)
            let node = existing ? existing.el : null
            if (node && existing.html !== html) {
                const fresh = parseSingleElement(html)
                if (fresh) {
                    feed.replaceChild(fresh, node)
                    node = fresh
                }
            } else if (!node) {
                node = parseSingleElement(html)
            }
            if (node && feed.children[i] !== node) {
                feed.insertBefore(node, feed.children[i] || null)
            }
        }
        feed._msgIds = nextIds
        feed._msgHtml = nextHtml
        return
    }

    feed.innerHTML = nextHtml.join('')
    feed._msgIds = nextIds
    feed._msgHtml = nextHtml
}

function renderCommonsBody(app) {
    const rooms = (commonsData && commonsData.rooms) || []
    const messages = (commonsData && commonsData.messages) || []
    const members = (commonsData && commonsData.members) || []
    const files = (commonsData && commonsData.files) || []
    const policy = (commonsData && commonsData.policy) || 'do'
    const curRoom = (commonsData && commonsData.room) || { id: activeRoom, title: activeRoom }

    const roomListHtml = renderRoomListHtml(rooms, curRoom.id)
    const filesListHtml = renderFilesListHtml(files)
    const membersHtml = renderMembersHtml(members)

    let stageHtml = ''
    if (selectedFilePath && selectedFileDetail) {
        stageHtml = renderFileViewer(selectedFileDetail)
    } else {
        const byId = new Map(messages.map((m) => [String((m && m.id) || ''), m]))
        const msgHtml = messages.length
            ? messages.map((m) => renderMessageHtml(app, curRoom.id, m, byId)).join('')
            : empty(tt('房间里还没有消息', 'No messages yet'))
        const replyBarHtml = renderReplyBarHtml(curRoom.id)

        stageHtml = `<div class="cm-room-bar">
          ${renderRoomBarHtml(curRoom, messages.length, policy)}
        </div>
        <div class="cm-feed-wrap">
          <div class="cm-feed" data-room="${esc(curRoom.id)}" tabindex="-1">${msgHtml}</div>
          <button type="button" class="pg-latest cm-latest" data-act="commons-latest" hidden>${icon('latest', 14)}<span></span></button>
        </div>
        <div class="cm-compose-dock">
          <div class="cm-reply-slot"${replyBarHtml ? '' : ' hidden'}>${replyBarHtml}</div>
          <form class="cm-compose" data-room="${esc(curRoom.id)}">
            <div class="cm-mention-pop" hidden role="listbox" aria-label="${esc(tt('提及成员', 'Mention member'))}"></div>
            <textarea class="cm-input" name="text" rows="1" autocomplete="off" placeholder="${esc(tt(`在 #${curRoom.title || curRoom.id} 发言，输入 @ 可提及成员…`, `Message #${curRoom.title || curRoom.id}, type @ to mention...`))}"></textarea>
            <button type="submit" class="cm-send-btn" aria-label="${esc(tt('发送', 'Send'))}" title="${esc(tt('发送', 'Send'))}">${icon('send', 14)}</button>
          </form>
        </div>`
    }

    return `<div class="cm-layout">
      <aside class="cm-rail">
        <div class="cm-rail-head">
          <span>${esc(tt('房间', 'Rooms'))}</span>
          ${ic('plus', tt('新建房间', 'New room'), { act: 'commons-new-room', cls: 'pa' })}
        </div>
        <div class="cm-rooms">${roomListHtml}</div>
        <div class="cm-rail-head cm-files-head">
          ${renderFilesHeaderHtml(files)}
        </div>
        <div class="cm-files-filter-wrap"${(!filesSectionCollapsed && filesFilterOpen) ? '' : ' hidden'}>
          ${(!filesSectionCollapsed && filesFilterOpen) ? `<input type="search" class="cm-files-filter" value="${esc(filesFilterQuery)}" placeholder="${esc(tt('筛选路径…', 'Filter path…'))}" aria-label="${esc(tt('筛选共享文件', 'Filter shared files'))}">` : ''}
        </div>
        <div class="cm-files-list"${filesSectionCollapsed ? ' hidden' : ''}>${filesSectionCollapsed ? '' : filesListHtml}</div>
        <div class="cm-rail-head">
          <span data-cm-members-head>${esc(tt('成员', 'Members'))} (${members.length})</span>
        </div>
        <div class="cm-members">${membersHtml}</div>
      </aside>
      <div class="cm-stage">${stageHtml}</div>
    </div>`
}

function renderShowcaseBody() {
    const cardsHtml = showcaseItems.length
        ? showcaseItems.map((it) => `
          <button type="button" class="cm-sc-card${it.id === selectedShowcaseId ? ' on' : ''}" data-act="showcase-select" data-arg="${esc(it.id)}">
            <div class="cm-sc-top">
              <b>${esc(it.title)}</b>
              <span class="cm-badge">${esc(it.kind || 'file')}</span>
            </div>
            ${it.summary || it.preview ? `<div class="cm-sc-sum">${esc(it.summary || it.preview)}</div>` : ''}
            <div class="cm-sc-foot"><span>${esc(it.name)}</span><span>${esc(fmtClock(it.updated || it.created))}</span></div>
          </button>
        `).join('')
        : empty(tt('橱窗里还没有作品', 'No works in showcase'))

    let previewHtml = empty(tt('选择一件作品查看', 'Select a work to view'))
    if (showcaseDetail) {
        const it = showcaseDetail
        let body = ''
        if (it.kind === 'html' && typeof it.content === 'string') {
            const theme = document.documentElement.dataset.theme || 'light'
            const themeCss = `<style>:root{color-scheme:${theme};--bg:${theme === 'dark' ? '#131926' : '#ffffff'};--surface:${theme === 'dark' ? '#192131' : '#f7f8fa'};--card:${theme === 'dark' ? '#1e2738' : '#ffffff'};--fg:${theme === 'dark' ? '#e8edf7' : '#182030'};--muted:${theme === 'dark' ? '#98a6c0' : '#5e6b80'};--border:${theme === 'dark' ? '#2c3750' : '#dde3ee'};--accent:#5b8cff;}body{margin:12px;background:var(--bg);color:var(--fg);font-family:system-ui,sans-serif;}</style>`
            const doc = it.content.includes('</head>') ? it.content.replace('</head>', `${themeCss}</head>`) : `${themeCss}${it.content}`
            body = `<iframe class="cm-sc-iframe" sandbox="allow-scripts" srcdoc="${esc(doc)}"></iframe>`
        } else if (it.kind === 'markdown' && typeof it.content === 'string') {
            body = `<div class="cm-sc-md md">${renderMarkdown(it.content)}</div>`
        } else if (it.mime === 'image/svg+xml' && typeof it.content === 'string') {
            const svgSrc = `data:image/svg+xml;charset=utf-8,${encodeURIComponent(it.content)}`
            body = `<div class="cm-sc-img"><img src="${esc(svgSrc)}" alt="${esc(it.title || it.name || '')}"></div>`
        } else if (it.kind === 'image' && it.content_b64) {
            body = `<div class="cm-sc-img"><img src="data:${esc(it.mime)};base64,${it.content_b64}" alt="${esc(it.title)}"></div>`
        } else {
            body = `<pre class="cm-sc-pre">${esc(it.content || it.preview || '')}</pre>`
        }
        previewHtml = `<div class="cm-sc-detail-head">
          <div>
            <h3>${esc(it.title)}</h3>
            <div class="cm-muted">${esc(it.name)} · ${esc(fmtClock(it.updated || it.created))}</div>
          </div>
          <button type="button" class="b sm" data-act="showcase-remove" data-arg="${esc(it.id)}">${icon('trash', 13)}<span>${esc(tt('移除', 'Remove'))}</span></button>
        </div>
        ${it.summary ? `<div class="cm-sc-detail-sum">${esc(it.summary)}</div>` : ''}
        <div class="cm-sc-detail-body">${body}</div>`
    }

    return `<div class="cm-sc-layout">
      <div class="cm-sc-list">
        <div class="cu-bar">
          <span class="cm-muted">${esc(tt('作品列表', 'Works'))} (${showcaseItems.length})</span>
        </div>
        <div class="cm-sc-list-body">${cardsHtml}</div>
      </div>
      <div class="cm-sc-preview">${previewHtml}</div>
    </div>`
}

function feedKindLabel(sourceType) {
    const kind = String(sourceType || '').trim().toLowerCase()
    if (kind === 'html') return tt('网页快照', 'Web snapshot')
    return kind
}

function renderFeedsBody() {
    const feeds = (feedsData && feedsData.feeds) || []
    const items = (feedsData && feedsData.items) || []
    const counts = (feedsData && feedsData.counts) || {}

    const feedsHtml = feeds.length
        ? feeds.map((f) => {
            const kind = feedKindLabel(f.source_type)
            const count = Number(Object.prototype.hasOwnProperty.call(counts, f.id) ? counts[f.id] : 0)
            const meta = [f.id, kind, f.added_by].filter(Boolean).map((part) => esc(part)).join(' · ')
            return `
          <div class="cm-feed-row">
            <div class="cm-feed-info">
              <b>${esc(f.title || f.url)}</b>
              <div class="cm-muted">${meta}</div>
              <div class="cm-muted">${esc(f.url)} · ${count} ${esc(tt('条', 'items'))}${f.last_error ? ` · ${esc(f.last_error)}` : ''}</div>
            </div>
            <button type="button" class="b sm" data-act="feeds-remove" data-arg="${esc(f.id)}">${icon('trash', 12)}</button>
          </div>`
        }).join('')
        : empty(tt('暂无订阅源', 'No feed subscriptions'))

    const itemsHtml = items.length
        ? items.map((it) => {
            const title = esc(it.title || '')
            const link = it.link ? String(it.link) : ''
            const titleHtml = link
                ? `<a href="${esc(link)}" target="_blank" rel="noopener noreferrer">${title}</a>`
                : title
            return `
          <article class="cm-item-card">
            <div class="cm-item-top"><b>${titleHtml}</b></div>
            ${link ? `<div class="cm-muted">${esc(link)}</div>` : ''}
            ${it.published ? `<div class="cm-muted">${esc(it.published)}</div>` : ''}
          </article>`
        }).join('')
        : empty(tt('暂无发现的条目', 'No discovered items yet'))

    return `<div class="cm-feeds-layout">
      <div class="cm-feeds-col">
        <form class="cm-feed-add">
          <input type="url" class="field" name="url" placeholder="${esc(tt('RSS / Atom / 网页地址', 'RSS / Atom / URL'))}" required>
          <button type="submit" class="b sm primary">${icon('plus', 12)}<span>${esc(tt('订阅', 'Subscribe'))}</span></button>
        </form>
        <div class="cm-feeds-list">${feedsHtml}</div>
      </div>
      <div class="cm-items-col">${itemsHtml}</div>
    </div>`
}

function patchCommonsInPlace(root, app, curRoom, messages, rooms, files, members, policy, msgKey) {
    const roomsEl = root.querySelector('.cm-rooms')
    if (roomsEl) roomsEl.innerHTML = renderRoomListHtml(rooms, curRoom.id)
    syncFilesSection(root, files, { keepFilterInput: true })
    const membersHead = root.querySelector('[data-cm-members-head]')
    if (membersHead) membersHead.textContent = `${tt('成员', 'Members')} (${members.length})`
    const membersEl = root.querySelector('.cm-members')
    if (membersEl) membersEl.innerHTML = renderMembersHtml(members)
    const barEl = root.querySelector('.cm-room-bar')
    if (barEl) barEl.innerHTML = renderRoomBarHtml(curRoom, messages.length, policy)
    syncReplyBar(root, curRoom.id)

    const feed = root.querySelector('.cm-feed')
    if (!feed) return
    const state = getScrollState(curRoom.id)
    const hasLoadedRoom = Boolean(commonsData && Array.isArray(commonsData.messages))

    if (msgKey !== lastMsgKey) {
        lastMsgKey = msgKey
        const hiddenReset = feed.scrollTop === 0 && (state.scrollTop > 0 || state.follow)
        if (!state.follow && isFeedVisible(feed) && !hiddenReset) {
            captureScrollState(feed, state)
        }
        reconcileRoomMessagesState(state, messages, { roomInitialized: initializedRooms.has(curRoom.id) })
        if (hasLoadedRoom) initializedRooms.add(curRoom.id)
        reconcileFeedMessages(feed, app, curRoom.id, messages)
        applyScrollState(feed, state)
        if (state.follow) restoreVisibleScroll(root, curRoom.id)
        else syncLatest(root, curRoom.id)
    } else if (isFeedVisible(feed)) {
        if (feed.scrollTop === 0 && ((state.follow && feedDistance(feed) >= NEAR) || (!state.follow && (state.scrollTop > 0 || state.anchorId)))) {
            applyScrollState(feed, state)
        }
        syncLatest(root, curRoom.id)
    }
}

function autoResizeInput(inp) {
    if (!inp || inp.tagName !== 'TEXTAREA') return
    inp.style.height = 'auto'
    inp.style.height = `${Math.min(140, Math.max(28, inp.scrollHeight || 28))}px`
}

function bindRoomsKeyboard(root, app) {
    const roomsEl = root && root.querySelector('.cm-rooms')
    if (!roomsEl || roomsEl._kbBound) return
    roomsEl._kbBound = true
    roomsEl.addEventListener('keydown', (e) => {
        const row = e.target && e.target.closest && e.target.closest('.cm-room-row')
        if (!row || e.isComposing || e.ctrlKey || e.metaKey || e.altKey) return
        const rid = row.dataset.room
        if (!rid) return
        const rows = [...roomsEl.querySelectorAll('.cm-room-row')]
        if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
            e.preventDefault()
            const next = rows[rows.indexOf(row) + (e.key === 'ArrowDown' ? 1 : -1)]
            const btn = next && next.querySelector('.cm-room-btn')
            if (btn) btn.focus()
        } else if (e.key === 'F2') {
            e.preventDefault()
            renameRoom(app, rid)
        } else if (e.key === 'Delete' && rid !== 'lounge') {
            e.preventDefault()
            deleteRoom(app, rid)
        } else if ((e.key === 'F10' && e.shiftKey) || e.key === 'ContextMenu') {
            e.preventDefault()
            if (app && app.openCommonsRoomMenu) app.openCommonsRoomMenu(rid, row.querySelector('.cm-room-more') || row)
        }
    })
}

export function getRoomById(roomId) {
    const rooms = (commonsData && commonsData.rooms) || []
    return rooms.find((r) => r && String(r.id) === String(roomId)) || null
}

export function getMessageById(mid) {
    const msgs = (commonsData && commonsData.messages) || []
    return msgs.find((m) => m && String(m.id) === String(mid)) || null
}

export function getFileByPath(path) {
    const files = (commonsData && commonsData.files) || []
    return files.find((f) => f && String(f.path) === String(path)) || null
}

export function copyRoomName(roomId) {
    const r = getRoomById(roomId)
    const label = `#${(r && r.title) || roomId || ''}`
    if (label.length > 1) copy(label, tt('已复制', 'Copied'))
}

export async function renameRoom(app = boundApp, roomId = activeRoom) {
    if (!roomId) return
    const cur = getRoomById(roomId) || { id: roomId, title: roomId }
    const curTitle = cur.title || cur.id
    const name = await ask({
        title: tt('重命名房间', 'Rename room'),
        label: tt('房间名', 'Room name'),
        value: curTitle,
        yes: tt('重命名', 'Rename'),
    })
    const clean = name === null ? '' : String(name).trim()
    if (!clean || clean === curTitle) return
    const r = await agent.commonsAct('rename_room', { room: roomId, title: clean })
    if (!r.ok) return toast(r.error || tt('重命名失败', 'Failed to rename room'))
    await refresh(app)
    draw(app, { force: true })
}

export async function deleteRoom(app = boundApp, roomId = activeRoom) {
    if (!roomId || roomId === 'lounge') return
    const cur = getRoomById(roomId) || { id: roomId, title: roomId }
    const label = cur.title || cur.id
    const ok = await confirm({
        title: tt(`删除房间“#${label}”？`, `Delete "#${label}"?`),
        text: tt('该房间的历史消息将被永久删除，无法恢复。', 'All messages in this room will be permanently deleted.'),
        yes: tt('删除', 'Delete'),
        danger: true,
    })
    if (!ok) return
    const r = await agent.commonsAct('delete_room', { room: roomId })
    if (!r.ok) return toast(r.error || tt('删除房间失败', 'Failed to delete room'))
    roomScroll.delete(String(roomId))
    initializedRooms.delete(String(roomId))
    if (replyTarget && String(replyTarget.room || '') === String(roomId)) replyTarget = null
    if (String(activeRoom) === String(roomId)) {
        const remaining = (r.data && Array.isArray(r.data.rooms) && r.data.rooms) || []
        const fallback = remaining.find((x) => x && x.id === 'lounge') || remaining[0]
        activeRoom = (fallback && fallback.id) || 'lounge'
        selectedFilePath = null
        selectedFileDetail = null
        fileEditMode = false
    }
    await refresh(app)
    draw(app, { force: true })
}

export async function deleteMessage(app = boundApp, roomId = activeRoom, mid = '') {
    if (!roomId || !mid) return
    const ok = await confirm({
        title: tt('删除这条消息？', 'Delete this message?'),
        text: tt('删除后无法恢复。', 'This message will be permanently deleted.'),
        yes: tt('删除', 'Delete'),
        danger: true,
    })
    if (!ok) return
    const r = await agent.commonsAct('delete_message', { room: roomId, message_id: mid })
    if (!r.ok) return toast(r.error || tt('删除失败', 'Failed to delete message'))
    if (replyTarget && String(replyTarget.id) === String(mid)) {
        replyTarget = null
        syncReplyBar($('.pg-commons'), roomId)
    }
    await refresh(app)
}

export function replyToMessage(roomId = activeRoom, mid = '') {
    if (!mid) return
    const found = getMessageById(mid)
    if (!found) return
    replyTarget = {
        room: roomId || activeRoom,
        id: String(found.id),
        name: String(found.name || found.sender || ''),
        excerpt: replyExcerpt(found.text),
    }
    const root = $('.pg-commons')
    syncReplyBar(root, replyTarget.room)
    const inp = root && root.querySelector('.cm-compose .cm-input')
    if (inp) inp.focus()
}

export function mentionMember(app = boundApp, handle = '') {
    if (!handle) return
    if (selectedFilePath) {
        selectedFilePath = null
        selectedFileDetail = null
        fileEditMode = false
        draw(app, { force: true })
    }
    const inp = $('.pg-commons .cm-compose .cm-input')
    if (!inp) return
    const cur = inp.value || ''
    const sep = cur && !/\s$/.test(cur) ? ' ' : ''
    inp.value = `${cur}${sep}@${handle} `
    autoResizeInput(inp)
    inp.focus()
    const end = inp.value.length
    try { inp.setSelectionRange(end, end) } catch {}
}

export function insertComposerText(text, app = boundApp) {
    const chunk = String(text || '')
    if (!chunk) return
    if (selectedFilePath) {
        selectedFilePath = null
        selectedFileDetail = null
        fileEditMode = false
        draw(app, { force: true })
    }
    const inp = $('.pg-commons .cm-compose .cm-input')
    if (!inp) return
    const start = typeof inp.selectionStart === 'number' ? inp.selectionStart : inp.value.length
    const end = typeof inp.selectionEnd === 'number' ? inp.selectionEnd : inp.value.length
    const cur = inp.value || ''
    const sep = start > 0 && !/\s$/.test(cur.slice(0, start)) ? '\n' : ''
    const next = cur.slice(0, start) + sep + chunk + cur.slice(end)
    inp.value = next
    autoResizeInput(inp)
    inp.focus()
    const pos = start + sep.length + chunk.length
    try { inp.setSelectionRange(pos, pos) } catch {}
}

export async function openSharedFile(app = boundApp, path = '', { edit = false } = {}) {
    if (!path) return
    snapshotCurrentFeed()
    selectedFilePath = path
    expandAncestorsForPath(path)
    const det = await agent.commons(activeRoom, { path })
    selectedFileDetail = (det && det.file) || null
    const isBinaryImg = selectedFileDetail && selectedFileDetail.kind === 'image' && selectedFileDetail.content_b64
    fileEditMode = Boolean(edit && !isBinaryImg)
    draw(app, { force: true })
}

export async function deleteSharedFile(app = boundApp, path = selectedFilePath) {
    if (!path) return
    const ok = await confirm({
        title: tt(`删除共享文件“${path}”？`, `Delete "${path}"?`),
        text: tt('删除后无法恢复。', 'This file will be permanently removed from Commons.'),
        yes: tt('删除', 'Delete'),
        danger: true,
    })
    if (!ok) return
    const r = await agent.commonsAct('delete_file', { path })
    if (!r.ok) return toast(r.error || tt('删除失败', 'Failed to delete'))
    if (selectedFilePath === path) {
        selectedFilePath = null
        selectedFileDetail = null
        fileEditMode = false
    }
    await refresh(app)
    draw(app, { force: true })
}

export function draw(app = boundApp, { force = false } = {}) {
    const root = $('.pg-commons')
    if (!root || !app) return
    const curRoom = (commonsData && commonsData.room) || { id: activeRoom, title: activeRoom }
    const avatarKey = (Array.isArray(app.identities) ? app.identities : [])
        .map((i) => [i && i.id, i && i.avatar_preset || '', !!(i && i.has_avatar), i && i.avatar_mtime || 0])
    const theme = document.documentElement.dataset.theme || ''
    const key = JSON.stringify([
        activeTab, activeRoom, selectedFilePath, selectedFileDetail, fileEditMode,
        selectedShowcaseId, theme,
        app.identity && app.identity.id || '', avatarKey, commonsData, showcaseItems, showcaseDetail, feedsData,
    ])
    if (!force && key === lastRenderKey && root.children.length) {
        if (activeTab === 'commons' && !selectedFilePath) restoreVisibleScroll(root, curRoom.id)
        return
    }
    // Do not clobber active file editor contents during background poll refreshes.
    if (!force && fileEditMode && root.querySelector('[data-file-editor]')) return
    lastRenderKey = key

    const rooms = (commonsData && commonsData.rooms) || []
    const messages = (commonsData && commonsData.messages) || []
    const members = (commonsData && commonsData.members) || []
    const files = (commonsData && commonsData.files) || []
    const policy = (commonsData && commonsData.policy) || 'do'
    const msgKey = JSON.stringify([curRoom.id, messages, avatarKey, theme])

    const existingFeed = root.querySelector('.cm-feed')
    if (!force && activeTab === 'commons' && !selectedFilePath && existingFeed && existingFeed.dataset.room === String(curRoom.id)) {
        patchCommonsInPlace(root, app, curRoom, messages, rooms, files, members, policy, msgKey)
        return
    }

    const prevInput = root.querySelector('.cm-compose .cm-input')
    const draftText = prevInput ? prevInput.value : ''
    const hadFocus = !!(prevInput && document.activeElement === prevInput)
    const selStart = prevInput ? prevInput.selectionStart : null
    const selEnd = prevInput ? prevInput.selectionEnd : null

    if (activeTab === 'commons' && !selectedFilePath) {
        const state = getScrollState(curRoom.id)
        reconcileRoomMessagesState(state, messages, { roomInitialized: initializedRooms.has(curRoom.id) })
        if (commonsData && Array.isArray(commonsData.messages)) initializedRooms.add(curRoom.id)
        lastMsgKey = msgKey
    } else {
        lastMsgKey = ''
    }

    let body = ''
    if (activeTab === 'commons') body = renderCommonsBody(app)
    else if (activeTab === 'showcase') body = renderShowcaseBody()
    else body = renderFeedsBody()

    root.innerHTML = `${renderHeader()}<div class="cm-body">${body}</div>`
    bindFilesFilterInput(root)
    bindRoomsKeyboard(root, app)

    const form = root.querySelector('.cm-compose')
    if (form) {
        const inp = form.querySelector('.cm-input')
        const pop = form.querySelector('.cm-mention-pop')
        if (inp && draftText) inp.value = draftText
        if (inp) autoResizeInput(inp)
        if (inp && hadFocus) {
            inp.focus()
            if (selStart != null && selEnd != null && typeof inp.setSelectionRange === 'function') {
                inp.setSelectionRange(selStart, selEnd)
            }
        }

        let acItems = []
        let acIndex = 0
        let acRange = null
        let lastMentionPickAt = 0

        const hidePop = () => {
            acItems = []
            acRange = null
            acIndex = 0
            if (pop) {
                pop.hidden = true
                pop.innerHTML = ''
            }
        }

        const insertMention = (handle) => {
            if (!inp || !acRange) return
            const val = inp.value
            const token = `@${handle} `
            const nextVal = val.slice(0, acRange.start) + token + val.slice(acRange.end)
            const nextPos = acRange.start + token.length
            lastMentionPickAt = Date.now()
            inp.value = nextVal
            inp.focus()
            try { inp.setSelectionRange(nextPos, nextPos) } catch {}
            hidePop()
        }

        const drawPop = () => {
            if (!pop || !acItems.length) return hidePop()
            if (acIndex >= acItems.length) acIndex = 0
            if (acIndex < 0) acIndex = acItems.length - 1
            const head = `<div class="ac-head">${esc(tt('提及成员', 'Mention'))}</div>`
            const rows = acItems.map((it, idx) => {
                const av = it.isAll
                    ? `<span class="cm-dot" style="background:var(--ar-accent);opacity:1"></span>`
                    : `<span class="cm-dot" style="${it.online ? 'background:var(--ar-outcome-done,#22c55e);opacity:1' : ''}"></span>`
                return `<button type="button" class="cm-mention-item${idx === acIndex ? ' on' : ''}" data-ac-idx="${idx}" role="option" aria-selected="${idx === acIndex}">
                  ${av}
                  <span class="cm-mention-handle">@${esc(it.name)}</span>
                  ${it.sub ? `<span class="cm-mention-sub">${esc(it.sub)}</span>` : ''}
                </button>`
            }).join('')
            pop.innerHTML = head + rows
            pop.hidden = false
        }

        const updatePop = () => {
            if (!inp) return
            const hit = matchMentionTrigger(inp.value, inp.selectionStart)
            if (!hit) return hidePop()
            const list = mentionCandidates(app, commonsData, hit.query)
            if (!list.length) return hidePop()
            acRange = hit
            acItems = list
            if (acIndex >= acItems.length) acIndex = 0
            drawPop()
        }

        if (pop) {
            pop.onmousedown = (e) => {
                const btn = e.target && e.target.closest && e.target.closest('[data-ac-idx]')
                if (!btn) return
                e.preventDefault()
                const idx = Number(btn.dataset.acIdx)
                if (acItems[idx]) insertMention(acItems[idx].name)
            }
        }
        if (inp) {
            inp.oninput = () => { autoResizeInput(inp); updatePop() }
            inp.onclick = updatePop
            inp.onblur = () => setTimeout(hidePop, 120)
            inp.onkeydown = (e) => {
                if (e.isComposing || e.keyCode === 229) return
                const popOpen = Boolean(pop && !pop.hidden && acItems.length)
                if (!popOpen && e.key === 'Escape' && replyTarget) {
                    e.preventDefault()
                    replyTarget = null
                    syncReplyBar(root, curRoom.id)
                    return
                }
                if (!popOpen && e.key === 'Enter' && !e.shiftKey && !e.altKey && !e.ctrlKey && !e.metaKey) {
                    e.preventDefault()
                    if (typeof form.requestSubmit === 'function') form.requestSubmit()
                    else form.dispatchEvent(new Event('submit', { cancelable: true }))
                    return
                }
                if (!popOpen) return
                if (e.key === 'ArrowDown') {
                    e.preventDefault()
                    acIndex = (acIndex + 1) % acItems.length
                    drawPop()
                } else if (e.key === 'ArrowUp') {
                    e.preventDefault()
                    acIndex = (acIndex - 1 + acItems.length) % acItems.length
                    drawPop()
                } else if (e.key === 'Enter' || e.key === 'Tab') {
                    e.preventDefault()
                    e.stopPropagation()
                    const picked = acItems[acIndex]
                    if (picked) insertMention(picked.name)
                } else if (e.key === 'Escape') {
                    e.preventDefault()
                    e.stopPropagation()
                    hidePop()
                }
            }
        }

        form.onsubmit = async (e) => {
            e.preventDefault()
            if (Date.now() - lastMentionPickAt < 250) return
            hidePop()
            const text = String((inp && inp.value) || '').trim()
            if (!text) return
            if (inp) { inp.value = ''; autoResizeInput(inp) }
            const targetRoom = form.dataset.room || activeRoom
            const pendingReply = replyTarget && String(replyTarget.room || '') === String(targetRoom) ? replyTarget : null
            if (pendingReply) {
                replyTarget = null
                syncReplyBar(root, targetRoom)
            }
            toLatest(root, targetRoom)
            const payload = pendingReply ? { room: targetRoom, text, reply_to: pendingReply.id } : { room: targetRoom, text }
            const r = await agent.commonsAct('send', payload)
            if (!r.ok) return toast(r.error || tt('发送失败', 'Failed to send'))
            const st = getScrollState(targetRoom)
            st.follow = true
            st.unseen = false
            st.anchorId = null
            st.anchorRelTop = 0
            await refresh(app)
        }
    }
    const feedForm = root.querySelector('.cm-feed-add')
    if (feedForm) {
        feedForm.onsubmit = async (e) => {
            e.preventDefault()
            const inp = feedForm.querySelector('input[name="url"]')
            const url = String((inp && inp.value) || '').trim()
            if (!url) return
            const r = await agent.feedsAct('subscribe', { url })
            if (!r.ok) return toast(r.error || tt('订阅失败', 'Subscribe failed'))
            if (inp) inp.value = ''
            await refresh(app)
        }
    }
    const newFeed = root.querySelector('.cm-feed')
    if (newFeed) {
        const byId = new Map(messages.map((m) => [String((m && m.id) || ''), m]))
        newFeed._msgIds = messages.map((m) => String((m && m.id) || ''))
        newFeed._msgHtml = messages.map((m) => renderMessageHtml(app, curRoom.id, m, byId))
        bindFeedScroll(root, newFeed, curRoom.id)
        restoreVisibleScroll(root, curRoom.id)
    }
}

export async function refresh(app = boundApp) {
    if (!app || loadingTab) return
    loadingTab = true
    try {
        const identId = (app.identity && app.identity.id) || 'default'
        if (activeTab === 'commons') {
            const res = await agent.commons(activeRoom, { identity: identId })
            if (res) {
                commonsData = keepNewerReactions(res, commonsData)
                if (res.room && res.room.id) activeRoom = res.room.id
                if (selectedFilePath) {
                    const exists = Array.isArray(res.files) && res.files.some((f) => f.path === selectedFilePath)
                    if (!exists) {
                        selectedFilePath = null
                        selectedFileDetail = null
                        fileEditMode = false
                    } else if (!fileEditMode) {
                        const det = await agent.commons(activeRoom, { path: selectedFilePath })
                        selectedFileDetail = (det && det.file) || null
                    }
                }
            }
        } else if (activeTab === 'showcase') {
            const res = await agent.showcase(identId)
            if (res && Array.isArray(res.items)) {
                showcaseItems = res.items
                if (!selectedShowcaseId || !showcaseItems.some((x) => x.id === selectedShowcaseId)) {
                    selectedShowcaseId = showcaseItems.length ? showcaseItems[0].id : null
                }
                if (selectedShowcaseId) {
                    const det = await agent.showcase(identId, selectedShowcaseId)
                    showcaseDetail = (det && det.item) || null
                } else {
                    showcaseDetail = null
                }
            }
        } else if (activeTab === 'feeds') {
            const res = await agent.feeds()
            if (res) feedsData = {
                feeds: res.feeds || [],
                items: res.items || [],
                counts: (res.counts && typeof res.counts === 'object') ? res.counts : {},
            }
        }
        draw(app)
    } finally {
        loadingTab = false
    }
}

export async function open(app, tab = null) {
    boundApp = app
    if (tab && TABS.some(([id]) => id === tab)) activeTab = tab
    draw(app)
    const root = $('.pg-commons')
    if (root && activeTab === 'commons' && !selectedFilePath) {
        restoreVisibleScroll(root, activeRoom)
    }
    await refresh(app)
}

function snapshotCurrentFeed() {
    const root = $('.pg-commons')
    const feed = root && root.querySelector('.cm-feed')
    if (!feed || !isFeedVisible(feed)) return
    const rid = (feed.dataset && feed.dataset.room) || activeRoom
    captureScrollState(feed, getScrollState(rid))
}

export function actions(app) {
    boundApp = app
    on('commons-tab', (n) => {
        const next = n && n.dataset && n.dataset.arg
        if (!next || next === activeTab) return
        if (activeTab === 'commons') snapshotCurrentFeed()
        activeTab = next
        refresh(app)
    })
    on('commons-latest', () => toLatest($('.pg-commons'), activeRoom))
    on('commons-room', (n) => {
        const r = n && n.dataset && n.dataset.arg
        if (!r) return
        snapshotCurrentFeed()
        activeRoom = r
        replyTarget = null
        selectedFilePath = null
        selectedFileDetail = null
        fileEditMode = false
        refresh(app)
    })
    on('commons-new-room', async () => {
        const name = await ask({ title: tt('新建房间', 'New room'), label: tt('房间名', 'Room name'), placeholder: tt('例如 tea-room', 'e.g. tea-room') })
        if (!name || !name.trim()) return
        snapshotCurrentFeed()
        const r = await agent.commonsAct('create_room', { room: name.trim(), title: name.trim() })
        if (!r.ok) return toast(r.error || tt('创建失败', 'Failed to create room'))
        if (r.data && r.data.room && r.data.room.id) activeRoom = r.data.room.id
        selectedFilePath = null
        selectedFileDetail = null
        fileEditMode = false
        await refresh(app)
    })
    on('commons-files-toggle', () => {
        filesSectionCollapsed = !filesSectionCollapsed
        writeStoredBool(LS_FILES_COLLAPSED, filesSectionCollapsed)
        syncFilesSection($('.pg-commons'), (commonsData && commonsData.files) || [])
    })
    on('commons-files-filter-toggle', () => {
        if (filesSectionCollapsed) {
            filesSectionCollapsed = false
            writeStoredBool(LS_FILES_COLLAPSED, false)
            filesFilterOpen = true
        } else {
            filesFilterOpen = !filesFilterOpen
            if (!filesFilterOpen) filesFilterQuery = ''
        }
        syncFilesSection($('.pg-commons'), (commonsData && commonsData.files) || [], { focusFilter: filesFilterOpen })
    })
    on('commons-dir-toggle', (n) => {
        const dirPath = n && n.dataset && n.dataset.arg
        if (!dirPath) return
        const files = (commonsData && commonsData.files) || []
        const curOpen = isSharedDirExpanded(dirPath, {
            stateMap: dirState,
            selectedPath: selectedFilePath,
            query: filesFilterQuery,
            totalFiles: files.length,
        })
        dirState.set(dirPath, !curOpen)
        writeStoredDirState(dirState)
        syncFilesSection($('.pg-commons'), files, { keepFilterInput: true })
    })
    on('commons-dirs-collapse', () => {
        const files = (commonsData && commonsData.files) || []
        const tree = buildSharedFileTree(files, { query: filesFilterQuery })
        for (const p of tree.dirPaths) dirState.set(p, false)
        writeStoredDirState(dirState)
        if (filesFilterQuery) {
            filesFilterQuery = ''
            filesFilterOpen = false
        }
        syncFilesSection($('.pg-commons'), files)
    })
    on('commons-new-file', async () => {
        const path = await ask({ title: tt('新建共享文件', 'New shared file'), label: tt('文件路径', 'File path'), placeholder: tt('例如 notes/plan.md', 'e.g. notes/plan.md') })
        if (!path || !path.trim()) return
        snapshotCurrentFeed()
        const clean = path.trim()
        const r = await agent.commonsAct('write_file', { path: clean, content: '' })
        if (!r.ok || (r.data && r.data.ok === false)) return toast((r.data && (r.data.hint || r.data.error)) || r.error || tt('创建失败', 'Failed to create file'))
        selectedFilePath = (r.data && r.data.file && r.data.file.path) || clean
        filesSectionCollapsed = false
        writeStoredBool(LS_FILES_COLLAPSED, false)
        expandAncestorsForPath(selectedFilePath)
        const det = await agent.commons(activeRoom, { path: selectedFilePath })
        selectedFileDetail = (det && det.file) || null
        fileEditMode = true
        await refresh(app)
        draw(app, { force: true })
    })
    on('commons-file-open', async (n) => {
        const path = n && n.dataset && n.dataset.arg
        if (!path) return
        await openSharedFile(app, path, { edit: false })
    })
    on('commons-file-close', () => {
        selectedFilePath = null
        selectedFileDetail = null
        fileEditMode = false
        draw(app, { force: true })
    })
    on('commons-file-toggle-edit', () => {
        fileEditMode = !fileEditMode
        draw(app, { force: true })
    })
    on('commons-file-save', async (n) => {
        const path = (n && n.dataset && n.dataset.arg) || selectedFilePath
        const editor = $('[data-file-editor]')
        if (!path || !editor) return
        const payload = { path, content: editor.value }
        if (selectedFileDetail && selectedFileDetail.path === path && selectedFileDetail.sha256) {
            payload.expected_sha = selectedFileDetail.sha256
        }
        const r = await agent.commonsAct('write_file', payload)
        if (!r.ok || (r.data && r.data.ok === false)) return toast((r.data && (r.data.hint || r.data.error)) || r.error || tt('保存失败', 'Failed to save'))
        fileEditMode = false
        const det = await agent.commons(activeRoom, { path })
        selectedFileDetail = (det && det.file) || null
        toast(tt('已保存', 'Saved'))
        await refresh(app)
        draw(app, { force: true })
    })
    on('commons-file-delete', async (n) => {
        const path = (n && n.dataset && n.dataset.arg) || selectedFilePath
        if (!path) return
        await deleteSharedFile(app, path)
    })
    on('commons-room-menu', (n) => {
        const rid = n && n.dataset && n.dataset.arg
        if (!rid || !app || !app.openCommonsRoomMenu) return
        app.openCommonsRoomMenu(rid, n)
    })
    on('commons-policy', async (n) => {
        const pol = n && n.dataset && n.dataset.arg
        if (!pol) return
        const identId = (app.identity && app.identity.id) || 'default'
        const r = await agent.commonsAct('set_policy', { identity: identId, policy: pol })
        if (!r.ok) return toast(r.error || tt('设置失败', 'Failed to update policy'))
        if (commonsData) commonsData = { ...commonsData, policy: (r.data && r.data.policy) || pol }
        draw(app, { force: true })
    })
    on('commons-mention', (n) => {
        const handle = n && n.dataset && n.dataset.arg
        if (!handle) return
        mentionMember(app, handle)
    })
    on('commons-react', async (n) => {
        const room = (n && n.dataset && n.dataset.room) || activeRoom
        const mid = n && n.dataset && n.dataset.mid
        const reaction = n && n.dataset && n.dataset.arg
        if (!mid || !reaction) return
        const msg = getMessageById(mid)
        if (!msg || room !== activeRoom) return
        const error = await toggleReaction(room, msg, reaction, agent.commonsAct, id => reloadReactions(app, id))
        if (error) toast(error)
    })
    on('commons-msg-copy', (n) => {
        const mid = n && n.dataset && n.dataset.mid
        const found = getMessageById(mid)
        if (found && found.text) copy(found.text, tt('已复制', 'Copied'))
    })
    on('commons-msg-delete', async (n) => {
        const room = (n && n.dataset && n.dataset.room) || activeRoom
        const mid = n && n.dataset && n.dataset.mid
        if (!mid) return
        await deleteMessage(app, room, mid)
    })
    on('commons-reply', (n) => {
        const room = (n && n.dataset && n.dataset.room) || activeRoom
        const mid = n && n.dataset && n.dataset.mid
        if (!mid) return
        replyToMessage(room, mid)
    })
    on('commons-reply-cancel', () => {
        replyTarget = null
        syncReplyBar($('.pg-commons'), activeRoom)
    })
    on('commons-jump-msg', (n) => {
        const mid = n && n.dataset && n.dataset.mid
        const root = $('.pg-commons')
        const feed = root && root.querySelector('.cm-feed')
        if (!mid || !feed) return
        const target = [...feed.querySelectorAll('.cm-msg')].find((el) => el.dataset && el.dataset.mid === String(mid))
        if (!target) return
        if (typeof target.scrollIntoView === 'function') target.scrollIntoView({ behavior: 'smooth', block: 'center' })
        target.classList.remove('cm-msg-flash')
        void target.offsetWidth
        target.classList.add('cm-msg-flash')
        clearTimeout(jumpFlashTimer)
        jumpFlashTimer = setTimeout(() => target.classList.remove('cm-msg-flash'), 1400)
    })
    on('showcase-select', async (n) => {
        const id = n && n.dataset && n.dataset.arg
        if (!id) return
        selectedShowcaseId = id
        const det = await agent.showcase(app.identity.id, id)
        showcaseDetail = (det && det.item) || null
        draw(app)
    })
    on('showcase-remove', async (n) => {
        const id = n && n.dataset && n.dataset.arg
        if (!id) return
        const r = await agent.showcaseAct(app.identity.id, 'remove', { id })
        if (!r.ok) return toast(r.error || tt('移除失败', 'Remove failed'))
        selectedShowcaseId = null
        showcaseDetail = null
        await refresh(app)
    })
    on('feeds-remove', async (n) => {
        const id = n && n.dataset && n.dataset.arg
        if (!id) return
        const r = await agent.feedsAct('unsubscribe', { id })
        if (!r.ok) return toast(r.error || tt('取消订阅失败', 'Unsubscribe failed'))
        await refresh(app)
    })
}
