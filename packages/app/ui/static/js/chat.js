// A chat's record as the chat shows it. What was said is Hermes Desktop's "Chat": replies as
// Markdown, tool activity live and then one structured summary that opens, thinking that can be
// hidden, an error card when a turn fails ("Failed turns": the reason, Retry, Switch model,
// Open logs, Copy error). The approval card asks as Claude Code's permission prompt does
// ("Do you want to proceed?", 1. Yes, 2. No, and tell it what to do differently (esc)); where
// it sits, in the chat, is the plan's. The rows of the plan's own records (events of a place,
// the tree's reactions, what it learned, the five outcomes with their colours and symbols)
// keep their names and marks, the same as in the terminal (tokens.css). Model calls and queue
// bookkeeping are quiet.
import { esc, tt, outcome, when } from './i18n.js'
import { icon } from './icons.js'
import { markdown } from './markdown.js'
import { renderAttachments } from './attachments.js'
import { diffHtml } from './panel.js'
import { revealButton } from './file-reveal.js'
import {
    baseNameOf,
    cleanRunPreview,
    clipSingleLine,
    fileExtBadgeHtml,
    formatCmd,
    isGenericSkillWord,
    localizeStatusLabel,
    readPathOf,
    readRangeInfo,
    skillCategory,
    summarizePythonCode,
} from './steps.js'

const HIDDEN = new Set(['model_request', 'model_reply', 'queued', 'wake_queued', 'turn_started', 'compacted', 'opened',
    'intention', 'span_start', 'span_end', 'approval_answer', 'deferred', 'awake', 'dreamed', 'model_cancelled', 'queue',
    'checkpoint', 'msg_reaction'])
const SILENT_BG_KINDS = new Set(['wake', 'review_only', 'dream_only'])
const label = { event: ['事件', 'event'], reaction: ['反应', 'reaction'], action: ['操作', 'action'], learned: ['已学习', 'learned'],
    review: ['回顾', 'review'], calendar: ['日历', 'calendar'], noted: ['已记录', 'noted'] }
const L = (k) => tt(label[k][0], label[k][1])
// Characters of an action's arguments or result shown when it is opened.
const DETAIL = 4000
// the worst outcome first: what a group of actions shows as a whole
const WORST = ['failed', 'refused', 'unknown', 'cancelled', 'done']

function args(a) {
    if (a === undefined || a === null) return ''
    if (typeof a === 'string') return JSON.stringify(a)
    const v = Object.values(a)
    if (v.length === 1 && typeof v[0] !== 'object') return JSON.stringify(v[0])
    return v.length ? JSON.stringify(a) : ''
}
const INTERNAL_META_VERBS = new Set([
    'tree_evolve', 'learn_skill', 'forget_skill', 'remember', 'forget', 'intend', 'norm', 'persona', 'place_policy', 'note_parent', 'reaction',
])

// Semantic tool-call label (Claude Code / Antigravity style): e.g. "Read src/app.py", "Run pytest", "Task ..."
export function call(r) {
    const verb = String(r.verb || 'action')
    const a = r.args && typeof r.args === 'object' ? r.args : null
    if (verb === 'task') {
        const g = String(r.goal || (a && a.goal) || '').trim()
        return g ? `${tt('任务', 'Task')} · ${g.length > 90 ? g.slice(0, 89) + '…' : g}` : tt('任务', 'Task')
    }
    if (verb === 'python') {
        const g = summarizePythonCode(a && a.code, r.goal, 72)
        return g ? `${tt('运行', 'Run')} ${g}` : tt('运行代码', 'Run code')
    }
    if (verb === 'delegate') {
        const g = String(r.goal || (a && a.task) || '').trim()
        return g ? `${tt('子代理', 'Sub-agent')} · ${g.length > 80 ? g.slice(0, 79) + '…' : g}` : tt('子代理', 'Sub-agent')
    }
    const short = (s) => { const t = String(s || '').trim(); return t.length > 72 ? t.slice(0, 71) + '…' : t }
    if (verb === 'tree_evolve') {
        const info = [a && a.op, a && (a.name || a.target)].filter(Boolean).join(' ')
        return info ? `${tt('更新行为树', 'Update tree')} · ${short(info)}` : tt('更新行为树', 'Update tree')
    }
    if (verb === 'learn_skill') return `${tt('学习技能', 'Learn skill')}${a && a.name ? ` · ${short(a.name)}` : ''}`
    if (verb === 'remember') return `${tt('记住', 'Remember')}${a && a.key ? ` · ${short(a.key)}` : ''}`
    if (verb === 'forget') return `${tt('遗忘', 'Forget')}${a && a.key ? ` · ${short(a.key)}` : ''}`
    if (verb === 'intend') return `${tt('记录意图', 'Intention')}${a && a.what ? ` · ${short(a.what)}` : ''}`
    if (verb === 'norm') return `${tt('协作规范', 'Norm')}${a && (a.place || a.mode) ? ` · ${short(a.place || a.mode)}` : ''}`
    if (verb === 'note_parent') return tt('同步进展', 'Sync update')
    if (verb === 'chat') {
        const op = String((a && a.op) || '').toLowerCase()
        const target = short((a && (a.title || a.chat)) || '')
        const verbLbl = {
            open: tt('打开窗口', 'Open window'),
            send: tt('发送子窗口', 'Message window'),
            read: tt('查看子窗口', 'Inspect window'),
            list: tt('列出窗口', 'List windows'),
            stop: tt('停止子窗口', 'Stop window'),
            archive: tt('归档窗口', 'Archive window'),
        }[op] || tt('窗口操作', 'Window')
        return target ? `${verbLbl} · ${target}` : verbLbl
    }
    if (verb.endsWith('.read') || verb === 'read_file') return `${tt('读取', 'Read')} ${short((a && (a.path || a.file)) || r.object || args(r.args))}`
    if (verb.endsWith('.write') || verb.endsWith('.edit') || verb === 'edit_file') return `${tt('编辑', 'Edit')} ${short((a && (a.path || a.file)) || r.object || args(r.args))}`
    if (verb.endsWith('.run') || verb === 'shell' || verb === 'bash') return `${tt('运行', 'Run')} ${short((a && (a.command || a.cmd)) || r.object || args(r.args))}`
    if (verb.endsWith('.search') || verb.endsWith('.grep') || verb.endsWith('.find')) return `${tt('搜索', 'Search')} ${short((a && (a.query || a.pattern || a.q)) || r.object || args(r.args))}`
    if (verb.startsWith('browser.')) return `${tt('浏览器', 'Browser')} · ${verb.slice(8)} ${short((a && (a.url || a.selector || a.text)) || '')}`.trim()
    const formatted = args(r.args)
    const obj = r.object && typeof r.object !== 'object' ? String(r.object) : ''
    return `${verb}(${formatted || (obj ? JSON.stringify(obj) : '')})`
}
const pretty = (value) => {
    const text = typeof value === 'string' ? value : JSON.stringify(value, null, 2)
    return text.length > DETAIL ? text.slice(0, DETAIL) + '\n…' : text
}
const clock = (time) => { const d = new Date(time * 1000); return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}` }
const seconds = (s) => (s < 60 ? tt(`${Math.max(1, Math.round(s))} 秒`, `${Math.max(1, Math.round(s))} s`) : tt(`${Math.floor(s / 60)} 分 ${Math.round(s % 60)} 秒`, `${Math.floor(s / 60)} min ${Math.round(s % 60)} s`))

const MENTION_PILL_RE = /(^|[^A-Za-z0-9._%+-])@(rule|memory|chat|artifact|file|skill):([^\s@,;，。！？、）)》」』\]"']+)/g
const MENTION_ICONS = { rule: 'log', memory: 'context', chat: 'chat', artifact: 'plan', file: 'file', skill: 'plugins' }

function renderUserText(text) {
    const src = String(text || '')
    let out = '', last = 0
    for (const m of src.matchAll(MENTION_PILL_RE)) {
        const prefix = m[1] || ''
        const scope = m[2].toLowerCase()
        const ref = m[3]
        const start = (m.index || 0) + prefix.length
        out += esc(src.slice(last, start))
        const icName = MENTION_ICONS[scope] || 'file'
        const labelText = scope === 'file' ? ref : `${scope}:${ref}`
        out += `<button type="button" class="mention-pill" data-act="mention-open" data-scope="${esc(scope)}" data-arg="${esc(ref)}" data-tip="${esc(`@${scope}:${ref}`)}">${icon(icName, 12)}<span>@${esc(labelText)}</span></button>`
        last = (m.index || 0) + m[0].length
    }
    out += esc(src.slice(last))
    return out
}

function eventText(r) {
    const d = r.data || {}
    if (typeof d === 'string') return d
    return d.text || d.title || d.summary || d.message_text || [r.kind, ...Object.entries(d).filter(([, v]) => typeof v !== 'object').slice(0, 3).map(([k, v]) => `${k}=${v}`)].filter(Boolean).join(' · ')
}


// Whether an incoming server user record confirms an optimistic pending user message.
// Primary match uses end-to-end client_id (aligned with T3 Code/OpenCode messageId ack);
// falls back to text + attachment comparison only for legacy hosts without client_id.
export function matchesPending(pending, record) {
    if (!pending || !record || record.event !== 'user') return false
    if (pending.clientId && record.client_id) {
        return String(record.client_id) === String(pending.clientId)
    }
    if (pending.afterSeq != null && record.seq != null && record.seq <= pending.afterSeq) return false
    const recText = String(record.text || '').trim()
    const optText = String(pending.text || '').trim()
    const optServerText = String(pending.serverText || pending.text || '').trim()
    if (recText !== optText && recText !== optServerText) return false
    const optFiles = Array.isArray(pending.files) ? pending.files.filter(Boolean) : []
    const recFiles = Array.isArray(record.files) ? record.files.filter(Boolean) : []
    if (optFiles.length || recFiles.length) {
        if (optFiles.length !== recFiles.length) return false
        for (let i = 0; i < optFiles.length; i++) {
            const of = optFiles[i], rf = recFiles[i]
            if (of.id && rf.id) {
                if (of.id !== rf.id) return false
            } else if (
                String(of.name || '') !== String(rf.name || '')
                || (of.size != null && rf.size != null && Number(of.size) !== Number(rf.size))
            ) {
                return false
            }
        }
    }
    return true
}

// Pair optimistic blob preview URLs with their acknowledged server attachments for seamless handoff.
export function collectPreviewHandoff(pending, record) {
    const handoffs = []
    const orphanBlobs = []
    const optFiles = Array.isArray(pending && pending.files) ? pending.files : []
    const recFiles = Array.isArray(record && record.files) ? record.files : []
    for (let i = 0; i < optFiles.length; i++) {
        const pf = optFiles[i]
        const blobUrl = pf && typeof pf.previewUrl === 'string' && pf.previewUrl.startsWith('blob:') ? pf.previewUrl : ''
        if (!blobUrl) continue
        const rf = (pf.id && recFiles.find((x) => x && x.id === pf.id))
            || (recFiles.length === optFiles.length ? recFiles[i] : null)
        if (rf && rf.id) handoffs.push({ id: rf.id, blobUrl, file: rf })
        else orphanBlobs.push(blobUrl)
    }
    return { handoffs, orphanBlobs }
}

// Drop optimistic user messages that have arrived in server records, been queued behind another
// turn, or settled early (e.g. interrupted/errored before the user event was persisted).
export function reconcilePending(pendingList, incomingRecords = [], queue = null, opts = null) {
    const list = Array.isArray(pendingList) ? pendingList : []
    if (!list.length) return []
    const queuedIds = new Set(((queue && Array.isArray(queue.queued)) ? queue.queued : []).map((m) => m && m.id).filter(Boolean))
    const settledIds = new Set(
        (Array.isArray(incomingRecords) ? incomingRecords : [])
            .filter((r) => r && (r.event === 'interrupted' || r.event === 'error') && r.job)
            .map((r) => r.job)
    )
    const remaining = []
    for (const p of list) {
        if (p && p.jobId && (queuedIds.has(p.jobId) || settledIds.has(p.jobId))) {
            if (opts && typeof opts.onQueued === 'function') opts.onQueued(p)
        } else {
            remaining.push(p)
        }
    }
    for (const r of (Array.isArray(incomingRecords) ? incomingRecords : [])) {
        if (!remaining.length) break
        if (!r || r.event !== 'user') continue
        const idx = remaining.findIndex((p) => matchesPending(p, r))
        if (idx >= 0) {
            const [matched] = remaining.splice(idx, 1)
            if (opts && typeof opts.onAck === 'function') opts.onAck(matched, r)
        }
    }
    return remaining
}

// Merge incoming chat records without truncating earlier dialogue turns when long tasks emit many steps.
export function mergeChatRecords(existing = [], incoming = []) {
    const base = Array.isArray(existing) ? existing.slice() : []
    const unseen = Array.isArray(incoming) ? incoming : []
    if (!unseen.length) return base
    const merged = [...base, ...unseen]
    for (const r of unseen) {
        if (!r) continue
        if (r.event === 'checkpoint' && r.target_seq != null && r.checkpoint) {
            const u = merged.find((x) => x && x.event === 'user' && String(x.seq) === String(r.target_seq))
            if (u) u.checkpoint = r.checkpoint
        } else if (r.event === 'msg_reaction' && r.target_seq != null && r.reaction) {
            const target = merged.find((x) => x && (x.event === 'user' || x.event === 'reply') && String(x.seq) === String(r.target_seq))
            if (target) {
                const list = Array.isArray(target.reactions) ? target.reactions.slice() : []
                if (!list.some((item) => item && r.seq != null && String(item.seq) === String(r.seq))) {
                    list.push({ seq: r.seq, reaction: r.reaction, sender: r.sender || '', from_owner: Boolean(r.from_owner), time: r.time })
                    target.reactions = list
                }
            }
        }
    }
    return merged
}

function renderReactions(list) {
    if (!Array.isArray(list) || !list.length) return ''
    const grouped = new Map()
    for (const item of list) {
        const tok = String((item && item.reaction) || '').trim()
        if (!tok) continue
        const cur = grouped.get(tok) || { reaction: tok, count: 0, senders: [] }
        cur.count += 1
        if (item.sender && !cur.senders.includes(item.sender)) cur.senders.push(item.sender)
        grouped.set(tok, cur)
    }
    if (!grouped.size) return ''
    const pills = [...grouped.values()].map((g) => {
        const tip = g.senders.length ? ` title="${esc(g.senders.join(', '))}"` : ''
        const cnt = g.count > 1 ? `<span class="rc">${g.count}</span>` : ''
        return `<span class="pe-react-pill"${tip}>${esc(g.reaction)}${cnt}</span>`
    }).join('')
    return `<div class="pe-reacts">${pills}</div>`
}

function hasTrailingUnrepliedArtifact(records) {
    for (let i = records.length - 1; i >= 0; i--) {
        const ev = records[i] && records[i].event
        if (ev === 'artifact') return true
        if (ev === 'user' || ev === 'reply' || ev === 'interrupted') return false
    }
    return false
}

export function isMessageRecord(r) {
    if (!r || typeof r !== 'object') return false
    const ev = r.event
    if (ev === 'user' || ev === 'reply' || ev === 'commentary' || ev === 'approval' || ev === 'artifact'
        || ev === 'preview'
        || ev === 'reminder' || ev === 'channel' || ev === 'asleep' || ev === 'spending_limit') return true
    if (ev === 'error') return !r.quiet && Boolean(r.job || r.text || r.error)
    if (ev === 'outcome') return r.end === 'refused'
    if (ev === 'event') {
        const d = r.data || {}
        return Boolean(String(d.text || '').trim()) || Boolean(r.addressed)
    }
    return false
}

function asResultObject(value) {
    if (value && typeof value === 'object' && !Array.isArray(value)) return value
    if (typeof value !== 'string') return null
    const text = value.trim()
    if (!text.startsWith('{')) return null
    try {
        const parsed = JSON.parse(text)
        return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : null
    } catch {
        return null
    }
}

function queuedHandoffPayload(result) {
    const top = asResultObject(result)
    if (!top) return null
    const direct = queuedHandoffFields(top)
    if (direct) return direct
    return top.value !== undefined ? queuedHandoffFields(asResultObject(top.value)) : null
}

function queuedHandoffFields(obj) {
    if (!obj) return null
    const id = String(obj.action_id || '').trim()
    if (!id) return null
    if (obj.status === 'queued_for_room_seat') return obj
    return null
}

function handoffSeq(rec) {
    const n = Number(rec && rec.seq)
    return Number.isFinite(n) ? n : -Infinity
}

function indexHandoffReceipts(records) {
    const map = new Map()
    for (const rec of records || []) {
        if (!rec || rec.event !== 'handoff_status') continue
        const id = String(rec.action_id || '').trim()
        if (!id) continue
        const prev = map.get(id)
        if (!prev || handoffSeq(rec) >= handoffSeq(prev)) map.set(id, rec)
    }
    return map
}

function roomSlug(value) {
    return String(value || '').trim().replace(/^#/, '').toLowerCase()
}

function handoffReceiptCard(queued, receipt) {
    const id = esc(String(queued.action_id || '').trim())
    const status = receipt ? String(receipt.status || '') : ''
    let title
    const bits = []
    if (status === 'delivered') {
        title = tt('已落房', 'Delivered')
        const stamp = when(receipt.resolved_at)
        if (stamp) bits.push(stamp)
        const msg = String(receipt.msg_id || '').trim()
        if (msg) bits.push(msg)
    } else if (status === 'invalidated') {
        title = tt('已作废', 'Invalidated')
    } else if (status === 'skipped') {
        title = tt('已审未发', 'Reviewed, not sent')
    } else {
        title = tt('排队中', 'Queued')
    }
    const landed = roomSlug(receipt && receipt.room)
    if (landed && landed !== roomSlug(queued.room)) bits.push(`#${landed}`)
    const detail = bits.length ? `<p>${esc(bits.join(' · '))}</p>` : ''
    return `<div class="handoff-receipt" data-action-id="${id}"><div class="ah"><b>${esc(title)}</b></div>${detail}</div>`
}

