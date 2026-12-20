// The transcript of the chat that is open, after Hermes Desktop's "Chat":
//   - the reply being written grows in place; only rows that changed are drawn again;
//   - reading-position memory: coming back to a chat restores how far from the bottom it was
//     left (kept in this window's storage, prefs.js); a chat left at the bottom keeps following
//     new output, and "Jump to latest" returns to the live edge;
//   - find in the chat (Ctrl+F): a bar that searches the transcript as it is drawn, Enter and
//     Shift+Enter step through the matches, Esc closes it;
//   - an approval that starts waiting takes the keyboard when nothing is being typed, as a
//     permission prompt does: 1 and 2 choose, Esc declines.
import { esc, tt } from './i18n.js'
import { $, ic, loading, problem, hasOpenOverlay } from './ui.js'
import { icon } from './icons.js'
import { perChat, prefs } from './prefs.js'
import { renderFeed, fmtDur, isMessageRecord } from './chat.js'
import * as timeline from './timeline.js'
import { label } from './keys.js'
import { hydrateWidgets } from './widget.js'

// Pixels from the bottom within which the chat counts as "at the latest".
const NEAR = 48
const positions = perChat('scroll')

let follow = true // at the live edge: new output stays in view
let unseen = false // something arrived below while an earlier part is being read
let lastMsgSeq = 0 // highest seq of user-facing message/alert records seen in this chat
let restore = null // the saved distance from the bottom, until the chat's first rows are in
let waiting = new Set() // approval codes already seen waiting in this chat
let saving = null
let drawnAt = null // chat + records stamp the timeline was last drawn for
let activeChat = '' // chat key currently owned by the transcript/timeline
let timelineSeq = 0 // monotonic token invalidating stale async timeline renders
let draggingSelection = false
let deferredApp = null
let timerHandle = null // 1s DOM-only ticker for [data-since] spans (t3code tickTextContent pattern)

function selectionInTail(feed, fromIndex) {
    if (typeof getSelection !== 'function') return false
    const sel = getSelection()
    if (!sel || sel.isCollapsed || !sel.rangeCount) return false
    const nodes = [sel.anchorNode, sel.focusNode].filter(Boolean)
    if (!nodes.length) return false
    for (let i = fromIndex; i < feed.children.length; i++) {
        const child = feed.children[i]
        if (child && typeof child.contains === 'function' && nodes.some((n) => child.contains(n))) return true
    }
    return false
}

const isLiveHtml = (s) => /class="pe (say live|think|acts)"/.test(s || '')

const distance = (feed) => feed.scrollHeight - feed.scrollTop - feed.clientHeight
const detailsIn = (row) => {
    const nested = row && row.querySelectorAll ? [...row.querySelectorAll('details')] : []
    return row && String(row.tagName || '').toUpperCase() === 'DETAILS' ? [row, ...nested] : nested
}

// Update running [data-since] timer spans directly via textContent so ticking never triggers
// HTML diffs or row re-renders (matching t3code apps/web/src/lib/tickTextContent.ts).
export function tickTimers(feed, nowSec = Date.now() / 1000) {
    if (!feed || !feed.querySelectorAll) return 0
    const nodes = feed.querySelectorAll('[data-since]')
    for (const el of nodes) {
        const since = Number(el.getAttribute('data-since'))
        if (!Number.isFinite(since)) continue
        const minSec = Number(el.getAttribute('data-min-sec') || '1')
        const elapsed = Math.max(0, nowSec - since)
        const text = elapsed >= minSec ? fmtDur(elapsed) : ''
        if (el.textContent !== text) el.textContent = text
    }
    return nodes.length
}

function syncTimers(feed) {
    const count = tickTimers(feed)
    if (count > 0 && !timerHandle) {
        timerHandle = setInterval(() => {
            const cur = $('.pg-feed')
            if (!cur || tickTimers(cur) === 0) {
                clearInterval(timerHandle)
                timerHandle = null
            }
        }, 1000)
        // Do not pin Node.js event loops (e.g. unit tests) open when a live [data-since] span remains mounted.
        timerHandle?.unref?.()
    } else if (count === 0 && timerHandle) {
        clearInterval(timerHandle)
        timerHandle = null
    }
}

function parseFragment(html) {
    const tpl = document.createElement('template')
    tpl.innerHTML = html
    return tpl.content.firstElementChild
}

function stampTree(root) {
    if (!root || !root.querySelectorAll) return
    for (const el of root.querySelectorAll('[data-step-key]')) {
        el._rawHtml = el.outerHTML
    }
    for (const sum of root.querySelectorAll('details.act > summary, details.thinking > summary')) {
        sum._rawHtml = sum.outerHTML
    }
    if (root.classList && root.classList.contains('say') && root.classList.contains('live')) {
        const md = root.querySelector(':scope > .md')
        if (md) {
            md._rawMdHtml = md.innerHTML
            for (const ch of [...md.children]) ch._rawHtml = ch.outerHTML
        }
    }
}

