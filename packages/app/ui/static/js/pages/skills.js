// Settings › Skills (Global): built-in & package skills (/api/app/skills), Skill Sources
// (/api/agent/skill_sources), active Ghost Bot skills (/api/agent/learned), and Shared Libraries.
import { esc, tt, evidence, when } from '../i18n.js'
import { get, post, failed } from '../api.js'
import { empty, loading, problem, toast, said, confirm, dialog, closeDialog, mark, toggle, act } from '../ui.js'
import { icon } from '../icons.js'
import { sashHtml } from '../sash.js'
import { openSourceAddDialog, setConnectorsCtx } from './connectors.js'

export const identity = false
export const split = true

let selectedKey = null // "pkg:<name>" | "learned:<name>"
let skillQuery = ''
let sourcesOpen = false
let lastState = null

export function onOpen(opts) {
    if (!opts) return
    if (opts.skillKey) selectedKey = opts.skillKey
    else if (opts.skill) selectedKey = `learned:${opts.skill}`
}

function highlight(text, lang) {
    if (typeof window !== 'undefined' && window.hljs) {
        try {
            if (lang && window.hljs.getLanguage(lang)) return window.hljs.highlight(text, { language: lang, ignoreIllegals: true }).value
            return window.hljs.highlightAuto(text).value
        } catch { /* fallback */ }
    }
    return esc(text)
}

export function formatSkillDiffHtml(text) {
    return String(text || '').split(/\r?\n/).map((l) => {
        const cls = l.startsWith('+') && !l.startsWith('+++') ? 'add' : l.startsWith('-') && !l.startsWith('---') ? 'del' : ''
        return cls ? `<span class="${cls}">${esc(l)}</span>` : esc(l)
    }).join('\n')
}

export function skillMetaText(app, s) {
    if (!s) return ''
    const parts = []
    const src = s.source || {}
    if (typeof src === 'object' && (src.chat || src.from || src.source)) {
        const row = src.chat && Array.isArray(app && app.chats) ? app.chats.find((x) => x.chat === src.chat) : null
        const where = src.chat
            ? (row ? (row.kind === 'main' ? tt('主对话', 'Main conversation') : row.title) : (src.chat === 'main' ? tt('主对话', 'Main conversation') : src.chat))
            : (src.from || src.source)
        const origin = [
            `${tt('来自', 'from')} ${where}`,
            src.time ? when(src.time) : '',
            src.expired ? tt('原始记录已过期', 'raw record expired') : '',
        ].filter(Boolean).join(' · ')
        if (origin) parts.push(origin)
    }
    if (s.success_rate !== null && s.success_rate !== undefined) {
        parts.push(tt(`完成率 ${Math.round(s.success_rate * 100)}%`, `${Math.round(s.success_rate * 100)}% done`))
    }
    if (s.file) parts.push(s.file)
    if (s.instructions_only) parts.push(tt('仅说明', 'instructions only'))
    return parts.join(' · ')
}