// Pure single-source-of-truth projection from chat records + live state -> typed feed rows + single active phase
// (Plan B / T3 Code model: when an activity group is open and busy, its header owns the ONLY spinner in the feed).
export function deriveFeedModel(records, ctx = {}) {
    const handoffByAction = indexHandoffReceipts(records)
    ctx = { ...ctx, handoffByAction }
    const out = [], approvals = new Map(), childCards = new Map()
    const pendingArtifacts = new Map()
    const pendingLearned = []
    let group = null // the run of actions being gathered
    let lastLimit = -1
    let sawUser = false
    let inBackgroundWake = false
    const unmarkCurrentWakeActivities = () => {
        for (let i = out.length - 1; i >= 0; i--) {
            const row = out[i]
            if (row && row.kind === 'activity' && row.bgWake) {
                row.bgWake = false
                continue
            }
            if (row && row.quietBg && row.quietBg.kind === 'woken') break
            if (!row || !row.quietBg) break
        }
    }
    const isStepFailed = (s) => Boolean(
        s && (
            s.ok === false
            || (s.kind === 'cell' && s.status && s.status !== 'ok' && s.status !== 'finished')
            || (s.kind === 'action' && s.end && s.end !== 'done')
        ),
    )
    const toActionStep = (a) => ({
        kind: 'action',
        seq: a.seq,
        verb: a.verb,
        call: a.call,
        args: a.args,
        object: a.object,
        start: a.start,
        stop: a.stop,
        end: a.end,
        reason: a.reason,
        result: a.result,
        run: a.run,
        time: a.start,
        ...(a.stop && a.start && a.stop > a.start ? { seconds: a.stop - a.start } : {}),
    })
    const findOpenSynthetic = () => (group && [...group.actions].reverse().find((a) => a.synthetic && !a.end)) || null
    const findOpenActionStep = (verb, run) => {
        const searchGroup = (g) => {
            if (!g || !Array.isArray(g.actions)) return null
            for (let ai = g.actions.length - 1; ai >= 0; ai--) {
                const act = g.actions[ai]
                if (!act || !act.synthetic || !Array.isArray(act.steps)) continue
                for (let si = act.steps.length - 1; si >= 0; si--) {
                    const st = act.steps[si]
                    if (st && st.kind === 'action' && !st.end && st.verb === verb && (!run || !st.run || st.run === run)) return st
                }
            }
            return null
        }
        const local = searchGroup(group)
        if (local) return local
        for (let gi = out.length - 1; gi >= 0; gi--) {
            const found = searchGroup(out[gi])
            if (found) return found
        }
        return null
    }
    const settleSynthetic = () => {
        if (!group) return
        for (const a of group.actions) {
            if (a.synthetic && !a.end) {
                const steps = Array.isArray(a.steps) ? a.steps : []
                // Only mark the group failed when the latest substantive step failed (mid-turn probe
                // failures that later recovered stay marked on their own rows).
                const substantive = steps.filter((s) => s && (s.kind === 'skill' || s.kind === 'action' || s.kind === 'error' || (s.kind === 'cell' && isStepFailed(s))))
                const latest = substantive.length ? substantive[substantive.length - 1] : steps[steps.length - 1]
                a.end = isStepFailed(latest) ? 'failed' : 'done'
                const lastStep = steps[steps.length - 1]
                const lastTime = lastStep && (lastStep.stop || lastStep.time)
                if (lastTime) a.stop = lastTime
            }
        }
    }
    const flushLearned = () => {
        if (!pendingLearned.length) return
        while (pendingLearned.length) out.push(pendingLearned.shift())
    }
    const push = (row) => { settleSynthetic(); group = null; flushLearned(); out.push(row) }
    const flushArtifacts = () => {
        if (!pendingArtifacts.size) return
        for (const { rec, idx } of pendingArtifacts.values()) {
            const awaiting = !!rec.request_approval && !records.slice(idx + 1).some((x) => x.event === 'user')
            push({ kind: 'artifact', html: artifactCard(rec, awaiting), artifact: true })
        }
        pendingArtifacts.clear()
    }
    for (let ri = 0; ri < records.length; ri++) {
        const r = records[ri]
        const ev = r.event
        if (HIDDEN.has(ev)) continue
        if (ev === 'handoff_status') continue
        if (ev === 'action') {
            if (r.verb === 'task') {
                settleSynthetic()
                if (!group) { group = { kind: 'activity', actions: [], bgWake: inBackgroundWake }; out.push(group) }
                group.actions.push({ seq: r.seq, verb: r.verb, call: call(r), args: { goal: r.goal, ...(r.send ? { send: r.send } : {}) }, object: r.object, start: r.time, steps: [] })
            } else {
                const syn = findOpenSynthetic()
                if (syn) {
                    syn.steps = syn.steps || []
                    syn.steps.push({ kind: 'action', seq: r.seq, verb: r.verb, call: call(r), args: r.args, object: r.object, start: r.time, time: r.time })
                } else {
                    if (!group) { group = { kind: 'activity', actions: [], bgWake: inBackgroundWake }; out.push(group) }
                    group.actions.push({ seq: r.seq, verb: r.verb, call: call(r), args: r.args, object: r.object, start: r.time, steps: [] })
                }
            }
        } else if (ev === 'task_step') {
            let open = group && [...group.actions].reverse().find((a) => a.verb === 'task' && !a.end)
            if (!open) {
                if (!group) { group = { kind: 'activity', actions: [], bgWake: inBackgroundWake }; out.push(group) }
                // Fold any preceding non-task actions in this same activity run into the unified chronological timeline.
                const foldedSteps = []
                let foldFrom = group.actions.length
                while (foldFrom > 0 && group.actions[foldFrom - 1] && group.actions[foldFrom - 1].verb !== 'task') foldFrom--
                if (foldFrom < group.actions.length) {
                    const leading = group.actions.splice(foldFrom)
                    for (const act of leading) foldedSteps.push(toActionStep(act))
                }
                const firstStart = foldedSteps.length && foldedSteps[0].start != null ? foldedSteps[0].start : r.time
                const firstSeq = foldedSteps.length && foldedSteps[0].seq != null ? foldedSteps[0].seq : r.seq
                open = {
                    seq: firstSeq,
                    verb: 'task',
                    call: sawUser ? tt('工具执行', 'Tool steps') : tt('任务 ·（早期步骤）', 'Task · (earlier steps)'),
                    args: null,
                    object: null,
                    start: firstStart,
                    steps: foldedSteps,
                    synthetic: true,
                    orphan: !sawUser,
                }
                group.actions.push(open)
            }
            open.steps = open.steps || []
            open.steps.push(r)
        } else if (ev === 'outcome') {
            const done = { end: r.end || 'unknown', reason: r.reason || r.summary || '', run: r.run, stop: r.time, ...(r.result !== undefined ? { result: r.result } : {}) }
            const openStep = findOpenActionStep(r.verb, r.run)
            if (openStep) {
                Object.assign(openStep, done)
                if (openStep.stop && openStep.start && openStep.stop > openStep.start) openStep.seconds = openStep.stop - openStep.start
            } else {
                let open = group && [...group.actions].reverse().find((a) => a.verb === r.verb && !a.end)
                if (!open) {
                    for (let gi = out.length - 1; gi >= 0 && !open; gi--) {
                        const candidate = out[gi]
                        if (candidate && Array.isArray(candidate.actions)) {
                            open = [...candidate.actions].reverse().find((a) => a.verb === r.verb && !a.end && (!r.run || !a.run || a.run === r.run))
                        }
                    }
                }
                if (open) Object.assign(open, done)
                else {
                    const syn = r.verb !== 'task' ? findOpenSynthetic() : null
                    if (syn) {
                        syn.steps = syn.steps || []
                        syn.steps.push({ kind: 'action', seq: r.seq, verb: r.verb, call: `${r.verb || 'action'}()`, start: r.time, time: r.time, ...done })
                    } else {
                        // an outcome whose action was said elsewhere (a task that ended later, a skill the tree ran)
                        if (!group) { group = { kind: 'activity', actions: [] }; out.push(group) }
                        group.actions.push({ seq: r.seq, verb: r.verb, call: `${r.verb || 'action'}()`, start: r.time, ...done })
                    }
                }
            }
        } else if (ev === 'action_result') {
            const syn = findOpenSynthetic()
            const lastSynStep = syn && Array.isArray(syn.steps) ? [...syn.steps].reverse().find((s) => s && s.kind === 'action') : null
            if (lastSynStep && lastSynStep.result === undefined) {
                lastSynStep.result = r.result
            } else {
                const last = group && group.actions[group.actions.length - 1]
                if (last && last.result === undefined) last.result = r.result
            }
        } else if (ev === 'user') {
            sawUser = true
            inBackgroundWake = false
            flushArtifacts()
            const via = r.channel ? ` · ${esc(r.channel)}` : ''
            const isDelegated = Boolean(r.delegated || r.from_owner === false)
            const { imagesHtml, filesHtml } = renderAttachments(r.files || [], 'message', ctx)
            const forkBtn = (!ctx.isSubChat && !r.optimistic)
                ? `<button type="button" class="ma" data-act="msg-fork" data-arg="${r.seq}" aria-label="${tt('从此分叉子对话', 'Fork sub-chat from here')}" data-tip="${tt('从此分叉子对话', 'Fork sub-chat from here')}">${icon('branch', 12)}</button>`
                : ''
            const acts = r.optimistic ? '' : `<span class="msg-acts">`
                + `<button type="button" class="ma" data-act="msg-copy" data-arg="${r.seq}" aria-label="${tt('复制', 'Copy')}" data-tip="${tt('复制', 'Copy')}">${icon('copy', 12)}</button>`
                + forkBtn
                + (isDelegated ? '' : `<button type="button" class="ma" data-act="msg-rewind" data-arg="${r.seq}" aria-label="${tt('回退到此处', 'Undo to this point')}" data-tip="${tt('回退到此处', 'Undo to this point')}">${icon('rewind', 12)}</button>`)
                + `</span>`
            const isUnreadOpt = Boolean(r.optimistic && r.unread)
            const foot = `<div class="msg-foot">${r.time ? `<span>${esc(when(r.time))}</span>` : ''}${isUnreadOpt ? `<span class="msg-unread-tag">${tt('未读', 'Unread')}</span>` : ''}${acts}</div>`
            const reactsHtml = renderReactions(r.reactions)
            const hasBody = !!(r.text || filesHtml)
            const sender = isDelegated
                ? `<small>${esc(r.sender || ctx.name)} · ${tt('子任务', 'Delegated')}</small>`
                : `<small>${tt('你', 'you')}${via}</small>`
            const bubbleCls = isDelegated ? 'pe say me delegated' : (isUnreadOpt ? 'pe say me unread' : 'pe say me')
            const bubble = hasBody
                ? `<div class="${bubbleCls}">${sender}${r.text ? `<div class="tx">${renderUserText(r.text)}</div>` : ''}${filesHtml}${reactsHtml}${foot}</div>`
                : `<div class="${bubbleCls} media-only">${sender}${reactsHtml}${foot}</div>`
            const wrapAttr = r.optimistic ? `data-pending="${esc(r.clientId || '')}"` : `data-seq="${r.seq}"`
            if (r.optimistic) {
                // Optimistic placeholder must never prematurely settle an active synthetic tool group.
                out.push({ kind: 'html', optimistic: true, unread: isUnreadOpt, html: `<div class="pe pe-user-wrap${isUnreadOpt ? ' pe-unread-wrap' : ''}" ${wrapAttr}>${imagesHtml}${bubble}</div>` })
            } else {
                push({ kind: 'html', html: `<div class="pe pe-user-wrap" ${wrapAttr}>${imagesHtml}${bubble}</div>` })
            }
        } else if (ev === 'commentary') {
            if (r.text) {
                unmarkCurrentWakeActivities()
                inBackgroundWake = false
                push({ kind: 'html', html: `<div class="pe say commentary" data-seq="${r.seq}"><small>${esc(ctx.name)}</small><div class="md">${markdown(r.text)}</div></div>` })
            }
        } else if (ev === 'reply') {
            unmarkCurrentWakeActivities()
            inBackgroundWake = false
            const reactsHtml = renderReactions(r.reactions)
            const forkBtn = !ctx.isSubChat
                ? `<button type="button" class="ma" data-act="msg-fork" data-arg="${r.seq}" aria-label="${tt('从此分叉子对话', 'Fork sub-chat from here')}" data-tip="${tt('从此分叉子对话', 'Fork sub-chat from here')}">${icon('branch', 12)}</button>`
                : ''
            const foot = `<div class="msg-foot">${r.time ? `<span>${esc(when(r.time))}</span>` : ''}<span class="msg-acts">`
                + `<button type="button" class="ma" data-act="msg-copy" data-arg="${r.seq}" aria-label="${tt('复制 Markdown', 'Copy Markdown')}" data-tip="${tt('复制 Markdown', 'Copy Markdown')}">${icon('copy', 12)}</button>`
                + forkBtn
                + `<button type="button" class="ma" data-act="msg-regen" data-arg="${r.seq}" aria-label="${tt('重新生成', 'Regenerate')}" data-tip="${tt('重新生成', 'Regenerate')}">${icon('retry', 12)}</button>`
                + `</span></div>`
            push({ kind: 'html', html: `<div class="pe say" data-seq="${r.seq}"><small>${esc(ctx.name)}</small>${thought(r.reasoning, ctx, r.seq != null ? `think:${r.seq}` : `think:${out.length}`, r.thinking_seconds)}<div class="md">${markdown(r.text)}</div>${reactsHtml}${foot}</div>` })
            flushArtifacts()
        } else if (ev === 'event') {
            if (r.kind === 'approval.waiting') continue
            const d = r.data || {}
            if (d.text && (d.name || d.from)) {
                push({ kind: 'html', html: `<div class="pe say"><small><span class="k event">${L('event')}</span> · ${esc(d.name || d.from)}</small><div class="tx">${esc(d.text)}</div></div>` })
            } else {
                const kind = r.kind === 'calendar' ? L('calendar') : L('event')
                push({ kind: 'html', html: line('event', kind, esc(eventText(r))), quietBg: { kind: 'event', label: r.kind || 'event', seq: r.seq } })
            }
        } else if (ev === 'calendar') {
            const e = r.entry || {}
            push({ kind: 'html', html: line('event', L('calendar'), esc([e.title, e.at ? when(e.at) : ''].filter(Boolean).join(' · '))) })
        } else if (ev === 'reaction') {
            if (r.node === 'approval_waiting' || r.about === 'needs approval -> remind the owner') continue
            const rawT = r.about || [r.node, typeof r.answer === 'string' ? r.answer : ''].filter(Boolean).join(' → ')
            const t = formatBgText(rawT)
            push({ kind: 'html', html: line('reaction', L('reaction'), esc(t)), quietBg: { kind: 'reaction', label: r.node || 'reaction', seq: r.seq } })
        } else if (ev === 'woken') {
            const rawWhys = (r.why || []).map((w) => (typeof w === 'string' ? w : (w.why || w.kind || JSON.stringify(w))))
            const isRestartResume = rawWhys.includes('resumed_after_restart')
            const why = rawWhys.map((raw) => (raw === 'resumed_after_restart' ? tt('重启后自动恢复工作', 'resumed after restart') : formatBgText(raw))).join(', ')
            inBackgroundWake = !isRestartResume
            push({ kind: 'html', html: line('quiet', tt('唤醒', 'woken'), esc(why) + (r.summarized ? ` <span class="w">— ${tt('早期事件已合并摘要', 'earlier events summarized')}</span>` : ''), 'quiet'), ...(isRestartResume ? {} : { quietBg: { kind: 'woken', label: 'woken', seq: r.seq } }) })
        } else if (ev === 'learned') {
            const t = [r.kind, r.name, r.evidence].filter(Boolean).join(' · ')
            const learnedRow = { kind: 'html', html: line('learned', r.kind === 'memory' ? L('noted') : L('learned'), esc(t)), quietBg: { kind: 'learned', label: r.name || r.kind || 'learned', seq: r.seq, foldAlone: true } }
            const hasOpenGroupActivity = Boolean(group && (findOpenSynthetic() || group.actions.some((a) => !a.end)))
            if (hasOpenGroupActivity) pendingLearned.push(learnedRow)
            else push(learnedRow)
        } else if (ev === 'summary') {
            push({ kind: 'html', html: summaryCard(r) })
        } else if (ev === 'artifact') {
            unmarkCurrentWakeActivities()
            inBackgroundWake = false
            pendingArtifacts.set(String(r.name || 'implementation_plan.md'), { rec: r, idx: ri })
        } else if (ev === 'preview' && r.url) {
            unmarkCurrentWakeActivities()
            inBackgroundWake = false
            push({ kind: 'html', html: previewCard(r) })
        } else if (ev === 'child_chat' && r.child) {
            unmarkCurrentWakeActivities()
            inBackgroundWake = false
            const key = String(r.child)
            const known = childCards.get(key)
            if (known) {
                Object.assign(known.data, r)
            } else {
                const row = { kind: 'child_chat', childChat: true, data: { ...r } }
                childCards.set(key, row)
                push(row)
            }
        } else if (ev === 'channel' && r.owner_code) {
            // binding the owner in a channel: the words are the channel package's own (text: {en, zh})
            const how = (r.text && (typeof r.text === 'object' ? tt(r.text.zh || r.text.en, r.text.en || r.text.zh) : r.text))
                || tt(`请使用你的账号向 ${ctx.name} 发送下方绑定码。`, `Send the code below to ${ctx.name} from your own account in a private chat.`)
            push({ kind: 'html', html: `<div class="pe card"><div class="ah"><b>${tt('绑定渠道账号', 'Bind your account in this channel')}</b><span class="code">${esc(r.owner_code)}</span></div><p>${esc(how)}</p>`
                + (r.expires ? `<small class="exp">${tt(`有效期至 ${clock(r.expires)}。`, `Valid until ${clock(r.expires)}.`)}</small>` : '') + `</div>` })
        } else if (ev === 'channel' && r.pairing) {
            // someone the agent does not know wrote to it: the owner lets them in, or lets the code run out
            const who = r.pairing.name || r.pairing.user || tt('有人', 'Someone')
            push({ kind: 'html', html: `<div class="pe card"><div class="ah"><b>${tt(`${esc(who)} 请求与 ${esc(ctx.name)} 私聊`, `${esc(who)} requested to message ${esc(ctx.name)}`)}</b><span class="code">${esc(r.pairing.code || '')}</span></div>`
                + `<p>${''}${r.pairing.expires ? ' ' + tt(`有效期至 ${clock(r.pairing.expires)}。`, `Valid until ${clock(r.pairing.expires)}.`) : ''}</p>`
                + `<div class="na"><button type="button" class="pri" data-act="pair" data-arg="${esc(r.account || '')}" data-code="${esc(r.pairing.code || '')}">${tt('批准', 'Approve')}</button><button type="button" data-act="customizations" data-arg="connectors">${tt('MCP 与连接器…', 'MCP & Connectors…')}</button></div></div>` })
        } else if (ev === 'review') {
            push({ kind: 'html', html: line('review', L('review'), esc(r.text || r.note || '')), quietBg: { kind: 'learned', label: 'review', seq: r.seq, foldAlone: true } })
        } else if (ev === 'approval') {
            unmarkCurrentWakeActivities()
            inBackgroundWake = false
            const key = r.id || r.code
            const known = key ? approvals.get(key) : null
            if (known) { Object.assign(known.data, r); continue }
            const row = { kind: 'approval', approval: true, data: { ...r } }
            if (key) approvals.set(key, row)
            push(row)
        } else if (ev === 'asleep' || ev === 'spending_limit') {
            unmarkCurrentWakeActivities()
            inBackgroundWake = false
            if (lastLimit === out.length - 1 && lastLimit >= 0) continue
            lastLimit = out.length
            push({ kind: 'html', html: limitCard(r.fix) })
        } else if (ev === 'done') {
            if (r.note) push({ kind: 'html', html: line('quiet', tt('完成', 'done'), esc(formatBgText(r.note)), 'quiet'), quietBg: { kind: 'done', label: 'done', seq: r.seq } })
            else { settleSynthetic(); group = null; flushLearned() }
            inBackgroundWake = false
        } else if (ev === 'error') {
            unmarkCurrentWakeActivities()
            inBackgroundWake = false
            // a turn that failed gets the card; a failure of work in the background is one line
            if (r.job) {
                const idx = records.indexOf(r)
                const info = inspectErrorTurn(records, idx)
                push({ kind: 'failed', failed: r, hadActions: info.canContinue, canRetry: info.canRetry })
            }
            else push({ kind: 'html', html: line('failed', tt('出错', 'error'), esc(r.error)) })
        } else if (ev === 'life') {
            if (r.state === 'started' || r.state === 'stopped') continue // the host starting and quitting: bookkeeping
            const s = { paused: tt('已暂停', 'paused'), resumed: tt('已继续', 'resumed'), 'own paused': tt('已暂停自主运行', 'autonomous mode paused'), 'own resumed': tt('已恢复自主运行', 'autonomous mode resumed') }[r.state] || r.state
            push({ kind: 'html', html: line('quiet', tt('状态', 'state'), esc(s), 'quiet') })
        } else if (ev === 'interrupted') {
            if (r.silent === true && !r.text && !r.resumable_run) {
                settleSynthetic()
                group = null
                flushLearned()
                inBackgroundWake = false
                flushArtifacts()
                continue
            }
            unmarkCurrentWakeActivities()
            inBackgroundWake = false
            // what it had written when it was stopped stays on the screen
            if (r.text) push({ kind: 'html', html: `<div class="pe say cut" data-seq="${r.seq}"><small>${esc(ctx.name)} · ${tt('已停止', 'Stopped')}</small><div class="md">${markdown(r.text)}</div></div>` })
            const idx = records.indexOf(r)
            const canResume = !!r.resumable_run && !ctx.busy && !records.slice(idx + 1).some((x) => x.event === 'user' || x.event === 'woken' || x.event === 'reply')
            const resumeBtn = canResume ? ` <button type="button" class="b" data-act="turn-continue">${icon('play', 12)}${tt('继续未完成任务', 'Continue task')}</button>` : ''
            push({ kind: 'html', html: line('quiet', tt('已停止', 'stopped'), esc(formatInterruptedReason(r)) + resumeBtn, 'quiet') })
            flushArtifacts()
        }
    }
    const live = ctx.live || null
    const hasLiveText = Boolean(live && live.text)
    const hasLiveStep = Boolean(live && live.step)
    const hasStreamingReply = hasLiveText && !hasLiveStep
    const hasCommentaryWithTool = hasLiveText && hasLiveStep
    if (!ctx.busy || hasLiveText) {
        settleSynthetic()
        group = null
        flushLearned()
    }
    flushArtifacts()

    // Promote settled, error-free activity groups from silent background wakes OR pure internal
    // self-evolution actions (`tree_evolve`, `remember`, `learn_skill`, `intend`, `norm`, etc.)
    // into collapsible quietBg rows so internal cognitive plumbing never leaks raw JSON into dialogue.
    for (let i = 0; i < out.length; i++) {
        const row = out[i]
        if (!row || row.kind !== 'activity') continue
        const settledClean = row.actions.length > 0 && row.actions.every((a) => a.end === 'done')
        if (!settledClean) continue
        const isInternalMeta = row.actions.every((a) => INTERNAL_META_VERBS.has(String(a.verb || '')))
        if (!row.bgWake && !isInternalMeta) continue
        const m = activityMetrics(row.actions)
        out[i] = {
            kind: 'html',
            html: activity(row.actions, false, i, ctx),
            quietBg: isInternalMeta
                ? { kind: 'meta', steps: row.actions.length, seconds: m.seconds, seq: row.actions[0]?.seq ?? null, foldAlone: true }
                : { kind: 'activity', steps: m.steps, seconds: m.seconds, seq: row.actions[0]?.seq ?? null },
        }
    }

    const bgMode = backgroundActivityMode(ctx && ctx.backgroundActivity)
    const folded = foldQuietBackground(out, { hide: bgMode === 'hidden' })
    const optimisticUnreadRows = []
    const mainFolded = []
    for (const row of folded) {
        if (row && row.optimistic && row.unread) optimisticUnreadRows.push(row)
        else mainFolded.push(row)
    }
    let last = null
    for (let i = mainFolded.length - 1; i >= 0; i--) {
        if (!mainFolded[i].artifact && !mainFolded[i].optimistic) { last = mainFolded[i]; break }
    }
    const hasWaitingApproval = Boolean(last && last.kind === 'approval' && (!last.data.state || last.data.state === 'waiting'))
    const hasOpenActivity = Boolean(last && last.kind === 'activity' && last.actions.some((a) => !a.end))
    const silentBgRunning = bgMode === 'hidden'
        && Boolean(ctx && ctx.runningKind && SILENT_BG_KINDS.has(ctx.runningKind))
        && !hasLiveText
        && !hasWaitingApproval

    // Single active phase state machine (total partition — guarantees at most ONE active indicator in the feed).
    let phase = 'idle'
    if (hasWaitingApproval) phase = 'waiting_approval'
    else if (hasCommentaryWithTool) phase = 'commentary_tool'
    else if (hasStreamingReply) phase = 'replying'
    else if (silentBgRunning) phase = 'idle'
    else if (ctx.busy && hasOpenActivity) phase = 'activity_group'
    else if (live && (live.step || live.reasoning || ctx.busy)) phase = 'standalone_live'
    else if (ctx.busy) phase = 'standalone_working'

    const recordHtml = mainFolded.map((row, rowIdx) => {
        if (row.html) return row.html
        if (row.approval) return approvalCard(row.data, ctx)
        if (row.childChat) return childChatCard(row.data, ctx)
        if (row.failed) return failedCard(row.failed, row.hadActions, row.canRetry)
        return activity(row.actions, phase === 'activity_group' && row === last, rowIdx, ctx)
    })

    let insertAt = recordHtml.length
    if (hasTrailingUnrepliedArtifact(records)) {
        while (insertAt > 0 && mainFolded[insertAt - 1] && mainFolded[insertAt - 1].artifact) insertAt--
    }

    const html = recordHtml.slice()
    const now = typeof ctx.now === 'number' ? ctx.now : null
    if (phase === 'commentary_tool') {
        html.splice(
            insertAt,
            0,
            liveCommentaryRow(live, ctx),
            liveRow({ ...live, text: '', reasoning: '' }, ctx, now),
        )
    } else if (phase === 'replying') {
        html.splice(insertAt, 0, liveRow({ ...live, step: null }, ctx, now))
    } else if (phase === 'standalone_live') {
        html.splice(insertAt, 0, liveRow(live, ctx, now))
    } else if (phase === 'standalone_working') {
        html.splice(insertAt, 0, working(ctx))
    }

    // Inline unread queued user messages appear chronologically after the active turn's live output,
    // replacing the old composer queue drawer with direct IM-style bubbles + interrupt/edit/recall.
    const queuedList = Array.isArray(ctx && ctx.queued) ? ctx.queued : []
    for (const item of queuedList) {
        if (!item || !item.id) continue
        html.push(renderUnreadBubble(item, ctx))
    }
    for (const optRow of optimisticUnreadRows) {
        if (optRow && optRow.html) html.push(optRow.html)
    }

    return { phase, recordHtml, html, insertAt }
}