function patchKeyedSteps(curList, nextList) {
    const byKey = new Map()
    for (const child of [...curList.children]) {
        const k = child.getAttribute && child.getAttribute('data-step-key')
        if (k) byKey.set(k, child)
    }
    const nextChildren = [...nextList.children]
    for (let i = 0; i < nextChildren.length; i++) {
        const nextChild = nextChildren[i]
        const k = nextChild.getAttribute && nextChild.getAttribute('data-step-key')
        const existing = k ? byKey.get(k) : null
        let node
        if (existing && existing.tagName === nextChild.tagName) {
            if (k === 'live') {
                // Keep live spinner & timer DOM node mounted; patch only label/since in place.
                const curT = existing.querySelector('.ts-t')
                const nextT = nextChild.querySelector('.ts-t')
                if (curT && nextT && curT.textContent !== nextT.textContent) curT.textContent = nextT.textContent
                const curD = existing.querySelector('[data-since]')
                const nextD = nextChild.querySelector('[data-since]')
                if (curD && nextD) {
                    const nextSince = nextD.getAttribute('data-since')
                    if (curD.getAttribute('data-since') !== nextSince) curD.setAttribute('data-since', nextSince)
                } else if (!curD && nextD) {
                    existing.appendChild(nextD)
                } else if (curD && !nextD) {
                    curD.remove()
                }
                node = existing
            } else if (existing._rawHtml === nextChild.outerHTML) {
                // Unchanged completed step: leave exact DOM node untouched (keeps open state & selection).
                node = existing
            } else if (existing.tagName === 'DETAILS' && nextChild.tagName === 'DETAILS') {
                const curS = existing.firstElementChild, nextS = nextChild.firstElementChild
                if (curS && nextS && curS.outerHTML !== nextS.outerHTML) curS.innerHTML = nextS.innerHTML
                const curB = existing.querySelector(':scope > .ts-body')
                const nextB = nextChild.querySelector(':scope > .ts-body')
                if (curB && nextB && curB.innerHTML !== nextB.innerHTML) curB.innerHTML = nextB.innerHTML
                existing.className = nextChild.className
                existing._rawHtml = nextChild.outerHTML
                node = existing
            } else {
                nextChild._rawHtml = nextChild.outerHTML
                curList.replaceChild(nextChild, existing)
                node = nextChild
            }
        } else {
            nextChild._rawHtml = nextChild.outerHTML
            node = nextChild
        }
        const at = curList.children[i] || null
        if (at !== node) curList.insertBefore(node, at)
    }
    while (curList.children.length > nextChildren.length) {
        curList.lastElementChild.remove()
    }
}

function patchActivityRow(cur, next) {
    if (!cur || !next || !cur.classList.contains('acts') || !next.classList.contains('acts')) return false
    if (cur.tagName !== next.tagName || cur.tagName !== 'DIV') return false
    const curDet = cur.querySelector(':scope > details.act')
    const nextDet = next.querySelector(':scope > details.act')
    if (!curDet || !nextDet) return false
    if (curDet.getAttribute('data-dk') !== nextDet.getAttribute('data-dk')) return false

    // Keep outer .pe.acts mounted without replaying entrance animation.
    cur.className = `${next.className} still`

    // Patch <summary> only if changed (never resets <details open>).
    const curSum = curDet.firstElementChild
    const nextSum = nextDet.firstElementChild
    if (curSum && nextSum && curSum._rawHtml !== nextSum.outerHTML) {
        curSum.innerHTML = nextSum.innerHTML
        curSum._rawHtml = nextSum.outerHTML
    }

    // Patch step list inside .ad in-place when both have .ts-list with matching surrounding chrome.
    const curAd = curDet.querySelector(':scope > .ad')
    const nextAd = nextDet.querySelector(':scope > .ad')
    const curList = curAd && curAd.querySelector(':scope > .ts-list')
    const nextList = nextAd && nextAd.querySelector(':scope > .ts-list')
    if (curAd && nextAd && curList && nextList && curAd.children.length === nextAd.children.length) {
        const curDk = curAd.querySelector(':scope > .dk')
        const nextDk = nextAd.querySelector(':scope > .dk')
        if (curDk && nextDk && curDk.textContent !== nextDk.textContent) curDk.textContent = nextDk.textContent
        patchKeyedSteps(curList, nextList)
    } else if (curAd && nextAd && curAd.innerHTML !== nextAd.innerHTML) {
        const openState = new Map()
        detailsIn(curAd).forEach((d, j) => openState.set(d.getAttribute('data-dk') || `ad:${j}`, !!d.open))
        curAd.innerHTML = nextAd.innerHTML
        stampTree(curAd)
        detailsIn(curAd).forEach((d, j) => {
            const dk = d.getAttribute('data-dk') || `ad:${j}`
            if (openState.has(dk)) d.open = openState.get(dk)
        })
    }

    // Patch sibling .task-live preview in-place (or add/remove cleanly).
    const curLive = cur.querySelector(':scope > .task-live')
    const nextLive = next.querySelector(':scope > .task-live')
    if (curLive && nextLive) {
        const curMore = curLive.querySelector(':scope > .ts-more')
        const nextMore = nextLive.querySelector(':scope > .ts-more')
        if (curMore && nextMore) {
            if (curMore.textContent !== nextMore.textContent) curMore.textContent = nextMore.textContent
        } else if (!curMore && nextMore) {
            curLive.insertBefore(nextMore, curLive.firstChild)
        } else if (curMore && !nextMore) {
            curMore.remove()
        }
        // Reconcile keyed step children inside .task-live without touching .ts-more.
        const curItems = [...curLive.children].filter((el) => el.hasAttribute('data-step-key'))
        const byKey = new Map(curItems.map((el) => [el.getAttribute('data-step-key'), el]))
        const nextItems = [...nextLive.children].filter((el) => el.hasAttribute('data-step-key'))
        const offset = curLive.querySelector(':scope > .ts-more') ? 1 : 0
        for (let i = 0; i < nextItems.length; i++) {
            const nextChild = nextItems[i]
            const k = nextChild.getAttribute('data-step-key')
            const existing = byKey.get(k)
            let node
            if (existing && existing.tagName === nextChild.tagName) {
                if (k === 'live' || k === 'live-thought') {
                    const curT = existing.querySelector('.ts-t'), nextT = nextChild.querySelector('.ts-t')
                    if (curT && nextT && curT.textContent !== nextT.textContent) curT.textContent = nextT.textContent
                    const curD = existing.querySelector('[data-since]'), nextD = nextChild.querySelector('[data-since]')
                    if (curD && nextD) {
                        const ns = nextD.getAttribute('data-since')
                        if (curD.getAttribute('data-since') !== ns) curD.setAttribute('data-since', ns)
                    } else if (!curD && nextD) existing.appendChild(nextD)
                    else if (curD && !nextD) curD.remove()
                    node = existing
                } else if (existing._rawHtml === nextChild.outerHTML) {
                    node = existing
                } else {
                    nextChild._rawHtml = nextChild.outerHTML
                    curLive.replaceChild(nextChild, existing)
                    node = nextChild
                }
            } else {
                nextChild._rawHtml = nextChild.outerHTML
                node = nextChild
            }
            const at = curLive.children[offset + i] || null
            if (at !== node) curLive.insertBefore(node, at)
        }
        while (curLive.children.length > offset + nextItems.length) curLive.lastElementChild.remove()
    } else if (!curLive && nextLive) {
        stampTree(nextLive)
        cur.appendChild(nextLive)
    } else if (curLive && !nextLive) {
        curLive.remove()
    }
    return true
}