export async function draw(ctx) {
    setConnectorsCtx(ctx)
    const app = ctx.app || {}
    const identId = (app.identity && app.identity.id) || ctx.id
    const [appSk, learnedSnap, srcSnap] = await Promise.all([
        ctx.get('/api/app/skills'),
        ctx.get('/api/agent/learned', { identity: identId }),
        ctx.get('/api/agent/skill_sources', { identity: identId }),
    ])
    if (!appSk && !learnedSnap) {
        lastState = null
        return problem(failed.get('/api/agent/learned') || failed.get('/api/app/skills'), { title: tt('无法加载技能列表', 'Failed to load skills'), retry: 'settings' })
    }
    const pkgSkills = ((appSk && appSk.skills) || []).filter((s) => s && s.name)
    const learnedSkills = ((learnedSnap && learnedSnap.skills) || []).filter((s) => s && s.name)
    const sources = (srcSnap && srcSnap.sources) || []
    const shared = (srcSnap && srcSnap.shared && srcSnap.shared.length ? srcSnap.shared : (learnedSnap && learnedSnap.libraries)) || []

    const entries = [
        ...learnedSkills.map((s) => ({ kind: 'learned', key: `learned:${s.name}`, data: s })),
        ...pkgSkills.map((s) => ({ kind: 'pkg', key: `pkg:${s.name}`, data: s })),
    ]
    if (selectedKey && !entries.some((e) => e.key === selectedKey)) {
        const bare = String(selectedKey).replace(/^(pkg|learned):/, '')
        const fallback = entries.find((e) => e.data.name === bare)
        selectedKey = fallback ? fallback.key : null
    }
    if (!selectedKey && entries.length) selectedKey = entries[0].key
    lastState = { identId, pkgSkills, learnedSkills, entries, sources, shared }

    return `<div class="cu-split st-split-body" data-skills-wb>`
        + `<div class="cu-left">`
        + `<div class="cu-bar">`
        + `<input class="field" type="search" data-sk-q value="${esc(skillQuery)}" placeholder="${tt('搜索技能…', 'Search skills…')}">`
        + `<button type="button" class="b" data-sk-add-src>${icon('plus', 13)}${tt('来源', 'Source')}</button>`
        + `</div>`
        + `<div class="cu-list" data-sk-list></div>`
        + `</div>`
        + sashHtml('custom')
        + `<div class="cu-right" data-sk-detail></div>`
        + `</div>`
}