// The rows of a chat's persisted records (without trailing standalone live/working indicator).
export function rows(records, ctx) {
    return deriveFeedModel(records, ctx).recordHtml
}

// Full rendered feed HTML (records + single mutually-exclusive active phase indicator if applicable).
export function renderFeed(records, ctx) {
    return deriveFeedModel(records, ctx).html
}

const BG_TEXT_MAP = {
    'open quiet time': ['空闲漫想', 'open quiet time'],
    'open quiet time within my waking pace -> endogenous wandering thought': ['空闲漫想', 'open quiet time'],
    'open quiet time within my waking pace → endogenous wandering thought': ['空闲漫想', 'open quiet time'],
    'active_idle': ['空闲漫想', 'open quiet time'],
    'continuing my train of thought': ['延续思绪', 'continuing thought'],
    'a substantive turn or action settled -> continue my own train of thought': ['延续思绪', 'continuing thought'],
    'a substantive turn or action settled → continue my own train of thought': ['延续思绪', 'continuing thought'],
    'thought_momentum': ['延续思绪', 'continuing thought'],
    'saved thread or intention due (time or event) -> pick it back up': ['到期想法跟进', 'due intention'],
    'saved thread or intention due (time or event) → pick it back up': ['到期想法跟进', 'due intention'],
    'what piled up while i was asleep': ['醒来查看积压事项', 'what piled up while asleep'],
    'initial world observation': ['初始环境观察', 'initial observation'],
    'quiet': ['静默', 'quiet'],
    'no reply needed': ['无需回复', 'no reply needed'],
    'quiet review done': ['静默复盘完成', 'quiet review done'],
}