function patchMdBlocks(curMd, nextMd) {
    const nextChildren = [...nextMd.children]
    if (!nextChildren.length) {
        curMd.innerHTML = nextMd.innerHTML
        return
    }
    let i = 0
    while (i < curMd.children.length && i < nextChildren.length) {
        const curChild = curMd.children[i]
        const nextHtml = nextChildren[i].outerHTML
        if (curChild._rawHtml === undefined) curChild._rawHtml = curChild.outerHTML
        if (curChild._rawHtml !== nextHtml) break
        i++
    }
    while (curMd.children.length > i) curMd.lastElementChild.remove()
    for (; i < nextChildren.length; i++) {
        const node = nextChildren[i]
        node._rawHtml = node.outerHTML
        curMd.appendChild(node)
    }
}

function patchLiveRow(cur, next) {
    if (!cur || !next || cur.tagName !== 'DIV' || next.tagName !== 'DIV') return false
    if (!cur.classList.contains('say') || !cur.classList.contains('live')) return false
    if (!next.classList.contains('say') || !next.classList.contains('live')) return false

    const curSmall = cur.querySelector(':scope > small')
    const nextSmall = next.querySelector(':scope > small')
    if (curSmall && nextSmall && curSmall.textContent !== nextSmall.textContent) {
        curSmall.textContent = nextSmall.textContent
    }

    const curThink = cur.querySelector(':scope > details.thinking')
    const nextThink = next.querySelector(':scope > details.thinking')
    if (curThink && nextThink) {
        if (curThink.getAttribute('data-dk') !== nextThink.getAttribute('data-dk')) {
            cur.replaceChild(nextThink, curThink)
        } else {
            const curSum = curThink.firstElementChild
            const nextSum = nextThink.firstElementChild
            if (curSum && nextSum) {
                const nextSumHtml = nextSum.outerHTML
                if (curSum._rawHtml !== nextSumHtml) {
                    curSum.innerHTML = nextSum.innerHTML
                    curSum._rawHtml = nextSumHtml
                }
            }
            const curTx = curThink.querySelector(':scope > .tx')
            const nextTx = nextThink.querySelector(':scope > .tx')
            if (curTx && nextTx && curTx.textContent !== nextTx.textContent) {
                curTx.textContent = nextTx.textContent
            }
        }
    } else if (!curThink && nextThink) {
        const curMdRef = cur.querySelector(':scope > .md')
        cur.insertBefore(nextThink, curMdRef || null)
    } else if (curThink && !nextThink) {
        curThink.remove()
    }

    const curMd = cur.querySelector(':scope > .md')
    const nextMd = next.querySelector(':scope > .md')
    if (curMd && nextMd) {
        const nextMdHtml = nextMd.innerHTML
        if (curMd._rawMdHtml !== nextMdHtml) {
            patchMdBlocks(curMd, nextMd)
            curMd._rawMdHtml = nextMdHtml
        }
    } else if (!curMd && nextMd) {
        nextMd._rawMdHtml = nextMd.innerHTML
        for (const ch of [...nextMd.children]) ch._rawHtml = ch.outerHTML
        cur.appendChild(nextMd)
    } else if (curMd && !nextMd) {
        curMd.remove()
    }
    return true
}