export function wire(ctx, pane) {
    const wb = pane.querySelector('[data-skills-wb]')
    if (!wb || !lastState) return
    const app = ctx.app || {}
    const listEl = wb.querySelector('[data-sk-list]')
    const detailEl = wb.querySelector('[data-sk-detail]')

    const drawList = () => {
        const { pkgSkills, learnedSkills, sources, shared } = lastState
        const q = skillQuery.trim().toLowerCase()
        const matchPkg = (s) => !q || `${s.name} ${s.summary || ''} ${s.package || ''}`.toLowerCase().includes(q)
        const matchLearned = (s) => !q || `${s.name} ${s.description || ''}`.toLowerCase().includes(q)
        const lFiltered = learnedSkills.filter(matchLearned)
        const pFiltered = pkgSkills.filter(matchPkg)

        const sourcesHtml = sources.length
            ? `<details class="cu-src-fold"${sourcesOpen ? ' open' : ''} data-sk-sources-fold>`
                + `<summary>${tt('技能来源', 'Sources')} (${sources.length})</summary>`
                + sources.map((s) => `<div class="cu-src-row">`
                    + `<div class="cu-src-main"><b title="${esc(s.from)}">${esc(s.from)}</b><small>${tt(`${(s.skills || []).length} 个技能`, `${(s.skills || []).length} skill${(s.skills || []).length === 1 ? '' : 's'}`)}${s.checked ? ` · ${when(s.checked)}` : ''}</small></div>`
                    + `<div class="cu-src-acts">${act(tt('更新', 'Update'), 'source-update', s.id)}${act(tt('移除', 'Remove'), 'source-remove', s.id, { danger: true })}</div>`
                    + `</div>`).join('')
                + `</details>`
            : ''

        const learnedHtml = `<div class="cu-sec">${tt('技能', 'Skills')} (${lFiltered.length})</div>`
            + (lFiltered.length
                ? lFiltered.map((s) => {
                    const key = `learned:${s.name}`
                    return `<button type="button" class="cu-item${key === selectedKey ? ' on' : ''}${s.archived ? ' dim' : ''}" data-sk-sel="${esc(key)}">`
                        + `${icon('command', 14)}<span class="cu-it-main"><b>${esc(s.name)}</b><small>${esc(s.description || '')}</small></span>`
                        + `${s.archived ? mark(tt('已归档', 'archived'), 'off') : s.waiting ? mark(tt('待批准', 'pending'), 'prop') : ''}`
                        + `</button>`
                }).join('')
                : empty(q ? tt('没有匹配的技能', 'No matching skills') : tt('暂无技能', 'No skills'), ''))

        const pkgHtml = pFiltered.length
            ? `<div class="cu-sec">${tt('内置与扩展包', 'Built-in & Packages')} (${pFiltered.length})</div>`
                + pFiltered.map((s) => {
                    const key = `pkg:${s.name}`
                    return `<button type="button" class="cu-item${key === selectedKey ? ' on' : ''}${s.on === false ? ' dim' : ''}" data-sk-sel="${esc(key)}">`
                        + `${icon('command', 14)}<span class="cu-it-main"><b>${esc(s.name)}</b><small>${esc(s.summary || s.package || '')}</small></span>`
                        + `${s.problem ? mark(tt('异常', 'problem'), 'failed') : s.on === false ? mark(tt('关', 'off'), 'off') : s.locked ? mark(tt('内置', 'built-in'), 'none') : ''}`
                        + `</button>`
                }).join('')
            : ''

        const sharedHtml = shared.length
            ? `<div class="cu-sec">${tt('共享只读库', 'Shared libraries')}</div>`
                + shared.map((l) => {
                    const sub = [l.path || l.folder || '', l.entries !== undefined ? tt(`${l.entries} 项`, `${l.entries} entries`) : ''].filter(Boolean).join(' · ')
                    return `<div class="cu-item static">${icon('folder', 14)}<span class="cu-it-main"><b>${esc(l.name || l)}</b><small>${esc(sub)}</small></span></div>`
                }).join('')
            : ''

        listEl.innerHTML = sourcesHtml + learnedHtml + pkgHtml + sharedHtml
        const fold = listEl.querySelector('[data-sk-sources-fold]')
        if (fold) fold.ontoggle = () => { sourcesOpen = fold.open }
    }

    const drawDetail = async () => {
        const cur = lastState.entries.find((e) => e.key === selectedKey) || null
        if (!cur) {
            detailEl.innerHTML = empty(tt('选择一个技能', 'Select a skill'), '')
            return
        }
        if (cur.kind === 'pkg') {
            const s = cur.data
            const meta = [s.package || (s.source === 'built-in' ? tt('内置', 'built-in') : ''), s.path || ''].filter(Boolean).join(' · ')
            const canToggle = !s.locked && !s.problem
            detailEl.innerHTML = `<div class="cu-ins-head">`
                + `<div><h3>${esc(s.name)}</h3>${s.summary ? `<p class="cu-sub">${esc(s.summary)}</p>` : ''}${meta ? `<p class="cu-sub">${esc(meta)}</p>` : ''}</div>`
                + `<div class="cu-ins-acts">`
                + `${s.problem ? mark(tt('异常', 'problem'), 'failed') : s.locked ? mark(tt('内置', 'built-in'), 'none') : ''}`
                + `${canToggle ? toggle(s.on !== false, tt('启用', 'Enabled'), `data-sk-pkg-toggle="${esc(s.name)}"`) : ''}`
                + `</div></div>`
                + (s.problem ? `<p class="c-failed">${esc(s.problem)}</p>` : '')
            return
        }

        detailEl.innerHTML = loading()
        const reqKey = cur.key
        const s = cur.data
        const files = await get('/api/app/skill', { identity: lastState.identId, name: s.name })
        if (selectedKey !== reqKey) return
        const e = evidence(s.evidence)
        const doc = files && (files.files || []).find((f) => f.name === 'SKILL.md')
        const prog = files && (files.files || []).find((f) => f.name.endsWith('.py') && !f.name.startsWith('test'))
        const meta = skillMetaText(app, s)
        const src = s.source || {}
        const statusMark = s.archived ? mark(tt('已归档', 'archived'), 'off') : s.waiting ? mark(tt('待批准', 'pending'), 'prop') : ''
        detailEl.innerHTML = `<div class="cu-ins-head">`
            + `<div><h3>${esc(s.name)}</h3>${s.description ? `<p class="cu-sub">${esc(s.description)}</p>` : ''}${meta ? `<p class="cu-sub">${esc(meta)}</p>` : ''}</div>`
            + `<div class="cu-ins-acts">`
            + `${mark(e.text, e.cls)}${statusMark}`
            + `<span class="fv">${tt(`使用 ${s.uses ?? 0} 次`, `${s.uses ?? 0} uses`)}</span>`
            + `${src.chat && !src.expired ? `<button type="button" class="b quiet" data-sk-chat="${esc(src.chat)}">${tt('打开来源对话', 'Open chat')}</button>` : ''}`
            + `${s.waiting ? `<button type="button" class="b" data-sk-act="approve" data-sk="${esc(s.name)}">${tt('批准', 'Approve')}</button>` : ''}`
            + `${s.archived || s.loaded === false
                ? `<button type="button" class="b" data-sk-act="restore" data-sk="${esc(s.name)}">${tt('恢复', 'Restore')}</button>`
                : `<button type="button" class="b quiet" data-sk-act="undo" data-sk="${esc(s.name)}">${tt('撤销上一版', 'Undo')}</button>`}`
            + `<button type="button" class="b quiet" data-sk-act="diff" data-sk="${esc(s.name)}">${tt('差异', 'Diff')}</button>`
            + `<button type="button" class="b quiet danger" data-sk-act="delete" data-sk="${esc(s.name)}">${tt('删除', 'Delete')}</button>`
            + `</div></div>`
            + (doc ? `<div class="vt">SKILL.md</div><pre class="cu-code"><code class="hljs">${highlight(doc.text, 'markdown')}</code></pre>` : '')
            + (prog ? `<div class="vt">${esc(prog.name)}</div><pre class="cu-code"><code class="hljs">${highlight(prog.text, 'python')}</code></pre>` : '')
    }

    const qIn = wb.querySelector('[data-sk-q]')
    if (qIn) qIn.oninput = () => { skillQuery = qIn.value; drawList() }

    wb.onclick = async (e) => {
        const sel = e.target.closest('[data-sk-sel]')
        if (sel) {
            selectedKey = sel.dataset.skSel
            drawList()
            drawDetail()
            return
        }
        if (e.target.closest('[data-sk-add-src]')) {
            setConnectorsCtx(ctx)
            openSourceAddDialog()
            return
        }
        const togBtn = e.target.closest('[data-sk-pkg-toggle]')
        if (togBtn) {
            const name = togBtn.dataset.skPkgToggle
            const nextOn = togBtn.getAttribute('aria-checked') !== 'true'
            const r = await post('/api/app/skills/switch', { name, on: nextOn })
            if (!r.ok) return said(r)
            toast(nextOn ? tt('已启用', 'Enabled') : tt('已关闭', 'Disabled'))
            return ctx.reload()
        }
        const chatBtn = e.target.closest('[data-sk-chat]')
        if (chatBtn) {
            if (app.openChat) await app.openChat(chatBtn.dataset.skChat)
            return
        }
        const ab = e.target.closest('[data-sk-act]')
        if (!ab) return
        const actName = ab.dataset.skAct, name = ab.dataset.sk
        if (actName === 'delete') {
            if (!(await confirm({ title: tt(`删除技能 ${name}？`, `Delete skill ${name}?`), text: tt('该技能将不再加载。', 'This skill will no longer be loaded.'), yes: tt('删除', 'Delete'), danger: true }))) return
        }
        const r = await post('/api/agent/learned', { identity: lastState.identId, action: actName, name })
        if (!r.ok) return said(r)
        if (actName === 'diff') {
            const txt = ((r.data.result || r.data).diff) || ''
            const d = dialog(`<h5>${tt('差异', 'Diff')} · ${esc(name)}</h5>` + (txt ? `<pre class="logtail">${formatSkillDiffHtml(txt)}</pre>` : `<p class="say">${tt('暂无历史版本差异。', 'No previous version diff.')}</p>`) + `<div class="row"><button type="button" class="btn" data-default data-dismiss>${tt('关闭', 'Close')}</button></div>`)
            d.classList.add('wide'); d.querySelector('[data-default]').onclick = closeDialog
            return
        }
        if (actName === 'delete') selectedKey = null
        toast(tt('已更新', 'Updated'))
        return ctx.reload()
    }

    drawList()
    drawDetail()
}

export function actions() {}