function formatBgText(raw) {
    const s = String(raw || '').trim()
    if (!s) return ''
    const hit = BG_TEXT_MAP[s.toLowerCase()]
    return hit ? tt(hit[0], hit[1]) : s
}

function renderUnreadBubble(item, ctx = {}) {
    const id = String(item.id || '')
    const text = String(item.text || '')
    const held = Boolean(ctx && ctx.queueHeld)
    const editing = Boolean(ctx && ctx.editingQueueId && String(ctx.editingQueueId) === id)
    const { imagesHtml, filesHtml } = renderAttachments(item.files || [], 'message', ctx)
    if (editing) {
        return `<div class="pe pe-user-wrap pe-unread-wrap editing" data-queue-id="${esc(id)}">`
            + `${imagesHtml}`
            + `<div class="pe say me unread editing"><small>${tt('你', 'you')}</small>`
            + `<textarea class="unread-edit" rows="2" aria-label="${tt('编辑未读消息', 'Edit unread message')}">${esc(text)}</textarea>`
            + `${filesHtml}`
            + `<div class="msg-foot unread-edit-acts">`
            + `<button type="button" class="b quiet" data-act="queue-cancel">${tt('取消', 'Cancel')}</button>`
            + `<button type="button" class="b pri" data-act="queue-save">${tt('保存', 'Save')}</button>`
            + `</div></div></div>`
    }
    const statusTag = `<span class="msg-unread-tag${held ? ' held' : ''}">${held ? tt('已暂停', 'Paused') : tt('未读', 'Unread')}</span>`
    const interruptBtn = `<button type="button" class="ma-pill pri" data-act="queue-now" data-arg="${esc(id)}" data-tip="${esc(tt('打断当前任务并立即处理', 'Interrupt current turn and handle now'))}">${icon('send', 11)}<span>${tt('立即处理', 'Send now')}</span></button>`
    const resumeBtn = held
        ? `<button type="button" class="ma-pill" data-act="queue-resume">${icon('play', 11)}<span>${tt('继续', 'Resume')}</span></button>`
        : ''
    const editBtn = `<button type="button" class="ma" data-act="queue-edit" data-arg="${esc(id)}" aria-label="${tt('编辑', 'Edit')}" data-tip="${tt('编辑', 'Edit')}">${icon('edit', 12)}</button>`
    const recallBtn = `<button type="button" class="ma" data-act="queue-remove" data-arg="${esc(id)}" aria-label="${tt('撤回', 'Recall')}" data-tip="${tt('撤回', 'Recall')}">${icon('trash', 12)}</button>`
    const foot = `<div class="msg-foot unread-foot">${item.queued ? `<span>${esc(when(item.queued))}</span>` : ''}${statusTag}<span class="unread-acts">${interruptBtn}${resumeBtn}${editBtn}${recallBtn}</span></div>`
    const hasBody = !!(text || filesHtml)
    const bubble = hasBody
        ? `<div class="pe say me unread"><small>${tt('你', 'you')}</small>${text ? `<div class="tx">${renderUserText(text)}</div>` : ''}${filesHtml}${foot}</div>`
        : `<div class="pe say me unread media-only"><small>${tt('你', 'you')}</small>${foot}</div>`
    return `<div class="pe pe-user-wrap pe-unread-wrap" data-queue-id="${esc(id)}">${imagesHtml}${bubble}</div>`
}

function foldQuietBackground(out, { hide = false } = {}) {
    const res = []
    let run = []
    const flushRun = () => {
        if (!run.length) return
        if (hide) {
            run = []
            return
        }
        if (run.length === 1 && !run[0].quietBg.foldAlone) {
            res.push(run[0])
            run = []
            return
        }
        let events = 0, wakes = 0, reactions = 0, dones = 0, steps = 0, dur = 0, learned = 0, meta = 0
        let lastEventKind = ''
        for (const item of run) {
            const k = item.quietBg.kind
            if (k === 'event') { events++; if (item.quietBg.label) lastEventKind = item.quietBg.label }
            else if (k === 'woken') wakes++
            else if (k === 'reaction') reactions++
            else if (k === 'done') dones++
            else if (k === 'learned') learned++
            else if (k === 'meta') {
                meta += Number(item.quietBg.steps || 1)
                dur += Number(item.quietBg.seconds || 0)
            } else if (k === 'activity') {
                steps += Number(item.quietBg.steps || 0)
                dur += Number(item.quietBg.seconds || 0)
            }
        }
        const parts = []
        if (events) parts.push(tt(`${events} 条事件`, events === 1 ? '1 event' : `${events} events`) + (lastEventKind && events === run.length ? ` (${lastEventKind})` : ''))
        if (wakes) parts.push(tt(`${wakes} 次唤醒`, wakes === 1 ? '1 wake' : `${wakes} wakes`))
        else if (reactions && !events) parts.push(tt(`${reactions} 条反应`, reactions === 1 ? '1 reaction' : `${reactions} reactions`))
        if (dones && !wakes) parts.push(tt(`${dones} 次静默完成`, dones === 1 ? '1 silent turn' : `${dones} silent turns`))
        if (steps) parts.push(tt(`${steps} 步`, steps === 1 ? '1 step' : `${steps} steps`))
        const evo = learned || meta ? Math.max(learned, meta) : 0
        if (evo) parts.push(tt(`${evo} 项记录`, evo === 1 ? '1 update' : `${evo} updates`))
        const durText = dur >= 0.5 ? seconds(dur) : ''
        if (durText) parts.push(durText)
        const label = wakes || dones || steps ? tt('后台观察', 'Background') : evo && !events ? tt('后台记录', 'Internal') : tt('后台事件', 'Events')
        const dk = `bg:${run[0].quietBg.seq ?? res.length}`
        // Omit redundant `reaction` rows immediately preceding their own `woken` row so each wake
        // renders once instead of duplicating the trigger description verbatim.
        const inner = run
            .filter((item, idx) => !(item.quietBg.kind === 'reaction' && run[idx + 1]?.quietBg?.kind === 'woken'))
            .map((item) => item.html)
            .join('')
        res.push({
            html: `<details class="pe quiet-run" data-dk="${esc(dk)}"><summary><span class="k quiet">${esc(label)}</span><span class="t">${esc(parts.join(' · ') || tt(`${run.length} 条记录`, `${run.length} items`))}</span></summary><div class="qr-list">${inner}</div></details>`,
        })
        run = []
    }
    for (const row of out) {
        if (row && row.quietBg) {
            run.push(row)
        } else {
            flushRun()
            res.push(row)
        }
    }
    flushRun()
    return res
}

function formatInterruptedReason(r) {
    const code = String((r && r.reason_code) || '').trim()
    const raw = String((r && r.reason) || '').trim()
    if (code === 'owner_stopped' || raw === 'the owner stopped it' || raw === 'stopped' || !raw) {
        return tt('已手动停止', 'Stopped by user')
    }
    if (code === 'host_quit' || raw === 'the host quit') {
        return tt('服务已停止', 'Host stopped')
    }
    if (code === 'unexpected_shutdown' || raw === 'interrupted by unexpected shutdown') {
        return tt('服务异常中断', 'Interrupted by unexpected shutdown')
    }
    if (code === 'reaction_stopped' || raw.startsWith('the reaction ')) {
        const m = raw.match(/^the reaction (.+?) stopped it$/)
        return m ? tt(`规则「${m[1]}」已停止`, `Stopped by rule "${m[1]}"`) : tt('规则已停止', 'Stopped by rule')
    }
    return raw
}

function line(kind, labelText, html, cls = '') {
    return `<div class="pe line ${cls}"><span class="k ${kind}">${esc(labelText)}</span><span class="t">${html}</span></div>`
}

// Normalize `ctx.thinking` into SSOT general.thinking values ('collapsed' | 'expanded' | 'hidden'),
// keeping backward compatibility for callers passing booleans.
export function thinkingMode(val) {
    if (val === 'collapsed' || val === 'expanded' || val === 'hidden') return val
    if (val === false) return 'hidden'
    return 'collapsed'
}

// Normalize `ctx.backgroundActivity` into SSOT general.background_activity values ('hidden' | 'collapsed').
export function backgroundActivityMode(val) {
    if (val === 'collapsed') return 'collapsed'
    return 'hidden'
}

function thoughtSummaryLabel(sec) {
    const d = typeof sec === 'number' && Number.isFinite(sec) ? fmtDur(sec) : ''
    return d ? tt(`已思考 ${d}`, `Thought for ${d}`) : tt('思考过程', 'Thinking')
}

// Thinking that came with a reply, closed until it is opened (and omitted when hidden in Settings).
function thought(text, ctx, dk = '', seconds = null) {
    if (!text || thinkingMode(ctx.thinking) === 'hidden') return ''
    return `<details class="thinking"${dk ? ` data-dk="${esc(dk)}"` : ''}><summary>${icon('right', 12)}<span>${esc(thoughtSummaryLabel(seconds))}</span></summary><div class="tx">${esc(text)}</div></details>`
}

const badge = (end) => (end ? `<span class="oc ${esc(end)}">${outcome(end)}</span>` : `<span class="oc pending"><span class="spin"></span>${outcome('pending')}</span>`)

export function fmtDur(sec) {
    if (typeof sec !== 'number' || !Number.isFinite(sec) || sec < 0) return ''
    if (sec < 0.05) return ''
    if (sec < 1) return `${Math.round(sec * 1000)}ms`
    if (sec < 10) return `${sec.toFixed(1)}s`
    if (sec < 60) return `${Math.round(sec)}s`
    return `${Math.floor(sec / 60)}m ${Math.round(sec % 60)}s`
}

function durSpan(s) {
    const raw = typeof s.seconds === 'number'
        ? s.seconds
        : (typeof s.duration === 'number' ? s.duration : (s.result && typeof s.result.seconds === 'number' ? s.result.seconds : null))
    const d = fmtDur(raw)
    return d ? `<span class="ts-dur">${esc(d)}</span>` : ''
}

function safeHttpUrl(url) {
    const raw = String(url || '').trim()
    return /^https?:\/\//i.test(raw) ? raw : ''
}

function fileLink(path, line = null, labelText = null) {
    const clean = String(path || '').trim()
    if (!clean) return ''
    const ln = line != null && Number(line) > 0 ? Math.floor(Number(line)) : null
    if (labelText) {
        return `<button type="button" class="ts-file" data-act="open-file" data-path="${esc(clean)}"${ln ? ` data-line="${esc(String(ln))}"` : ''} title="${esc(clean)}">${esc(labelText)}</button>`
    }
    const base = baseNameOf(clean)
    const badgeHtml = fileExtBadgeHtml(clean)
    return `<button type="button" class="ts-file" data-act="open-file" data-path="${esc(clean)}"${ln ? ` data-line="${esc(String(ln))}"` : ''} title="${esc(clean)}">${badgeHtml}<span class="ts-fname">${esc(base)}</span></button>`
}