// Reconcile rendered row HTML against the live feed DOM:
// - Existing rows are patched in-place (for .pe.acts) or replaced with .still (never replaying rise animation).
// - When `prepend` is true, matching trailing rows stay mounted in-place and only the prepended prefix is inserted.
// - Only genuinely new trailing rows animate in.
export function reconcileFeed(feed, html, { prepend = false } = {}) {
    const old = feed._rows || []
    let k = 0
    while (k < old.length && k < html.length && old[k] === html[k]) k++
    if (k === old.length && k === html.length) return { changed: false, grew: false }

    const grew = html.length > old.length
    const prior = new Set(old.slice(k))
    const canPatch = typeof document !== 'undefined' && typeof document.createElement === 'function' && typeof feed.replaceChild === 'function'
    if (prepend && canPatch && old.length > 0 && html.length > old.length && feed.children.length === old.length) {
        let tail = 0
        while (tail < old.length && old[old.length - 1 - tail] === html[html.length - 1 - tail]) tail++
        if (tail > 0) {
            const oldPrefixLen = old.length - tail
            const newPrefixLen = html.length - tail
            // Remove changed old prefix nodes (e.g. previous .feed-more banner) without touching preserved suffix.
            for (let i = 0; i < oldPrefixLen; i++) {
                if (feed.firstElementChild) feed.firstElementChild.remove()
            }
            const anchor = feed.firstElementChild || null
            for (let i = 0; i < newPrefixLen; i++) {
                const next = parseFragment(html[i])
                if (!next) continue
                next.classList.add('still')
                stampTree(next)
                feed.insertBefore(next, anchor)
            }
            feed._rows = html
            return { changed: true, grew }
        }
    }
    if (!canPatch) {
        const openState = new Map()
        for (let i = k; i < feed.children.length; i++) {
            detailsIn(feed.children[i]).forEach((d, j) => {
                openState.set(d.getAttribute('data-dk') || `row:${i}:${j}`, !!d.open)
            })
        }
        while (feed.children.length > k) feed.lastElementChild.remove()
        feed.insertAdjacentHTML('beforeend', html.slice(k).join(''))
        for (let i = k; i < feed.children.length; i++) {
            if (i < old.length || prior.has(html[i])) feed.children[i].classList.add('still')
            if (openState.size) {
                detailsIn(feed.children[i]).forEach((d, j) => {
                    const dk = d.getAttribute('data-dk') || `row:${i}:${j}`
                    if (openState.has(dk) && !!d.open !== openState.get(dk)) d.open = openState.get(dk)
                })
            }
        }
        feed._rows = html
        return { changed: true, grew }
    }
    const shared = Math.min(old.length, html.length)
    for (let i = k; i < shared; i++) {
        if (old[i] === html[i]) continue
        const cur = feed.children[i]
        const next = parseFragment(html[i])
        if (!cur || !next) break
        if (patchActivityRow(cur, next)) continue
        if (patchLiveRow(cur, next)) continue
        const curQid = cur.getAttribute && cur.getAttribute('data-queue-id')
        const nextQid = next.getAttribute && next.getAttribute('data-queue-id')
        if (curQid && curQid === nextQid && cur.classList && cur.classList.contains('editing') && next.classList && next.classList.contains('editing')) {
            // Preserve live inline textarea while the user is editing an unread message.
            continue
        }
        const curWg = cur.getAttribute && cur.getAttribute('data-widget-key')
        const nextWg = next.getAttribute && next.getAttribute('data-widget-key')
        if (curWg && curWg === nextWg) {
            // Preserve live mounted sandboxed iframe; only sync trailing approval bar if changed.
            const curApprove = cur.querySelector && cur.querySelector('.wg-approve')
            const nextApprove = next.querySelector && next.querySelector('.wg-approve')
            if (curApprove && !nextApprove) curApprove.remove()
            else if (!curApprove && nextApprove) cur.appendChild(nextApprove)
            continue
        }
        const openState = new Map()
        detailsIn(cur).forEach((d, j) => openState.set(d.getAttribute('data-dk') || `row:${i}:${j}`, !!d.open))
        next.classList.add('still')
        stampTree(next)
        feed.replaceChild(next, cur)
        if (openState.size) {
            detailsIn(next).forEach((d, j) => {
                const dk = d.getAttribute('data-dk') || `row:${i}:${j}`
                if (openState.has(dk) && !!d.open !== openState.get(dk)) d.open = openState.get(dk)
            })
        }
    }
    while (feed.children.length > html.length) feed.lastElementChild.remove()
    for (let i = feed.children.length; i < html.length; i++) {
        const next = parseFragment(html[i])
        if (!next) continue
        if (prior.has(html[i])) next.classList.add('still')
        stampTree(next)
        feed.appendChild(next)
    }
    feed._rows = html
    return { changed: true, grew }
}

export function frameHtml() {
    return `<div class="pg-thread"><div class="pg-feed" tabindex="-1" role="region" aria-label="${tt('对话记录', 'Transcript')}">${loading()}</div>`
        + `<button type="button" class="pg-latest" data-act="latest" hidden>${icon('latest', 14)}<span></span></button>`
        + `<div class="pg-findbar" role="search" hidden><input type="text" autocomplete="off" spellcheck="false" placeholder="${tt('在当前对话中查找', 'Find in this chat')}" aria-label="${tt('在当前对话中查找', 'Find in this chat')}"><span class="n" aria-live="polite"></span>`
        + ic('up', tt('上一个', 'Previous match'), { act: 'find-prev', keys: label('shift+enter') }) + ic('down', tt('下一个', 'Next match'), { act: 'find-next', keys: label('enter') })
        + ic('close', tt('关闭查找', 'Close find'), { act: 'find-close', keys: 'Esc' }) + `</div></div>`
}

export function mount(app) {
    const feed = $('.pg-feed')
    const flushDeferred = () => {
        if (!deferredApp) return
        const next = deferredApp
        deferredApp = null
        draw(next)
    }
    feed.addEventListener('pointerdown', (e) => { if (e.button === 0) draggingSelection = true })
    const endDrag = () => {
        if (!draggingSelection) return
        draggingSelection = false
        flushDeferred()
    }
    if (typeof addEventListener === 'function') {
        addEventListener('pointerup', endDrag)
        addEventListener('pointercancel', endDrag)
    }
    if (typeof document !== 'undefined' && typeof document.addEventListener === 'function') {
        document.addEventListener('selectionchange', () => {
            if (deferredApp && !draggingSelection) flushDeferred()
        })
    }
    feed.addEventListener('scroll', () => {
        follow = distance(feed) < NEAR
        if (follow) unseen = false
        latest()
        if (feed.scrollTop < 160 && app.view === 'chat' && app.loaded && app.loaded[app.chat]
            && app.hasMore && app.hasMore[app.chat] && !(app.loadingOlder && app.loadingOlder[app.chat])
            && typeof app.loadOlder === 'function') {
            app.loadOlder(app.chat)
        }
        clearTimeout(saving)
        saving = setTimeout(() => { if (feed.dataset.chat === key(app)) positions.set(app, follow ? null : Math.round(distance(feed))) }, 200)
    }, { passive: true })
    // an approval card or inline unread editor under the keyboard
    feed.addEventListener('keydown', (e) => {
        if (e.target && e.target.classList && e.target.classList.contains('unread-edit')) {
            if (e.isComposing || e.keyCode === 229) return
            if (e.key === 'Enter' && !e.shiftKey) {
                e.preventDefault()
                const saveBtn = e.target.closest('.pe-unread-wrap')?.querySelector('[data-act="queue-save"]')
                if (saveBtn) saveBtn.click()
            } else if (e.key === 'Escape') {
                e.preventDefault()
                const cancelBtn = e.target.closest('.pe-unread-wrap')?.querySelector('[data-act="queue-cancel"]')
                if (cancelBtn) cancelBtn.click()
            }
            return
        }
        const card = e.target.closest && e.target.closest('.card.ask.waiting')
        if (!card || e.isComposing || e.keyCode === 229 || e.ctrlKey || e.metaKey || e.altKey) return
        if (e.target.tagName === 'INPUT') { if (e.key === 'Enter') { e.preventDefault(); card.querySelector('[data-act="decline"]').click() } return }
        const option = { 1: 0, 2: 1, 3: 2, 4: 3 }[e.key]
        if (option !== undefined) { const btns = card.querySelectorAll('.ao'); if (btns[option]) { e.preventDefault(); btns[option].click() } }
        else if (e.key === 'ArrowDown' || e.key === 'ArrowUp') { e.preventDefault(); const all = [...card.querySelectorAll('.ao')]; all[(all.indexOf(document.activeElement) + (e.key === 'ArrowDown' ? 1 : -1) + all.length) % all.length].focus() }
    })
    const field = $('.pg-findbar input')
    field.addEventListener('input', () => { at = -1; refind() })
    field.addEventListener('keydown', (e) => {
        if (e.key !== 'Enter' || e.isComposing || e.keyCode === 229) return
        e.preventDefault(); step(e.shiftKey ? -1 : 1)
    })
}

const key = (app) => `${app.identity.id}/${app.chat}`

function emptyState(app) {
    const row = app.row()
    if (row.kind === 'earlier') return `<div class="pg-empty">${tt('早期版本对话，仅支持只读查看。', 'Legacy conversation (read-only).')}</div>`
    const place = row.place ? ((app.life && app.life.places) || []).find((p) => p.id === row.place) : null
    const projName = place ? (place.title || place.id).replace(/^folder\s*·\s*/i, '') : ''
    const who = app.identity && app.identity.name && app.identity.name !== 'default' ? app.identity.name : ''
    const heading = projName || who || tt('有什么可以帮你？', 'How can I help?')
    const sub = projName && place && place.folder ? place.folder : ''
    return `<div class="pg-empty start"><b>${esc(heading)}</b>${sub ? `<span>${esc(sub)}</span>` : ''}</div>`
}