export function formatSkillStep(s, dk = '') {
    const ok = s.ok !== false
    const mark = `<span class="${ok ? 'ts-ok' : 'ts-err'}">${ok ? '✓' : '×'}</span>`
    const dur = durSpan(s)
    const hasStructured = Boolean(s.skill || (s.args && typeof s.args === 'object') || (s.result && typeof s.result === 'object'))
    // Legacy bare task_step (no skill/args/result): single clean row, no empty disclosure.
    if (!hasStructured) {
        return `<div class="ts-row ${ok ? '' : 'err'}">${mark}<span class="ts-t">${esc(s.label || 'skill')}</span>${dur}</div>`
    }

    const a = s.args && typeof s.args === 'object' ? s.args : {}
    const r = s.result && typeof s.result === 'object' ? s.result : {}
    const cat = skillCategory(s.skill)
    const errText = String(r.error || r.message || s.error || '').trim()
    const dkAttr = dk ? ` data-dk="${esc(dk)}"` : ''

    if (cat === 'read') {
        const path = readPathOf(s)
        const range = readRangeInfo(s)
        const fallbackTitle = String(a.title || s.label || '').replace(/^Read\s+/i, '').trim()
        const cleanFallback = fallbackTitle && !isGenericSkillWord(fallbackTitle) ? clipSingleLine(fallbackTitle, 72) : ''
        const head = path
            ? `${mark}<span class="ts-verb">${esc(tt('读取', 'Read'))}</span>${fileLink(path, range.startLine)}${range.text ? `<span class="ts-meta">${esc(range.text)}</span>` : ''}${dur}`
            : (cleanFallback
                ? `${mark}<span class="ts-verb">${esc(tt('读取', 'Read'))}</span><span class="ts-t">${esc(cleanFallback)}</span>${dur}`
                : `${mark}<span class="ts-verb">${esc(tt('读取文件', 'Read file'))}</span>${dur}`)
        if (!ok) {
            const msg = errText || s.label || tt('读取失败', 'Read failed')
            return `<details class="ts-det err"${dkAttr}><summary>${head}</summary><div class="ts-body"><pre class="ts-err-msg">${esc(pretty(msg))}</pre></div></details>`
        }
        return `<div class="ts-row ts-skill">${head}</div>`
    }

    if (cat === 'write') {
        const path = String(a.path || a.file || r.path || '').trim()
        const verb = r.created === true ? tt('新建', 'Create') : tt('编辑', 'Edit')
        const emptyVerb = r.created === true ? tt('新建文件', 'Create file') : tt('编辑文件', 'Edit file')
        let statHtml = ''
        if (typeof r.added === 'number' || typeof r.removed === 'number') {
            const parts = []
            if (typeof r.added === 'number') parts.push(`<span class="ts-add">+${r.added}</span>`)
            if (typeof r.removed === 'number') parts.push(`<span class="ts-del">-${r.removed}</span>`)
            statHtml = `<span class="ts-diff-stat">${parts.join(' ')}</span>`
        } else if (typeof r.lines === 'number') {
            statHtml = `<span class="ts-meta">${esc(tt(`${r.lines} 行`, `${r.lines} lines`))}</span>`
        }
        const fallbackTitle = String(a.title || s.label || '').replace(/^(?:Write|Edit|Create|Delete)\s+/i, '').trim()
        const cleanFallback = fallbackTitle && !isGenericSkillWord(fallbackTitle) ? clipSingleLine(fallbackTitle, 72) : ''
        const head = path
            ? `${mark}<span class="ts-verb">${esc(verb)}</span>${fileLink(path)}${statHtml}${dur}`
            : (cleanFallback
                ? `${mark}<span class="ts-verb">${esc(verb)}</span><span class="ts-t">${esc(cleanFallback)}</span>${statHtml}${dur}`
                : `${mark}<span class="ts-verb">${esc(emptyVerb)}</span>${statHtml}${dur}`)
        const bodyParts = []
        if (!ok) {
            const conflictNote = r.conflict ? tt('冲突：文件已被修改', 'Conflict: file changed on disk') : ''
            const msg = [conflictNote, errText].filter(Boolean).join('\n') || tt('写入失败', 'Write failed')
            bodyParts.push(`<pre class="ts-err-msg">${esc(pretty(msg))}</pre>`)
        }
        if (r.diff) {
            bodyParts.push(`<div class="pg-diff ts-diff">${diffHtml(String(r.diff))}</div>`)
            if (r.diff_truncated || r.truncated) {
                bodyParts.push(`<div class="ts-note">${esc(tt('差异已截断', 'Diff truncated'))}</div>`)
            }
        }
        if (bodyParts.length) {
            return `<details class="ts-det${ok ? '' : ' err'}"${dkAttr}><summary>${head}</summary><div class="ts-body">${bodyParts.join('')}</div></details>`
        }
        return `<div class="ts-row ts-skill${ok ? '' : ' err'}">${head}</div>`
    }

    if (cat === 'run') {
        const rawCmd = a.command ?? a.cmd ?? r.command
        const cmdFull = rawCmd != null && rawCmd !== '' ? formatCmd(rawCmd) : ''
        const labelStrip = String(s.label || '').replace(/^(?:Run|Start|Execute)\s+/i, '').trim()
        const preview = cleanRunPreview(cmdFull || a.title || '', labelStrip)
        const exitCode = typeof r.exit_code === 'number' ? r.exit_code : null
        const exitBadge = exitCode !== null && exitCode !== 0
            ? `<span class="ts-exit err">exit ${esc(String(exitCode))}</span>`
            : ''
        const head = preview
            ? `${mark}<span class="ts-verb">${esc(tt('运行', 'Run'))}</span><code class="ts-cmd-prev">${esc(preview)}</code>${exitBadge}${dur}`
            : `${mark}<span class="ts-verb">${esc(tt('运行命令', 'Run command'))}</span>${exitBadge}${dur}`

        const bodyParts = []
        if (cmdFull) bodyParts.push(`<pre class="ts-cmd">$ ${esc(pretty(cmdFull))}</pre>`)
        const kv = []
        if (a.cwd) kv.push(`<span><b>cwd</b> ${esc(String(a.cwd))}</span>`)
        if (exitCode !== null) kv.push(`<span><b>exit_code</b> ${esc(String(exitCode))}</span>`)
        else if (r.status) kv.push(`<span><b>status</b> ${esc(String(r.status))}</span>`)
        if (Array.isArray(a.env_keys) && a.env_keys.length) {
            kv.push(`<span><b>env</b> ${esc(a.env_keys.map(String).join(', '))}</span>`)
        }
        if (r.process_id) kv.push(`<span><b>pid</b> ${esc(String(r.process_id))}</span>`)
        if (kv.length) bodyParts.push(`<div class="ts-kv">${kv.join(' · ')}</div>`)

        const outRaw = r.output ?? r.stdout ?? r.stderr ?? r.text ?? ''
        if (outRaw) {
            bodyParts.push(`<pre class="ts-out">${esc(pretty(String(outRaw)))}</pre>`)
        }
        if (r.output_truncated || r.truncated || r.output_file) {
            const notes = []
            if (r.output_truncated || r.truncated) notes.push(tt('输出已截断', 'Output truncated'))
            if (r.output_file) notes.push(`${tt('完整输出', 'Full output')}: ${r.output_file}`)
            bodyParts.push(`<div class="ts-note">${esc(notes.join(' · '))}</div>`)
        }
        if (!ok && errText && !String(outRaw).includes(errText)) {
            bodyParts.push(`<pre class="ts-err-msg">${esc(pretty(errText))}</pre>`)
        }
        if (bodyParts.length) {
            return `<details class="ts-det${ok ? '' : ' err'}"${dkAttr}><summary>${head}</summary><div class="ts-body">${bodyParts.join('')}</div></details>`
        }
        return `<div class="ts-row ts-skill${ok ? '' : ' err'}">${head}</div>`
    }

    if (cat === 'web_search') {
        const rawQuery = String(a.query || a.q || r.query || a.title || s.label || '').replace(/^Search\s+/i, '').trim()
        const query = isGenericSkillWord(rawQuery) ? '' : rawQuery
        const items = Array.isArray(r.items) ? r.items : []
        const count = typeof r.count === 'number' ? r.count : (typeof r.results === 'number' ? r.results : items.length)
        const countHtml = ok && (items.length > 0 || typeof r.count === 'number' || typeof r.results === 'number')
            ? `<span class="ts-meta">(${esc(tt(`${count} 条结果`, `${count} results`))})</span>`
            : ''
        const head = `${mark}<span class="ts-verb">${esc(tt('搜索', 'Search'))}</span>${query ? `<span class="ts-t">${esc(query)}</span>` : ''}${countHtml}${dur}`
        const bodyParts = []
        if (items.length) {
            const list = items.map((it) => {
                const title = String((it && it.title) || (it && it.url) || '').trim()
                const rawUrl = String((it && it.url) || '').trim()
                const safe = safeHttpUrl(rawUrl)
                if (safe) {
                    return `<li><a class="ts-link" href="${esc(safe)}" target="_blank" rel="noopener noreferrer">${esc(title || safe)}</a><span class="ts-meta">${esc(safe)}</span></li>`
                }
                return `<li><span class="ts-link-plain">${esc(title || rawUrl)}</span></li>`
            }).join('')
            bodyParts.push(`<ul class="ts-links">${list}</ul>`)
        }
        if (!ok || errText) {
            bodyParts.push(`<pre class="ts-err-msg">${esc(pretty(errText || tt('搜索失败', 'Search failed')))}</pre>`)
        }
        if (bodyParts.length) {
            return `<details class="ts-det${ok ? '' : ' err'}"${dkAttr}><summary>${head}</summary><div class="ts-body">${bodyParts.join('')}</div></details>`
        }
        return `<div class="ts-row ts-skill${ok ? '' : ' err'}">${head}</div>`
    }

    if (cat === 'browser') {
        const sk = String(s.skill || '').toLowerCase()
        const verb = sk === 'fetch'
            ? tt('抓取', 'Fetch')
            : (sk === 'navigate' || sk.endsWith('.navigate') ? tt('打开', 'Navigate') : (sk.startsWith('browser.') ? `${tt('浏览器', 'Browser')} · ${sk.slice(8)}` : tt('浏览器', 'Browser')))
        const target = String(a.url || r.url || a.target || a.selector || a.text || '').trim()
        const status = r.status_code ?? r.status
        const title = String(r.title || '').trim()
        const metaParts = []
        if (status != null && status !== '') metaParts.push(String(status))
        if (title) metaParts.push(clipSingleLine(title, 48))
        const head = `${mark}<span class="ts-verb">${esc(verb)}</span><span class="ts-t">${esc(clipSingleLine(target || s.label || verb, 72))}</span>`
            + (metaParts.length ? `<span class="ts-meta">${esc(metaParts.join(' · '))}</span>` : '')
            + dur
        const bodyParts = []
        const safe = safeHttpUrl(a.url || r.url || '')
        if (safe) bodyParts.push(`<div class="ts-kv"><a class="ts-link" href="${esc(safe)}" target="_blank" rel="noopener noreferrer">${esc(safe)}</a></div>`)
        if (title) bodyParts.push(`<div class="ts-kv"><b>title</b> ${esc(title)}</div>`)
        const extra = r.content || r.text || r.preview || ''
        if (extra) bodyParts.push(`<pre class="ts-out">${esc(pretty(String(extra)))}</pre>`)
        if (!ok || errText) bodyParts.push(`<pre class="ts-err-msg">${esc(pretty(errText || tt('操作失败', 'Action failed')))}</pre>`)
        if (bodyParts.length) {
            return `<details class="ts-det${ok ? '' : ' err'}"${dkAttr}><summary>${head}</summary><div class="ts-body">${bodyParts.join('')}</div></details>`
        }
        return `<div class="ts-row ts-skill${ok ? '' : ' err'}">${head}</div>`
    }

    if (cat === 'mcp') {
        const sk = String(s.skill || '')
        const toolRaw = a.tool || a.name || (sk.toLowerCase().startsWith('mcp.') ? sk.slice(4) : (sk.toLowerCase().startsWith('mcp:') ? sk.slice(4) : '')) || s.label || 'tool'
        const toolName = a.server && !String(toolRaw).includes(a.server) ? `${a.server}/${toolRaw}` : String(toolRaw)
        const outcomeHint = !ok && errText ? clipSingleLine(errText, 56) : (typeof r.summary === 'string' ? clipSingleLine(r.summary, 56) : '')
        const head = `${mark}<span class="ts-verb">MCP</span><span class="ts-t">${esc(toolName)}</span>`
            + (outcomeHint ? `<span class="ts-meta">${esc(outcomeHint)}</span>` : '')
            + dur
        const bodyParts = []
        const callArgs = a.arguments ?? a.args
        if (callArgs && typeof callArgs === 'object' && Object.keys(callArgs).length) {
            bodyParts.push(`<div class="dk">${esc(tt('参数', 'Arguments'))}</div><pre class="ts-out">${esc(pretty(callArgs))}</pre>`)
        }
        if (r.value !== undefined && r.value !== null && r.value !== '') {
            bodyParts.push(`<pre class="ts-out">${esc(pretty(r.value))}</pre>`)
        } else if (r.output !== undefined && r.output !== null && r.output !== '') {
            bodyParts.push(`<pre class="ts-out">${esc(pretty(r.output))}</pre>`)
        }
        if (!ok || errText) {
            bodyParts.push(`<pre class="ts-err-msg">${esc(pretty(errText || tt('调用失败', 'MCP call failed')))}</pre>`)
        }
        if (bodyParts.length) {
            return `<details class="ts-det${ok ? '' : ' err'}"${dkAttr}><summary>${head}</summary><div class="ts-body">${bodyParts.join('')}</div></details>`
        }
        return `<div class="ts-row ts-skill${ok ? '' : ' err'}">${head}</div>`
    }

    // Structured unknown skill
    const verb = String(s.skill || 'skill')
    const lbl = s.label && String(s.label) !== verb ? clipSingleLine(String(s.label), 72) : ''
    const head = `${mark}<span class="ts-verb">${esc(verb)}</span>${lbl ? `<span class="ts-t">${esc(lbl)}</span>` : ''}${dur}`
    const bodyParts = []
    if (s.args && typeof s.args === 'object' && Object.keys(s.args).length) {
        bodyParts.push(`<div class="dk">${esc(tt('参数', 'Args'))}</div><pre class="ts-out">${esc(pretty(s.args))}</pre>`)
    }
    if (s.result && typeof s.result === 'object' && Object.keys(s.result).length) {
        bodyParts.push(`<div class="dk">${esc(tt('结果', 'Result'))}</div><pre class="ts-out">${esc(pretty(s.result))}</pre>`)
    }
    if (!ok && errText && !bodyParts.length) {
        bodyParts.push(`<pre class="ts-err-msg">${esc(pretty(errText))}</pre>`)
    }
    if (bodyParts.length) {
        return `<details class="ts-det${ok ? '' : ' err'}"${dkAttr}><summary>${head}</summary><div class="ts-body">${bodyParts.join('')}</div></details>`
    }
    return `<div class="ts-row ts-skill${ok ? '' : ' err'}">${head}</div>`
}

function formatMergedRead(chunks, dk = '') {
    const path = readPathOf(chunks[0])
    const ranges = chunks.map(readRangeInfo)
    const starts = ranges.map((x) => x.startLine).filter((n) => n != null)
    const ends = ranges.map((x) => x.endLine ?? x.startLine).filter((n) => n != null)
    const minLine = starts.length ? Math.min(...starts) : null
    const maxLine = ends.length ? Math.max(...ends) : null
    let combinedSpan = ''
    if (minLine != null) {
        combinedSpan = maxLine != null && maxLine !== minLine ? `#L${minLine}-${maxLine}` : `#L${minLine}`
    } else {
        const offs = ranges.map((x) => x.offset).filter((n) => typeof n === 'number')
        const endOffs = ranges.map((x) => x.endOffset).filter((n) => typeof n === 'number')
        if (offs.length && endOffs.length) combinedSpan = `${Math.min(...offs)}–${Math.max(...endOffs)} B`
    }
    const totalSec = chunks.reduce((acc, c) => {
        const v = typeof c.seconds === 'number' ? c.seconds : (c.result && typeof c.result.seconds === 'number' ? c.result.seconds : 0)
        return acc + (Number.isFinite(v) ? v : 0)
    }, 0)
    const totalDur = fmtDur(totalSec)
    const meta = [combinedSpan, tt(`${chunks.length} 次`, `${chunks.length} chunks`)].filter(Boolean).join(' · ')
    const head = `<span class="ts-ok">✓</span><span class="ts-verb">${esc(tt('读取', 'Read'))}</span>`
        + fileLink(path, minLine)
        + `<span class="ts-meta">${esc(meta)}</span>`
        + (totalDur ? `<span class="ts-dur">${esc(totalDur)}</span>` : '')
    const items = chunks.map((c, idx) => {
        const r = ranges[idx]
        const cdur = durSpan(c)
        return `<div class="ts-row ts-chunk"><span class="ts-ok">·</span>${fileLink(path, r.startLine, r.text || tt(`第 ${idx + 1} 段`, `chunk ${idx + 1}`))}${cdur}</div>`
    }).join('')
    return `<details class="ts-det ts-merged-read"${dk ? ` data-dk="${esc(dk)}"` : ''}><summary>${head}</summary><div class="ts-body ts-chunks">${items}</div></details>`
}

function groupTaskSteps(steps, { thinking = true } = {}) {
    const hasSkills = steps.some((s) => s && s.kind === 'skill')
    const out = []
    for (let i = 0; i < steps.length; ) {
        const s = steps[i]
        if (s && s.kind === 'thought' && (!thinking || !String(s.text || '').trim())) {
            i++
            continue
        }
        // Hide redundant succeeded <python> cell wrappers when structured skill steps are present
        // (prevents child-before-parent reverse ordering and duplicate noise on legacy & live runs).
        if (hasSkills && s && s.kind === 'cell' && (!s.status || s.status === 'ok' || s.status === 'finished')) {
            i++
            continue
        }
        const isOkRead = s && s.kind === 'skill' && s.ok !== false && skillCategory(s.skill) === 'read' && readPathOf(s)
        if (isOkRead) {
            const path = readPathOf(s)
            let j = i + 1
            while (
                j < steps.length
                && steps[j]
                && steps[j].kind === 'skill'
                && steps[j].ok !== false
                && skillCategory(steps[j].skill) === 'read'
                && readPathOf(steps[j]) === path
            ) j++
            if (j - i > 1) {
                out.push({ mergedRead: true, chunks: steps.slice(i, j), keyIdx: i })
                i = j
                continue
            }
        }
        out.push({ step: s, keyIdx: i })
        i++
    }
    return out
}

function withStepKey(html, key) {
    if (!html || !key) return html
    return html.replace(/^<([a-zA-Z0-9-]+)/, `<$1 data-step-key="${esc(key)}"`)
}