const latestMessageSeq = (records) => {
    let maxSeq = 0
    for (const r of records || []) {
        if (isMessageRecord(r)) {
            const s = Number(r.seq || 0)
            if (s > maxSeq) maxSeq = s
        }
    }
    return maxSeq
}

// Draw the open chat from what the app holds of it (records, the live reply, whether a turn runs).
export function draw(app, { anchorPrepend = false } = {}) {
    const feed = $('.pg-feed'), chat = app.chat, tl = $('.tl'), chatKey = key(app)
    const first = feed.dataset.chat !== chatKey
    activeChat = chatKey
    if (first) {
        deferredApp = null; draggingSelection = false
        feed.innerHTML = ''; feed._rows = []; feed.dataset.chat = chatKey
        restore = positions.get(app); follow = !restore; unseen = false; lastMsgSeq = 0; waiting = new Set(); drawnAt = null
        timelineSeq += 1
        timeline.cancel(tl)
        if (tl) tl.innerHTML = ''
    }
    const recs = app.records[chat] || []
    const pending = (app.pending && app.pending[chat]) || []
    const busy = app.busy(chat)
    const stopping = typeof app.isStopping === 'function' ? app.isStopping(chat) : false
    const live = app.live[chat]
    const thinking = typeof app.thinkingMode === 'function'
        ? app.thinkingMode()
        : (app.values && app.values.general && app.values.general.thinking)
            || (prefs.get('thinking.show', null) === false ? 'hidden' : 'collapsed')
    const backgroundActivity = typeof app.backgroundActivityMode === 'function'
        ? app.backgroundActivityMode()
        : (app.values && app.values.general && app.values.general.background_activity) || 'hidden'
    const q = (app.queue && app.queue[chat]) || { held: false, running: null, queued: [] }
    const queued = Array.isArray(q.queued) ? q.queued : []
    const editingQueueId = typeof app.editingQueueId === 'function' ? app.editingQueueId(chat) : null
    const curRow = (app.chats || []).find((c) => c.chat === chat) || null
    const ctx = {
        name: app.identity.name,
        identity: app.identity.id,
        chat,
        chats: app.chats || [],
        isSubChat: Boolean(curRow && curRow.parent_chat),
        titles: app.titles(),
        thinking,
        backgroundActivity,
        busy,
        stopping,
        live,
        queued,
        queueHeld: Boolean(q.held),
        runningKind: (q.running && q.running.kind) || null,
        editingQueueId,
        handoffUrls: (app.handoff && app.handoff[chat]) || null,
    }
    let html
    if (!app.loaded[chat] && !pending.length && !queued.length) {
        html = [app.problems[chat] ? problem(app.problems[chat], { title: tt('无法加载对话', 'Failed to load conversation'), retry: 'refresh' }) : loading()]
    } else {
        const all = pending.length ? [...recs, ...pending] : recs
        html = renderFeed(all, ctx)
        if (!html.length) html.push(emptyState(app))
        else if (app.hasMore && app.hasMore[chat]) {
            const loadingMore = Boolean(app.loadingOlder && app.loadingOlder[chat])
            const label = loadingMore
                ? `<span class="spin"></span>${tt('加载中…', 'Loading…')}`
                : tt('加载更早消息', 'Load earlier')
            html.unshift(`<div class="feed-more"><button type="button" class="feed-more-btn" data-act="feed-older"${loadingMore ? ' disabled' : ''}>${label}</button></div>`)
        }
    }
    // Preserve active text selection during streaming updates (avoid wiping user drag/selection)
    const old = feed._rows || []
    let k = 0
    while (k < old.length && k < html.length && old[k] === html[k]) k++
    if (k < old.length || k < html.length) {
        if (!first && !anchorPrepend && (draggingSelection || (selectionInTail(feed, k) && isLiveHtml(old[k]) && isLiveHtml(html[k])))) {
            deferredApp = app
            return
        }
        deferredApp = null
    }
    // Reconcile changed rows in-place (preserving DOM identity, <details> state, and preventing rise flicker)
    const allForMsg = pending.length ? [...recs, ...pending] : recs
    const curMsgSeq = latestMessageSeq(allForMsg)
    const hasNewMessage = curMsgSeq > lastMsgSeq || Boolean(live && live.text)
    if (curMsgSeq > lastMsgSeq) lastMsgSeq = curMsgSeq
    const prevScrollHeight = anchorPrepend && !first ? feed.scrollHeight : 0
    const prevScrollTop = anchorPrepend && !first ? feed.scrollTop : 0
    if (!first && !anchorPrepend && feed.scrollHeight > feed.clientHeight && distance(feed) >= NEAR) {
        follow = false
    }
    const { changed, grew } = reconcileFeed(feed, html, { prepend: anchorPrepend && !first })
    if (changed) {
        if (!first && !anchorPrepend && !follow && (hasNewMessage || (grew && pending.length > 0))) unseen = true
        if (findOpen()) refind()
    }
    syncTimers(feed)
    hydrateWidgets(feed, app)
    const unreadEditor = feed.querySelector('.pe-unread-wrap.editing textarea.unread-edit')
    if (unreadEditor && document.activeElement !== unreadEditor && !unreadEditor.dataset.focused) {
        unreadEditor.dataset.focused = '1'
        unreadEditor.focus()
        unreadEditor.setSelectionRange(unreadEditor.value.length, unreadEditor.value.length)
    }
    if (anchorPrepend && !first) {
        feed.scrollTop = prevScrollTop + (feed.scrollHeight - prevScrollHeight)
        follow = distance(feed) < NEAR
    } else if (restore !== null && app.loaded[chat]) {
        feed.scrollTop = feed.scrollHeight - feed.clientHeight - restore
        restore = null; follow = distance(feed) < NEAR
    } else if (follow) feed.scrollTop = feed.scrollHeight
    latest()
    // thinking that is being written is read at its end
    const thought = feed.querySelector('.pe.live .thinking[open] .tx')
    if (thought) thought.scrollTop = thought.scrollHeight
    approvalFocus(feed)
    if (!app.showTimeline) {
        if (drawnAt !== null) {
            drawnAt = null
            timelineSeq += 1
            timeline.cancel(tl)
        }
    } else if (tl) {
        const stamp = timelineStamp(chatKey, recs)
        if (drawnAt !== stamp) {
            drawnAt = stamp
            renderTimeline(app, tl, recs, chatKey)
        }
    }
    if (typeof app.onRecordsDrawn === 'function') app.onRecordsDrawn(app)
}

const timelineStamp = (chatKey, recs) => {
    const last = recs.length ? recs[recs.length - 1] : null
    return `${chatKey}:${recs.length}:${last ? (last.seq ?? last.time ?? '') : ''}`
}

function renderTimeline(app, tl, recs, chatKey) {
    const seq = ++timelineSeq
    const startedShown = !!app.showTimeline
    return timeline.draw(tl, recs, {
        isCurrent: () => timelineSeq === seq
            && activeChat === chatKey
            && key(app) === chatKey
            && (!startedShown || !!app.showTimeline)
            && $('.tl') === tl,
    })
}

// The timeline was switched on, or its chat's tasks moved on: draw it now.
export function drawTimeline(app) {
    const tl = $('.tl')
    if (!tl) return Promise.resolve(false)
    const chatKey = key(app)
    const recs = app.records[app.chat] || []
    activeChat = chatKey
    drawnAt = timelineStamp(chatKey, recs)
    return renderTimeline(app, tl, recs, chatKey)
}

function latest() {
    const b = $('.pg-latest'), feed = $('.pg-feed')
    if (!b) return
    const away = !follow && distance(feed) >= NEAR
    b.hidden = !away
    b.classList.toggle('new', unseen)
    b.querySelector('span').textContent = unseen ? tt('有新消息', 'New messages') : tt('回到最新', 'Jump to latest')
}
let jumpFlashTimer = null
export function focusRecord(seq, stepKey = '') {
    const feed = $('.pg-feed')
    if (!feed || (seq == null && !stepKey)) return false
    const seqStr = seq != null ? String(seq) : ''
    let target = null
    if (stepKey) target = feed.querySelector(`[data-step-key="${stepKey}"]`)
    if (!target && seqStr) target = feed.querySelector(`[data-seq="${seqStr}"]`)
    if (!target && seqStr) target = feed.querySelector(`[data-step-key="s:${seqStr}"]`)
    if (!target && seqStr) {
        const num = Number(seqStr)
        if (Number.isFinite(num)) {
            let best = null, bestSeq = -Infinity
            for (const el of feed.querySelectorAll('[data-seq]')) {
                const n = Number(el.getAttribute('data-seq'))
                if (Number.isFinite(n) && n <= num && n > bestSeq) { bestSeq = n; best = el }
            }
            target = best
        }
    }
    if (!target) return false
    let cur = target.parentElement
    while (cur && cur !== feed) {
        if (cur.tagName === 'DETAILS') cur.open = true
        cur = cur.parentElement
    }
    if (target.tagName === 'DETAILS') target.open = true
    follow = false
    if (typeof target.scrollIntoView === 'function') target.scrollIntoView({ behavior: 'smooth', block: 'center' })
    for (const old of feed.querySelectorAll('.tl-jump-flash')) old.classList.remove('tl-jump-flash')
    target.classList.add('tl-jump-flash')
    clearTimeout(jumpFlashTimer)
    jumpFlashTimer = setTimeout(() => target.classList.remove('tl-jump-flash'), 1600)
    return true
}

export function toLatest() {
    const feed = $('.pg-feed')
    feed.scrollTop = feed.scrollHeight
    follow = true; unseen = false
    latest()
}