function stepLine(s, isLastLive, { hasSkills = false, dk = '', thinking = true } = {}) {
    const k = s.kind || 'status'
    if (k === 'thought') {
        const txt = String(s.text || '').trim()
        if (!thinking || !txt) return ''
        const d = fmtDur(typeof s.seconds === 'number' ? s.seconds : null)
        const label = d ? tt(`思考 ${d}`, `Thought for ${d}`) : tt('思考过程', 'Thought')
        const dkAttr = dk ? ` data-dk="${esc(dk)}"` : ''
        return `<details class="ts-det ts-thought"${dkAttr}><summary><span class="ts-t">${esc(label)}</span></summary><div class="ts-body"><div class="ts-thought-tx">${esc(txt)}</div></div></details>`
    }
    if (k === 'think') {
        const n = s.call ? tt(`第 ${s.call} 步`, `Step ${s.call}`) : tt('思考中', 'Thinking')
        const m = s.model ? ` · ${s.model}` : ''
        const mark = isLastLive ? '<span class="ts-live-dot" aria-hidden="true">·</span>' : '<span class="ts-ok">·</span>'
        const cls = isLastLive ? 'live' : (hasSkills ? 'dim ts-quiet' : 'dim')
        return `<div class="ts-row ${cls}">${mark}<span class="ts-t">${esc(n)} · ${isLastLive ? tt('思考中…', 'thinking…') : tt('已思考', 'thought')}${esc(m)}</span></div>`
    }
    if (k === 'cell') {
        const ok = !s.status || s.status === 'ok' || s.status === 'finished'
        const dur = durSpan(s)
        const num = s.number != null ? `#${s.number} ` : ''
        const text = s.code || tt('执行代码', 'Run cell')
        const outText = [s.output, s.error].map((v) => String(v || '').trim()).filter(Boolean).join('\n')
        const head = `<span class="${ok ? 'ts-ok' : 'ts-err'}">${ok ? '✓' : '×'}</span><span class="ts-t">${esc(num + text)}</span>${dur}`
        if (!ok || outText) {
            const dkAttr = dk ? ` data-dk="${esc(dk)}"` : ''
            const body = outText ? `<pre class="${ok ? 'ts-out' : 'ts-err-msg'}">${esc(pretty(outText))}</pre>` : `<pre class="ts-err-msg">${esc(s.status || tt('执行失败', 'Cell failed'))}</pre>`
            return `<details class="ts-det ts-cell${ok ? '' : ' err'}"${dkAttr}><summary>${head}</summary><div class="ts-body">${body}</div></details>`
        }
        const quietCls = hasSkills ? ' dim ts-quiet ts-cell-wrap' : ''
        return `<div class="ts-row${quietCls}">${head}</div>`
    }
    if (k === 'skill') {
        return formatSkillStep(s, dk)
    }
    if (k === 'action') {
        const running = !s.end
        const ok = running || s.end === 'done'
        const mark = running
            ? '<span class="ts-live-dot" aria-hidden="true">●</span>'
            : `<span class="${ok ? 'ts-ok' : 'ts-err'}">${ok ? '✓' : '×'}</span>`
        const dur = durSpan(s)
        const label = s.call || s.verb || 'action'
        const head = `${mark}<span class="ts-t">${esc(label)}</span>${dur}`
        const bodyParts = []
        const given = s.args && typeof s.args === 'object' && Object.keys(s.args).length ? s.args : s.object
        if (given !== undefined && given !== null && given !== '') {
            if (s.verb === 'python' && s.args && typeof s.args.code === 'string') {
                bodyParts.push(`<pre class="ts-cmd">${esc(pretty(s.args.code))}</pre>`)
            } else {
                bodyParts.push(`<div class="dk">${esc(tt('输入', 'Input'))}</div><pre class="ts-out">${esc(pretty(given))}</pre>`)
            }
        }
        if (s.reason) {
            bodyParts.push(`<pre class="${ok ? 'ts-out' : 'ts-err-msg'}">${esc(pretty(s.reason))}</pre>`)
        }
        if (s.result !== undefined && s.result !== null && s.result !== '') {
            bodyParts.push(`<pre class="ts-out">${esc(pretty(s.result))}</pre>`)
        }
        if (bodyParts.length) {
            const dkAttr = dk ? ` data-dk="${esc(dk)}"` : ''
            return `<details class="ts-det ts-act${ok ? '' : ' err'}"${dkAttr}><summary>${head}</summary><div class="ts-body">${bodyParts.join('')}</div></details>`
        }
        return `<div class="ts-row ts-skill${running ? ' live' : ''}${ok ? '' : ' err'}">${head}</div>`
    }
    if (k === 'error') {
        return `<div class="ts-row err"><span class="ts-err">×</span><span class="ts-t">${esc(s.label || tt('出错', 'Error'))}</span></div>`
    }
    const statusMap = { 'preparing the workspace': tt('正在准备工作区…', 'Preparing workspace…') }
    const txt = statusMap[s.label] || s.label || ''
    return `<div class="ts-row dim"><span class="ts-ok">·</span><span class="ts-t">${esc(txt)}</span></div>`
}

function formatLiveLabel(step) {
    if (!step) return ''
    if (typeof step === 'string') return localizeStatusLabel(step)
    const skill = String(step.skill || '').trim()
    const a = step.args && typeof step.args === 'object' ? step.args : {}
    if (skill) {
        const cat = skillCategory(skill)
        if (cat === 'read') {
            const p = String(a.path || a.file || '').trim()
            const base = p ? (p.split(/[\\/]/).pop() || p) : ''
            const sLn = a.start_line, eLn = a.end_line
            const span = sLn && eLn && eLn !== sLn ? ` #L${sLn}-${eLn}` : (sLn ? ` #L${sLn}` : '')
            if (base) return `${tt('读取', 'Reading')} ${base}${span}`
            const title = String(a.title || step.label || '').replace(/^Read\s+/i, '').trim()
            return title && !isGenericSkillWord(title) ? `${tt('读取', 'Reading')} ${clipSingleLine(title, 64)}` : tt('读取文件', 'Reading file')
        }
        if (cat === 'write') {
            const p = String(a.path || a.file || '').trim()
            const base = p ? (p.split(/[\\/]/).pop() || p) : ''
            if (base) return `${tt('编辑', 'Editing')} ${base}`
            const title = String(a.title || step.label || '').replace(/^(?:Write|Edit|Create|Delete)\s+/i, '').trim()
            return title && !isGenericSkillWord(title) ? `${tt('编辑', 'Editing')} ${clipSingleLine(title, 64)}` : tt('编辑文件', 'Editing file')
        }
        if (cat === 'run') {
            const cmd = formatCmd(a.command ?? a.cmd ?? '')
            const preview = cleanRunPreview(cmd || a.title || '', String(step.label || '').replace(/^(?:Run|Start|Execute)\s+/i, '').trim(), 72)
            return preview ? `${tt('运行', 'Running')} ${preview}` : tt('运行命令', 'Running command')
        }
        if (cat === 'web_search') {
            const q = String(a.query || a.q || a.title || '').replace(/^Search\s+/i, '').trim()
            return q && !isGenericSkillWord(q) ? `${tt('搜索', 'Searching')} ${clipSingleLine(q, 64)}` : tt('搜索中', 'Searching')
        }
        if (cat === 'mcp') {
            const tool = String(a.tool || a.name || '').trim()
            const full = a.server && tool && !tool.includes(a.server) ? `${a.server}/${tool}` : (tool || a.server || '')
            if (full) return `MCP ${full}`
        }
    }
    const raw = localizeStatusLabel(step.label || skill || '')
    return isGenericSkillWord(raw) ? tt('工作中', 'Working') : raw
}

function renderLiveStep(step, now = null, { spin = true } = {}) {
    if (!step) return ''
    const labelText = formatLiveLabel(step)
    if (!labelText) return ''
    const since = typeof step === 'object' ? (step.since ?? step.started_at) : null
    const sinceNum = since != null && Number.isFinite(Number(since)) ? Number(since) : null
    let durHtml = ''
    if (sinceNum != null) {
        const initial = typeof now === 'number' && Number.isFinite(now)
            ? (() => { const e = Math.max(0, now - sinceNum); return e >= 1 ? fmtDur(e) : '' })()
            : ''
        durHtml = `<span class="ts-dur" data-since="${esc(String(sinceNum))}">${esc(initial)}</span>`
    }
    const lead = spin ? '<span class="spin"></span>' : '<span class="ts-live-dot" aria-hidden="true">●</span>'
    return `<div class="ts-row live ts-live-step" data-step-key="live">${lead}<span class="ts-t">${esc(labelText)}</span>${durHtml}</div>`
}

function renderLiveThoughtRow(reasoning) {
    const snippet = clipSingleLine(reasoning, 120)
    if (!snippet) return ''
    return `<div class="ts-row ts-thought-live" data-step-key="live-thought"><span class="ts-live-dot" aria-hidden="true">·</span><span class="ts-t">${esc(snippet)}</span></div>`
}

function taskSummaryCount(steps) {
    let tools = 0, cells = 0
    for (const s of steps) {
        if (!s) continue
        if (s.kind === 'skill' || s.kind === 'action') tools++
        else if (s.kind === 'cell') cells++
    }
    return tools > 0 ? tools : cells
}

function activityMetrics(actions) {
    let steps = 0, dur = 0
    for (const a of actions || []) {
        const sc = taskSummaryCount(Array.isArray(a.steps) ? a.steps : [])
        steps += sc > 0 ? sc : 1
        if (a.end && a.stop && a.start && a.stop > a.start) dur += (a.stop - a.start)
    }
    return { steps, seconds: dur }
}

function taskSummaryText(steps) {
    const count = taskSummaryCount(steps)
    if (count > 0) return tt(`${count} 步`, count === 1 ? '1 step' : `${count} steps`)
    return ''
}

function taskSummaryBadge(steps) {
    const text = taskSummaryText(steps)
    return text ? `<span class="tk ts-sum">${esc(text)}</span>` : ''
}

// One action, opening to its structured input and output.
// Plan B (T3 Code / Codex model): when synthetic & running, the header owns the ONLY spinner
// and surfaces the active live action ("Running ...", "Thinking", or "Working") + count + elapsed timer.
function action(a, dk = '', liveInfo = null, now = null, ctx = {}) {
    const given = a.args && typeof a.args === 'object' && Object.keys(a.args).length ? a.args : a.object
    const steps = Array.isArray(a.steps) ? a.steps : []
    const hasSkills = steps.some((s) => s && s.kind === 'skill')
    const mode = thinkingMode(ctx.thinking)
    const showThinking = mode !== 'hidden'
    const showLiveThought = mode === 'expanded'
    const grouped = groupTaskSteps(steps, { thinking: showThinking })
    const liveStep = liveInfo && liveInfo.step ? liveInfo.step : null
    const liveReasoning = !liveStep && liveInfo && liveInfo.reasoning ? String(liveInfo.reasoning) : ''
    const stepKeyOf = (item) => {
        const ref = item.mergedRead ? item.chunks[0] : item.step
        const seq = ref && ref.seq != null ? ref.seq : item.keyIdx
        return item.mergedRead ? `m:${seq}:${item.chunks.length}` : `s:${seq}`
    }
    const stepDk = (item) => `${dk || 'act'}:${stepKeyOf(item)}`
    const renderItem = (item, isLastLive) => withStepKey(
        item.mergedRead
            ? formatMergedRead(item.chunks, stepDk(item))
            : stepLine(item.step, isLastLive, { hasSkills, dk: stepDk(item), thinking: showThinking }),
        stepKeyOf(item),
    )
    // Inside the expanded list, in-flight step/thought uses a calm dot indicator (never a second spinner).
    const expandedLiveHtml = !a.end
        ? (liveStep
            ? renderLiveStep(liveStep, now, { spin: false })
            : (liveReasoning && showLiveThought ? renderLiveThoughtRow(liveReasoning) : ''))
        : ''
    const queuedHandoff = queuedHandoffPayload(a.result)
    const handoffHtml = queuedHandoff
        ? handoffReceiptCard(queuedHandoff, ctx.handoffByAction && ctx.handoffByAction.get(String(queuedHandoff.action_id || '').trim()))
        : ''
    const hasInput = given !== undefined && given !== null && given !== ''
    const stepHeading = (!a.synthetic || hasInput)
        ? `<div class="dk">${esc(tt(`执行步骤 (${grouped.length})`, `Steps (${grouped.length})`))}</div>`
        : ''
    const stepLog = grouped.length || expandedLiveHtml
        ? `${stepHeading}<div class="ts-list">${grouped.map((it, idx) => renderItem(it, !a.end && !expandedLiveHtml && idx === grouped.length - 1)).join('')}${expandedLiveHtml}</div>`
        : ''
    const body = [
        hasInput ? `<div class="dk">${esc(tt('输入', 'Input'))}</div><pre>${esc(pretty(given))}</pre>` : '',
        stepLog,
        a.reason ? `<div class="dk">${esc(tt('结果', 'Outcome'))}</div><pre>${esc(pretty(a.reason))}</pre>` : '',
        handoffHtml || (a.result !== undefined && a.result !== null ? `<div class="dk">${esc(tt('输出', 'Output'))}</div><pre>${esc(pretty(a.result))}</pre>` : ''),
        a.run ? `<div class="dk">${esc(tt('任务', 'Task'))}</div><pre>${esc(a.run)}</pre>` : '',
    ].join('')
    const dur = a.end && a.stop && a.start ? seconds(a.stop - a.start) : ''
    const took = dur ? `<span class="tk">${dur}</span>` : ''
    let head
    if (a.synthetic && !a.orphan) {
        const countText = taskSummaryText(steps)
        const countHtml = countText ? `<span class="tk">${esc(countText)}</span>` : ''
        const openActionStep = !a.end ? [...steps].reverse().find((s) => s && s.kind === 'action' && !s.end) : null
        if (!a.end) {
            const liveLabel = liveStep
                ? clipSingleLine(formatLiveLabel(liveStep), 72)
                : (openActionStep
                    ? clipSingleLine(openActionStep.call || openActionStep.verb || '', 72)
                    : (liveReasoning ? tt('思考中', 'Thinking') : ''))
            const labelText = ctx && ctx.stopping ? tt('正在停止…', 'Stopping…') : (liveLabel || tt('工作中', 'Working'))
            const startNum = a.start != null && Number.isFinite(Number(a.start)) ? Number(a.start) : null
            let liveElapsedHtml = ''
            if (startNum != null) {
                const initial = typeof now === 'number' && Number.isFinite(now)
                    ? (() => { const e = Math.max(0, now - startNum); return e >= 1 ? fmtDur(e) : '' })()
                    : ''
                liveElapsedHtml = `<span class="tk ts-elapsed" data-since="${esc(String(startNum))}" data-min-sec="1">${esc(initial)}</span>`
            }
            head = `<span class="spin"></span><span class="t ts-sum">${esc(labelText)}</span>${countHtml}${liveElapsedHtml}`
        } else if (a.end === 'done') {
            const labelText = dur ? tt(`已工作 ${dur}`, `Worked for ${dur}`) : tt('已完成', 'Done')
            head = `<span class="ts-ok">✓</span><span class="t ts-sum">${esc(labelText)}</span>${countHtml}`
        } else {
            const leadIcon = a.end === 'failed' ? '<span class="ts-err">×</span>' : '<span class="ts-ok">·</span>'
            const labelText = dur
                ? tt(`已工作 ${dur}`, `Worked for ${dur}`)
                : (countText ? tt(`已执行 ${countText}`, `Ran ${countText}`) : tt('工具执行', 'Tool steps'))
            head = `${leadIcon}<span class="t ts-sum">${esc(labelText)}</span>${dur ? countHtml : ''}${badge(a.end)}`
        }
    } else {
        const stepBadge = (a.end || hasSkills) ? taskSummaryBadge(steps) : ''
        head = `<span class="k action">${L('action')}</span><span class="t">${esc(a.call)}</span>${stepBadge}${took}${badge(a.end)}`
    }
    // While running & collapsed, show recent completed steps (and calm live thought snippet when thinking).
    // Do not repeat liveStep or an in-flight action step already surfaced in the running header above.
    const previewPool = (!a.end && a.synthetic && !a.orphan && !liveStep)
        ? grouped.filter((it) => !(it.step && it.step.kind === 'action' && !it.step.end))
        : grouped
    const recentGrouped = previewPool.slice(-5)
    const hiddenCount = Math.max(0, previewPool.length - recentGrouped.length)
    const previewThoughtHtml = !a.end && !liveStep && liveReasoning && showLiveThought ? renderLiveThoughtRow(liveReasoning) : ''
    const liveSteps = !a.end && (grouped.length || previewThoughtHtml)
        ? `<div class="task-live">${hiddenCount ? `<div class="ts-more">${esc(tt(`前面还有 ${hiddenCount} 步`, `+${hiddenCount} earlier steps`))}</div>` : ''}${recentGrouped.map((it, i, arr) => renderItem(it, !liveStep && !previewThoughtHtml && i === arr.length - 1)).join('')}${previewThoughtHtml}</div>`
        : ''
    return body ? `<details class="act"${dk ? ` data-dk="${esc(dk)}"` : ''}><summary>${head}</summary><div class="ad">${body}</div></details>${liveSteps}` : `<div class="act"><div class="sum">${head}</div></div>${liveSteps}`
}

// A run of actions. While the turn is at work on it, each action shows as it happens; once it
// is over, one line says how it went (how many, how they ended, how long) and opens to the list.
function activity(actions, live, rowIdx = 0, ctx = {}) {
    const actKey = (a, i) => (a.seq != null ? `act:${a.seq}` : `act:${rowIdx}:${i}`)
    const now = typeof ctx.now === 'number' ? ctx.now : null
    const liveInfo = live && ctx.live ? ctx.live : null
    let lastOpenIdx = -1
    if (liveInfo) {
        for (let i = actions.length - 1; i >= 0; i--) {
            if (!actions[i].end) { lastOpenIdx = i; break }
        }
    }
    if (actions.length === 1) return `<div class="pe acts one">${action(actions[0], actKey(actions[0], 0), lastOpenIdx === 0 ? liveInfo : null, now, ctx)}</div>`
    const list = actions.map((a, i) => action(a, actKey(a, i), i === lastOpenIdx ? liveInfo : null, now, ctx)).join('')
    if (live) return `<div class="pe acts">${list}</div>`
    const counts = {}
    for (const a of actions) counts[a.end || 'pending'] = (counts[a.end || 'pending'] || 0) + 1
    const hasPending = Boolean(counts.pending)
    const worst = hasPending ? null : WORST.find((end) => counts[end])
    const first = actions[0].start
    const lastStop = hasPending ? 0 : Math.max(...actions.map((a) => a.stop || 0))
    const dur = !hasPending && first && lastStop > first ? seconds(lastStop - first) : ''
    const lead = hasPending
        ? (ctx && ctx.stopping ? tt('正在停止…', 'Stopping…') : tt('工作中', 'Working'))
        : (dur ? tt(`已工作 ${dur}`, `Worked for ${dur}`) : tt('已完成', 'Done'))
    const statusNote = worst && worst !== 'done' ? ` · <span class="sum-st is-${esc(worst)}">${esc(outcome(worst))}</span>` : ''
    const sumKey = actions[0].seq != null ? `sumup:${actions[0].seq}` : `sumup:${rowIdx}`
    return `<details class="pe acts sumup" data-dk="${esc(sumKey)}"><summary><span class="t">${esc(lead)} · ${tt(`${actions.length} 项操作`, actions.length === 1 ? '1 action' : `${actions.length} actions`)}${statusNote}</span></summary><div class="al">${list}</div></details>`
}

// The approval request, asked as Claude Code asks for a permission, consuming SSOT structured fields.
const _OPAQUE_VERBS = new Set(['other', 'tool', 'action', 'task step', 'acp tool', 'mcp'])

function _pickBi(val) {
    if (!val) return ''
    if (typeof val === 'object') return String(tt(val.zh || val.en || '', val.en || val.zh || '') || '').trim()
    return String(val).trim()
}

function _approvalDetailHtml(detail, code) {
    if (!detail || typeof detail !== 'object') return ''
    const entries = Object.entries(detail).filter(([, v]) => v !== undefined && v !== null && String(v).trim() !== '')
    if (!entries.length) return ''
    const rows = entries.map(([k, v]) => `<div class="ap-dk">${esc(k)}</div><pre class="ap-dv">${esc(typeof v === 'string' ? v : pretty(v))}</pre>`).join('')
    return `<details class="ap-det" data-dk="ap:${code}"><summary>${icon('right', 12)}<span>${tt('详情', 'Details')}</span></summary><div class="ap-dl">${rows}</div></details>`
}

function _approvalReasonText(reason) {
    const raw = String(reason || '').trim()
    if (!raw || raw === 'approved' || raw === 'rejected') return ''
    const low = raw.toLowerCase()
    if (low === 'allowed for this session') return tt('本会话已允许', 'Allowed for this session')
    if (low === 'allowed for this place') return tt('本场所已允许', 'Allowed for this place')
    if (low === 'nobody answered in time') return tt('超时未答复', 'Timed out')
    if (low === 'the host restarted while it waited') return tt('宿主重启时已取消', 'Cancelled on host restart')
    if (low === 'the host quit') return tt('宿主已退出', 'Host quit')
    return raw
}

export function approvalCard(a, ctx) {
    const pending = !a.state || a.state === 'waiting'
    const reqId = esc(a.id || a.code || '')
    const titleText = _pickBi(a.title) || String(a.what || '').trim() || tt('需要批准', 'Approval required')
    const targetText = String(a.target || '').trim()
    const rawVerb = String(a.verb || '').trim()
    const auth = a.authority === 'own' ? tt('自主运行', 'Autonomous') : ''
    const effText = _pickBi(a.effect_label) || (rawVerb && !_OPAQUE_VERBS.has(rawVerb.toLowerCase()) ? rawVerb : '')
    const currentChat = ctx && ctx.chat ? String(ctx.chat) : ''
    const fromOtherChat = Boolean(a.in_chat && String(a.in_chat) !== currentChat)
    const placeText = fromOtherChat
        ? ((ctx && ctx.titles && ctx.titles[a.in_chat]) || a.in_chat)
        : (a.place_name || a.place || '')
    const where = [auth, effText, placeText, a.why].filter(Boolean).map(esc).join(' · ')
    const targetHtml = targetText && targetText.toLowerCase() !== titleText.toLowerCase()
        ? `<div class="ap-target"><code>${esc(targetText)}</code></div>`
        : ''
    const detailHtml = _approvalDetailHtml(a.detail, reqId)
    const head = `<div class="ah"><b>${esc(titleText)}</b></div>`
        + targetHtml
        + (where ? `<p class="ap-meta">${where}</p>` : '')
        + detailHtml
    if (!pending) {
        const done = { approved: ['done', tt('已批准', 'Approved')], rejected: ['refused', tt('已拒绝', 'Declined')], cancelled: ['cancelled', tt('已取消', 'Cancelled')],
            elsewhere: ['unknown', tt('已在别处处理', 'Handled elsewhere')] }[a.state] || ['unknown', a.state]
        const reasonText = _approvalReasonText(a.reason)
        const why = reasonText ? ` — ${esc(reasonText)}` : ''
        return `<div class="pe card ask" data-approval-id="${reqId}">${head}<div class="na"><span class="oc ${done[0]}">${esc(done[1])}</span><span class="w">${why}</span></div></div>`
    }
    const effectLow = String(a.effect || '').toLowerCase()
    const allowSession = !['credentials', 'login'].includes(effectLow)
    const allowPlace = Boolean(String(a.place || '').trim())
        && ['send', 'publish', 'pay', 'delete', 'irreversible'].includes(effectLow)
    let nextKey = 2
    const sessionKey = allowSession ? String(nextKey++) : ''
    const placeKey = allowPlace ? String(nextKey++) : ''
    const denyKey = String(nextKey)
    return `<div class="pe card ask waiting" data-approval-id="${reqId}" role="group" aria-label="${esc(titleText)}">${head}`
        + `<p class="aq">${tt('允许继续？', 'Allow?')}</p>`
        + `<div class="opts"><button type="button" class="ao" data-act="approve" data-arg="${reqId}"><kbd>1</kbd><span>${tt('允许一次', 'Allow once')}</span></button>`
        + (allowSession ? `<button type="button" class="ao" data-act="approve-session" data-arg="${reqId}"><kbd>${sessionKey}</kbd><span>${tt('本会话始终允许', 'Allow for this session')}</span></button>` : '')
        + (allowPlace ? `<button type="button" class="ao" data-act="approve-place" data-arg="${reqId}"><kbd>${placeKey}</kbd><span>${tt('本场所始终允许', 'Allow for this place')}</span></button>` : '')
        + `<button type="button" class="ao" data-act="decline-why" data-arg="${reqId}"><kbd>${denyKey}</kbd><span>${tt('拒绝并说明', 'Deny and explain')}</span><kbd>Esc</kbd></button></div>`
        + `<div class="why" hidden><input type="text" aria-label="${tt('补充说明或替代方案', 'Reason or alternative')}" placeholder="${tt('说明原因或改法（可选）', 'Reason or alternative (optional)')}"><button type="button" class="b" data-act="decline" data-arg="${reqId}">${tt('拒绝', 'Deny')}</button></div>`
        + (a.expires ? `<small class="exp">${tt(`到期 ${clock(a.expires)}`, `Expires ${clock(a.expires)}`)}</small>` : '')
        + `</div>`
}

const isTurnExecutionRecord = (r) => Boolean(
    r && (
        r.event === 'action'
        || r.event === 'outcome'
        || r.event === 'artifact'
        || r.event === 'child_chat'
        || (r.event === 'task_step' && (r.kind === 'skill' || r.kind === 'cell'))
    )
)

const isOwnerUserRecord = (r) => Boolean(r && r.event === 'user' && r.from_owner !== false && !r.delegated && !r.steered)

const extractRetryPayload = (userRec) => {
    if (!isOwnerUserRecord(userRec)) return { ok: false, text: '', files: [] }
    const text = String(userRec.text || '').trim()
    const rawFiles = Array.isArray(userRec.files) ? userRec.files : []
    const files = rawFiles.filter((f) => f && typeof f === 'object' && f.id)
    if (rawFiles.length > 0 && files.length !== rawFiles.length) {
        return { ok: false, text: '', files: [] }
    }
    if (!text && files.length === 0) return { ok: false, text: '', files: [] }
    return { ok: true, text, files }
}

// Inspect the turn immediately preceding an error record so non-owner/autonomous/delegated
// failures never show broken "Retry" or owner-escalating "Continue" buttons, and owner turns
// that already executed actions/tools/artifacts offer "Continue" instead of re-sending.
export function inspectErrorTurn(records, errIdx) {
    const recs = Array.isArray(records) ? records : []
    const err = errIdx >= 0 && errIdx < recs.length ? recs[errIdx] : null
    if (!err) {
        return { hadActions: false, canContinue: false, userIdx: -1, canRetry: false, retryText: '', retryFiles: [] }
    }

    const errJob = err.job ? String(err.job) : ''
    const isOwnerJob = err.job_kind
        ? err.job_kind === 'owner'
        : Boolean(errJob && errJob.startsWith('owner-'))

    // Locate turn_started / queued markers belonging to this exact job when available.
    let turnStartIdx = -1
    let queuedIdx = -1
    if (errJob) {
        for (let k = errIdx - 1; k >= 0; k--) {
            const rec = recs[k]
            if (!rec || String(rec.job || '') !== errJob) continue
            if (rec.event === 'turn_started' && turnStartIdx < 0) turnStartIdx = k
            if ((rec.event === 'queued' || rec.event === 'wake_queued') && queuedIdx < 0) queuedIdx = k
            if (turnStartIdx >= 0 && queuedIdx >= 0) break
        }
    }

    let hadActions = false
    let userIdx = -1
    let fallbackUserIdx = -1

    if (turnStartIdx >= 0) {
        // Authoritative job window: turn_started(errJob) .. errIdx.
        // Interleaved background queued/wake_queued markers and mid-turn steered messages are skipped.
        for (let k = errIdx - 1; k > turnStartIdx; k--) {
            const rec = recs[k]
            if (!rec) continue
            if (isTurnExecutionRecord(rec)) hadActions = true
            if (isOwnerJob && isOwnerUserRecord(rec)) {
                if (errJob && String(rec.job || '') === errJob && userIdx < 0) userIdx = k
                else if (!rec.job && fallbackUserIdx < 0) fallbackUserIdx = k
            }
        }
        if (userIdx < 0) userIdx = fallbackUserIdx
        if (isOwnerJob && userIdx < 0 && errJob) {
            for (let k = turnStartIdx - 1; k >= 0; k--) {
                const rec = recs[k]
                if (isOwnerUserRecord(rec) && String(rec.job || '') === errJob) {
                    userIdx = k
                    break
                }
            }
        }
    } else if (queuedIdx >= 0) {
        // This job was queued and failed before turn_started ever ran (no user record for it yet).
        if (isOwnerJob && errJob) {
            for (let k = errIdx - 1; k >= 0; k--) {
                const rec = recs[k]
                if (isOwnerUserRecord(rec) && String(rec.job || '') === errJob) {
                    userIdx = k
                    break
                }
            }
        }
    } else {
        // Legacy / paginated record slice without turn_started or queued markers for errJob.
        // First try an exact job-ID owner user match (surviving interleaved wake_queued),
        // then scan backward stopping at true turn boundaries.
        for (let k = errIdx - 1; k >= 0; k--) {
            const rec = recs[k]
            if (!rec) continue
            const ev = rec.event
            if (ev === 'reply' || ev === 'done' || ev === 'interrupted' || ev === 'error'
                || ev === 'turn_started' || ev === 'woken') {
                break
            }
            if ((ev === 'queued' || ev === 'wake_queued') && (!rec.job || String(rec.job) === errJob)) {
                break
            }
            if (isTurnExecutionRecord(rec)) hadActions = true
            if (ev === 'user') {
                if (isOwnerJob && isOwnerUserRecord(rec)) {
                    if (errJob && String(rec.job || '') === errJob) {
                        userIdx = k
                        break
                    }
                    if (!rec.job && fallbackUserIdx < 0) fallbackUserIdx = k
                }
                if (!rec.steered) break
            }
        }
        if (userIdx < 0) userIdx = fallbackUserIdx
    }

    const payload = userIdx >= 0 ? extractRetryPayload(recs[userIdx]) : { ok: false, text: '', files: [] }
    return {
        hadActions,
        canContinue: isOwnerJob && hadActions,
        userIdx: payload.ok ? userIdx : -1,
        canRetry: isOwnerJob && !hadActions && payload.ok,
        retryText: payload.text,
        retryFiles: payload.files,
    }
}

// Format a failed-turn record for clipboard sharing. Prefer the model/provider recorded on
// the error event itself so switching models after a failure does not misattribute it;
// for legacy records lacking both fields, label the composer fallback explicitly as current
// and omit the line when no real model is selected (avoiding placeholder labels).
export function formatErrorCopy(r, { chat = '', fallbackModel = null, formatProvider = null } = {}) {
    const rec = r || {}
    const fmtProv = (prov) => (typeof formatProvider === 'function' ? formatProvider(prov) : prov)
    let modelLine = ''
    if (rec.model) {
        const prov = rec.provider ? String(rec.provider) : ''
        const source = prov ? fmtProv(prov) : ''
        modelLine = `${tt('模型', 'model')}: ${rec.model}${source ? ` (${source})` : ''}`
    } else if (rec.provider) {
        const prov = String(rec.provider)
        modelLine = `${tt('模型提供方', 'provider')}: ${fmtProv(prov) || prov}`
    } else if (fallbackModel && fallbackModel.id) {
        modelLine = `${tt('当前模型', 'current model')}: ${fallbackModel.id}${fallbackModel.source ? ` (${fallbackModel.source})` : ''}`
    }
    return [
        tt('The Harness：执行失败', 'The Harness: Turn failed'),
        `${tt('原因', 'reason')}: ${rec.error || ''}`,
        rec.fix ? `${tt('建议', 'suggestion')}: ${rec.fix}` : '',
        rec.code ? `code: ${rec.code}` : '',
        modelLine,
        chat ? `${tt('对话', 'chat')}: ${chat}` : '',
        rec.time ? `${tt('时间', 'time')}: ${new Date(rec.time * 1000).toISOString()}` : '',
        rec.log ? `${tt('日志', 'log')}: ${rec.log}` : '',
        rec.traceback ? `${tt('堆栈', 'traceback')}:\n${rec.traceback}` : '',
    ].filter(Boolean).join('\n')
}