// A request that has just started waiting takes the keyboard, unless something is being typed.
function approvalFocus(feed) {
    for (const card of feed.querySelectorAll('.card.ask.waiting')) {
        const reqId = card.dataset.approvalId || card.dataset.code
        if (waiting.has(reqId)) continue
        waiting.add(reqId)
        const active = document.activeElement
        const idle = !active || active === document.body || active === feed || (active.matches('.pg-compose textarea') && !active.value)
        if (idle && !hasOpenOverlay()) card.querySelector('.ao').focus({ preventScroll: !follow })
    }
}
// Jump directly to a waiting approval card in the open thread and focus its first option.
export function focusApproval(reqId = null) {
    const feed = $('.pg-feed')
    if (!feed) return false
    const cards = [...feed.querySelectorAll('.card.ask.waiting')]
    const target = (reqId && cards.find((c) => (c.dataset.approvalId || c.dataset.code) === reqId)) || cards[cards.length - 1]
    if (!target) return false
    if (typeof target.scrollIntoView === 'function') target.scrollIntoView({ behavior: 'smooth', block: 'center' })
    const btn = target.querySelector('.ao')
    if (btn) btn.focus({ preventScroll: true })
    return true
}
// "No, and tell it what to do differently": the line to say it in.
export function declineWhy(node) {
    const card = node.closest('.card.ask'), why = card.querySelector('.why')
    why.hidden = false
    why.querySelector('input').focus()
}
// Esc on an approval card: out of the reason line, else the request is declined (Claude Code's "(esc)").
export function escapeCard(decline) {
    const card = document.activeElement && document.activeElement.closest ? document.activeElement.closest('.card.ask.waiting') : null
    if (!card) return false
    const why = card.querySelector('.why')
    if (!why.hidden) {
        why.hidden = true
        const opts = card.querySelectorAll('.ao')
        const last = opts[opts.length - 1]
        if (last) last.focus()
        return true
    }
    decline(card.dataset.approvalId || card.dataset.code)
    return true
}
export const reasonOf = (node) => { const input = node.closest('.card.ask').querySelector('.why input'); return input ? input.value.trim() : '' }

// ── find in the chat ──
let ranges = [], at = -1
const findOpen = () => { const bar = $('.pg-findbar'); return !!bar && !bar.hidden }
const shownNode = (node) => (node.checkVisibility ? node.checkVisibility() : node.offsetParent !== null)
const marks = () => (typeof CSS !== 'undefined' && CSS.highlights && typeof Highlight !== 'undefined' ? CSS.highlights : null)

export function openFind() {
    const bar = $('.pg-findbar'), field = bar.querySelector('input')
    bar.hidden = false
    field.focus(); field.select()
    at = -1; refind()
}
export function closeFind() {
    if (!findOpen()) return false
    $('.pg-findbar').hidden = true
    ranges = []; at = -1
    if (marks()) { marks().delete('find'); marks().delete('find-now') } else getSelection().removeAllRanges()
    $('.pg-compose textarea').focus()
    return true
}
// Every place the text occurs in what the transcript shows now (case does not matter).
function refind() {
    const feed = $('.pg-feed'), bar = $('.pg-findbar'), needle = bar.querySelector('input').value.toLowerCase()
    ranges = []
    if (needle) {
        const walker = document.createTreeWalker(feed, NodeFilter.SHOW_TEXT)
        for (let node = walker.nextNode(); node; node = walker.nextNode()) {
            const text = node.data.toLowerCase()
            let from = text.indexOf(needle)
            if (from < 0 || !node.parentElement || !shownNode(node.parentElement)) continue
            for (; from >= 0; from = text.indexOf(needle, from + needle.length)) {
                const range = document.createRange()
                range.setStart(node, from); range.setEnd(node, from + needle.length)
                ranges.push(range)
            }
        }
    }
    if (!ranges.length) at = -1
    else if (at < 0 || at >= ranges.length) {
        // start with the first match in view, as a page's own find does
        const top = feed.getBoundingClientRect().top
        at = Math.max(0, ranges.findIndex((r) => r.getBoundingClientRect().bottom >= top))
    }
    paint(needle)
}
function paint(needle) {
    const bar = $('.pg-findbar'), feed = $('.pg-feed')
    bar.querySelector('.n').textContent = !needle ? '' : ranges.length ? `${at + 1} / ${ranges.length}` : tt('没有找到', 'No matches')
    bar.classList.toggle('none', !!needle && !ranges.length)
    const now = at >= 0 ? ranges[at] : null
    if (marks()) {
        marks().set('find', new Highlight(...ranges.filter((r) => r !== now)))
        if (now) marks().set('find-now', new Highlight(now)); else marks().delete('find-now')
    } else if (now) { const sel = getSelection(); sel.removeAllRanges(); sel.addRange(now) }
    if (!now) return
    const box = now.getBoundingClientRect(), view = feed.getBoundingClientRect()
    if (box.top < view.top + 8 || box.bottom > view.bottom - 8) feed.scrollTop += box.top - view.top - feed.clientHeight / 2
}
export function step(by) {
    if (!findOpen() || !ranges.length) return
    at = (at + by + ranges.length) % ranges.length
    paint($('.pg-findbar input').value)
}