// A turn that failed: what went wrong, what to do, and the ways on from here.
function failedCard(r, hadActions = false, canRetry = true) {
    const act = (name, glyph, zh, en) => `<button type="button" data-act="${name}" data-arg="${r.seq}">${icon(glyph, 14)}${tt(zh, en)}</button>`
    const primary = hadActions
        ? act('turn-continue', 'play', '继续', 'Continue')
        : (canRetry ? act('turn-retry', 'retry', '重试', 'Retry') : '')
    return `<div class="pe card fail" role="group" aria-label="${tt('执行失败', 'Failed')}"><div class="ah"><b>${icon('alert')}<span>${tt('执行失败', 'Failed')}</span></b>${r.code ? `<span class="code">${esc(r.code)}</span>` : ''}</div>`
        + `<p class="why">${esc(r.error || tt('未返回具体原因。', 'No details returned.'))}</p>`
        + (r.fix ? `<p class="fix">${esc(r.fix)}</p>` : '')
        + `<div class="na">${primary}${act('turn-model', 'model', '换模型', 'Switch model')}${act('turn-logs', 'log', '打开日志', 'Open logs')}${act('turn-copy', 'copy', '复制错误', 'Copy error')}</div></div>`
}

function limitCard(fix) {
    return `<div class="pe card"><div class="ah"><b>${tt('今日额度已用完', 'Daily limit reached')}</b></div><p>${tt('将于 0:00 重置。', 'Resets at 0:00.')}</p>${fix ? `<p>${esc(fix)}</p>` : ''}`
        + `<div class="na"><button type="button" class="pri" data-act="settings" data-arg="usage">${tt('调整今日额度', 'Adjust daily limit')}</button><button type="button" data-act="card-dismiss">${tt('知道了', 'OK')}</button></div></div>`
}

// The summary on return: what it did, learned and spent, and what waits for approval.
export function summaryCard(s) {
    const lines = String(s.text || '').split(/\r?\n/).filter((x) => x.trim())
    const items = lines.filter((x) => x.startsWith('- ')).map((x) => x.slice(2))
    const head = lines.find((x) => !x.startsWith('- '))
    return `<div class="pe card"><div class="ah"><b>${s.since ? esc(tt(`自 ${when(s.since)} 起`, `Since ${when(s.since)}`)) : esc(head || tt('摘要', 'Summary'))}</b></div>`
        + (items.length ? `<ul>${items.map((x) => `<li>${esc(x)}</li>`).join('')}</ul>` : '')
        + `<button type="button" class="lnk" data-act="customizations" data-arg="skills">${tt('打开技能与自定义 →', 'Open Skills & Customizations →')}</button></div>`
}

// Local Markdown plan / spec artifact card, inline interactive HTML widget, safe inline image, or inline video artifact
export function artifactCard(r, awaiting) {
    const name = String(r.name || 'implementation_plan.md')
    const title = String(r.title || name)
    const summary = String(r.summary || '').trim()
    const path = String(r.path || '')
    const pathAttr = path ? ` data-artifact-path="${esc(path)}"` : ''
    const mime = String(r.mime || '').toLowerCase()
    const isHtml = mime === 'text/html' || /\.html?$/i.test(name)
    const isImage = /^image\/(png|jpeg|webp|svg\+xml)$/.test(mime) || /\.(png|jpe?g|webp|svg)$/i.test(name)
    const isVideo = /^video\/(mp4|webm|ogg|quicktime)$/.test(mime) || /\.(mp4|webm|ogv|mov)$/i.test(name)
    const isInlineHtml = isHtml && r.display !== 'card'
    const isInlineImage = isImage && r.display !== 'card'
    const isInlineVideo = isVideo && r.display !== 'card'
    if (isInlineVideo) {
        const rev = String(r.rev || r.time || r.seq || '0')
        const vidKey = `vid:${name}:${rev}`
        return `<div class="pe art-vid-card" data-artifact="${esc(name)}"${pathAttr} data-widget-key="${esc(vidKey)}" data-art-vid-key="${esc(vidKey)}" data-art-vid-name="${esc(name)}" data-art-vid-rev="${esc(rev)}" data-art-vid-title="${esc(title)}">`
            + `<div class="art-img-head">`
            + `<b class="art-img-title">${esc(title)}</b><span class="code">${esc(name)}</span>`
            + `<span class="grow"></span>`
            + revealButton(path, 'wg-btn')
            + `<button type="button" class="wg-btn" data-act="artifact-open" data-arg="${esc(name)}" data-tip="${esc(tt('展开到右侧面板', 'Expand in side panel'))}" aria-label="${esc(tt('展开到右侧面板', 'Expand in side panel'))}">${icon('maximize', 13)}</button>`
            + `</div>`
            + `<div class="art-vid-stage"><div class="wg-loading"><span class="spin"></span></div></div>`
            + (summary ? `<p class="art-img-sum">${esc(summary)}</p>` : '')
            + (awaiting ? `<div class="wg-approve"><button type="button" class="pri" data-act="artifact-approve" data-arg="${esc(name)}">${tt('批准并执行', 'Approve & Proceed')}</button></div>` : '')
            + `</div>`
    }
    if (isInlineImage) {
        const rev = String(r.rev || r.time || r.seq || '0')
        const imgKey = `img:${name}:${rev}`
        return `<div class="pe art-img-card" data-artifact="${esc(name)}"${pathAttr} data-widget-key="${esc(imgKey)}" data-art-img-key="${esc(imgKey)}" data-art-img-name="${esc(name)}" data-art-img-rev="${esc(rev)}" data-art-img-title="${esc(title)}">`
            + `<div class="art-img-head">`
            + `<b class="art-img-title">${esc(title)}</b><span class="code">${esc(name)}</span>`
            + `<span class="grow"></span>`
            + revealButton(path, 'wg-btn')
            + `<button type="button" class="wg-btn" data-act="artifact-open" data-arg="${esc(name)}" data-tip="${esc(tt('展开到右侧面板', 'Expand in side panel'))}" aria-label="${esc(tt('展开到右侧面板', 'Expand in side panel'))}">${icon('maximize', 13)}</button>`
            + `</div>`
            + `<div class="art-img-stage"><div class="wg-loading"><span class="spin"></span></div></div>`
            + (summary ? `<p class="art-img-sum">${esc(summary)}</p>` : '')
            + (awaiting ? `<div class="wg-approve"><button type="button" class="pri" data-act="artifact-approve" data-arg="${esc(name)}">${tt('批准并执行', 'Approve & Proceed')}</button></div>` : '')
            + `</div>`
    }
    if (isInlineHtml) {
        const rev = String(r.rev || r.time || r.seq || '0')
        const widgetKey = `${name}:${rev}`
        return `<div class="pe widget" data-artifact="${esc(name)}"${pathAttr} data-widget-key="${esc(widgetKey)}" data-widget-name="${esc(name)}" data-widget-rev="${esc(rev)}" data-widget-title="${esc(title)}">`
            + `<div class="wg-stage">`
            + `<div class="wg-tools">`
            + `<button type="button" class="wg-btn" data-act="artifact-open" data-arg="${esc(name)}" data-tip="${esc(tt('展开到右侧面板', 'Expand in side panel'))}" aria-label="${esc(tt('展开到右侧面板', 'Expand in side panel'))}">${icon('maximize', 13)}</button>`
            + `</div>`
            + `<div class="wg-body"><div class="wg-loading"><span class="spin"></span></div></div>`
            + `</div>`
            + (awaiting ? `<div class="wg-approve"><button type="button" class="pri" data-act="artifact-approve" data-arg="${esc(name)}">${tt('批准并执行', 'Approve & Proceed')}</button></div>` : '')
            + `</div>`
    }
    const openLabel = isVideo ? tt('查看视频', 'View video') : (isImage ? tt('查看图片', 'View image') : (isHtml ? tt('打开预览', 'Open preview') : tt('查看方案', 'View plan')))
    const extLabel = tt('打开本地文件', 'Open local file')
    return `<div class="pe card artifact" data-artifact="${esc(name)}"${pathAttr}>`
        + `<div class="ah"><b>${icon('file', 14)}<span>${esc(title)}</span></b><span class="code">${esc(name)}</span></div>`
        + (summary ? `<p>${esc(summary)}</p>` : '')
        + `<div class="na">`
        + `<button type="button" data-act="artifact-open" data-arg="${esc(name)}">${icon('file', 13)}${openLabel}</button>`
        + (path ? `<button type="button" data-act="open-local-path" data-arg="${esc(path)}">${icon('external', 13)}${extLabel}</button>` : '')
        + (awaiting ? `<button type="button" class="pri" data-act="artifact-approve" data-arg="${esc(name)}">${tt('批准并执行', 'Approve & Proceed')}</button>` : '')
        + `</div></div>`
}

export function previewCard(r) {
    const url = String(r.url || '').trim()
    const path = String(r.path || '').trim()
    const root = String(r.root || '').trim()
    const title = String(r.title || path || url).trim()
    const subtitle = path || url
    const pathAttrs = path
        ? ` data-preview-path="${esc(path)}"${root ? ` data-preview-root="${esc(root)}"` : ''} data-preview-title="${esc(title)}"`
        : ''
    return `<div class="pe card artifact" data-preview-url="${esc(url)}"${path ? ` data-preview-path="${esc(path)}"` : ''}${root ? ` data-preview-root="${esc(root)}"` : ''}>`
        + `<div class="ah"><b>${icon('browser', 14)}<span>${esc(title)}</span></b><span class="code">${esc(subtitle)}</span></div>`
        + `<div class="na">`
        + `<button type="button" data-act="open-preview" data-arg="${esc(url)}"${pathAttrs}>${icon('browser', 13)}${tt('打开预览', 'Open preview')}</button>`
        + `</div></div>`
}

export function childChatCard(r, ctx = {}) {
    const cid = String(r.child || '')
    const liveRow = Array.isArray(ctx.chats) ? ctx.chats.find((x) => x && x.chat === cid) : null
    const titleText = String((liveRow && liveRow.title) || r.title || cid)
    const branch = String((liveRow && liveRow.branch) || r.branch || '').trim()
    const relationLabel = r.relation === 'new' ? tt('新窗口', 'Window') : tt('子窗口', 'Sub-window')
    const isApproval = Boolean(liveRow && (liveRow.waiting === 'approval' || Number(liveRow.approval_count || 0) > 0))
    const isBusy = Boolean(liveRow && liveRow.busy)
    let stateKind = String(r.state || 'opened')
    if (isApproval) stateKind = 'approval'
    else if (isBusy) stateKind = 'running'
    const statusMap = {
        approval: ['refused', tt('待批准', 'Needs approval')],
        running: ['pending', tt('运行中', 'Running')],
        opened: ['pending', tt('已打开', 'Opened')],
        done: ['done', tt('已完成', 'Done')],
        failed: ['failed', tt('失败', 'Failed')],
        interrupted: ['cancelled', tt('已停止', 'Stopped')],
    }
    const [cls, labelText] = statusMap[stateKind] || ['unknown', stateKind]
    const bodyText = String(r.summary || r.prompt || (liveRow && liveRow.preview) || '').trim()
    const branchHtml = branch ? `<span class="code">${icon('branch', 11)}<span>${esc(branch)}</span></span>` : ''
    const spinHtml = stateKind === 'running' ? '<span class="spin"></span>' : ''
    return `<button type="button" class="pe card child-card is-${esc(stateKind)}" data-act="chat-open" data-arg="${esc(cid)}" data-child-chat="${esc(cid)}">`
        + `<div class="ah"><b>${icon(r.isolation === 'worktree' || branch ? 'branch' : 'chat', 14)}<span>${esc(titleText)}</span></b>`
        + `<span class="child-tags"><span class="child-rel">${esc(relationLabel)}</span>${branchHtml}<span class="oc ${esc(cls)}${spinHtml ? ' has-spin' : ''}">${spinHtml}${esc(labelText)}</span></span></div>`
        + (bodyText ? `<p class="child-sum">${esc(clipSingleLine(bodyText, 180))}</p>` : '')
        + `</button>`
}

// Intermediate commentary emitted before an active in-flight tool call in the same turn:
// rendered calmly without `.live` so no blinking typing cursor appears while the tool runs.
function liveCommentaryRow(live, ctx) {
    const mode = thinkingMode(ctx.thinking)
    const thinking = live.reasoning && mode !== 'hidden'
        ? `<details class="thinking" data-dk="live:thinking:done"><summary>${icon('right', 12)}<span>${esc(thoughtSummaryLabel(live.thinking_seconds))}</span></summary><div class="tx">${esc(live.reasoning)}</div></details>`
        : ''
    return `<div class="pe say"><small>${esc(ctx.name)}</small>${thinking}<div class="md">${markdown(live.text, { cache: false })}</div></div>`
}

// The reply being written (the contract's `live`): unified single-line status language across
// workspace preparation, thinking, and tool execution (single active phase — never two spinners).
export function liveRow(live, ctx, now = null) {
    const mode = thinkingMode(ctx.thinking)
    const sinceNum = live.since != null && Number.isFinite(Number(live.since)) ? Number(live.since) : null
    const thinkSince = live.thinking_since != null && Number.isFinite(Number(live.thinking_since)) ? Number(live.thinking_since) : sinceNum
    const waited = sinceNum != null && typeof now === 'number' && Number.isFinite(now) ? Math.max(0, now - sinceNum) : 0
    const thinkWaited = thinkSince != null && typeof now === 'number' && Number.isFinite(now) ? Math.max(0, now - thinkSince) : 0
    const spin = `<span class="spin"></span>`
    const waitHtml = sinceNum != null
        ? `<span class="tk ts-elapsed" data-since="${esc(String(sinceNum))}" data-min-sec="1">${waited >= 1 ? esc(fmtDur(waited)) : ''}</span>`
        : ''
    const thinkWaitHtml = thinkSince != null
        ? `<span class="tk ts-elapsed" data-since="${esc(String(thinkSince))}" data-min-sec="1">${thinkWaited >= 1 ? esc(fmtDur(thinkWaited)) : ''}</span>`
        : ''
    const stepObj = live.step
        ? (typeof live.step === 'string'
            ? { label: live.step, since: live.since }
            : { ...live.step, since: live.step.since ?? live.step.started_at ?? live.since })
        : null
    const stepHtml = stepObj ? renderLiveStep(stepObj, now) : ''
    if (!live.text) {
        if (ctx && ctx.stopping) {
            return `<div class="pe think stopping" role="status">${spin}<span class="t ts-sum">${esc(tt('正在停止…', 'Stopping…'))}</span></div>`
        }
        if (stepHtml) {
            return `<div class="pe think task-live" role="status">${stepHtml}</div>`
        }
        const openAttr = mode === 'expanded' ? ' open' : ''
        const thinking = live.reasoning && mode !== 'hidden'
            ? `<details class="thinking" data-dk="live:thinking"${openAttr}><summary>${icon('right', 12)}${spin}<span>${esc(tt('思考中', 'Thinking'))}</span>${thinkWaitHtml}</summary><div class="tx">${esc(live.reasoning)}</div></details>`
            : ''
        return thinking
            ? `<div class="pe say live"><small>${esc(ctx.name)}</small>${thinking}</div>`
            : `<div class="pe think" role="status">${spin}<span class="t ts-sum">${esc(tt('思考中', 'Thinking'))}</span>${waitHtml}</div>`
    }
    const answerDk = mode === 'expanded' ? 'live:thinking:done' : 'live:thinking'
    const thinking = live.reasoning && mode !== 'hidden'
        ? `<details class="thinking" data-dk="${answerDk}"><summary>${icon('right', 12)}<span>${esc(thoughtSummaryLabel(live.thinking_seconds))}</span></summary><div class="tx">${esc(live.reasoning)}</div></details>`
        : ''
    return `<div class="pe say live"><small>${esc(ctx.name)}</small>${thinking}<div class="md">${markdown(live.text, { cache: false })}</div></div>`
}
export const working = (ctx = null) => `<div class="pe think${ctx && ctx.stopping ? ' stopping' : ''}" role="status"><span class="spin"></span><span class="t ts-sum">${esc(ctx && ctx.stopping ? tt('正在停止…', 'Stopping…') : tt('工作中', 'Working'))}</span></div>`
