// First-class Customizations workspace (Antigravity agy-customizations + Cursor Rules/Memories separation):
//   6 first-class tabs:
//   - Skills: installed & learned skills, syntax-highlighted SKILL.md / .py preview, live search (zero focus loss)
//   - Rules: two-pane editor for Global (AGENTS.md), Project (AGENTS.md / CLAUDE.md), and Persona files + unsaved guard
//   - Memory: dedicated tab for long-term memory entries (search, + New Memory, edit/save, delete confirm, MEMORY.md preview)
//   - Behavior Tree: two-pane Explorer (drag-and-drop, priority ordering, live search zero focus loss)
//   - MCP & Connectors: real settings context wired to /api/app/settings & /api/agent/settings
//   - Packages: real settings context wired to /api/app/settings & /api/agent/settings
import { esc, tt, evidence, when, treeNodeLabel } from './i18n.js'
import { get, post, failed } from './api.js'
import { $, $$, ic, on, loading, empty, problem, toast, said, confirm, dialog, closeDialog, mark, selectTriggerHtml, wireSelect } from './ui.js'
import { icon } from './icons.js'
import { prefs } from './prefs.js'
import { keysOf } from './keys.js'
import { settingRow, wireSettings } from './fields.js'
import { rulesDialog } from './rules.js'
import { sashHtml } from './sash.js'
import { downloadBlob } from './export.js'
import { historyCommits, skillTreeSnapshot, skillTreePng } from './skill_tree_history.js'
import {
    TREE_LAYOUTS,
    computeTreeLayout,
    computeAnchoredViewport,
    computeTreeSummary,
    ancestorSetOf,
    defaultCollapsedSet,
    projectSkillTree,
    displayNodeLabel,
    deriveProbeFromWhen,
    collectTreeProbes,
    renderSkillTreeSvg,
    wireSkillTreeViewport,
} from './skill_tree.js'
import * as connectors from './pages/connectors.js'
import * as packages from './pages/packages.js'

export const TABS = [
    ['skills', '技能', 'Skills', 'command'],
    ['rules', '规则', 'Rules', 'file'],
    ['memory', '记忆', 'Memory', 'context'],
    ['tree', '行为树', 'Behavior Tree', 'branch'],
    ['connectors', 'MCP 与连接器', 'MCP & Connectors', 'sliders'],
    ['packages', '扩展包', 'Packages', 'folder'],
]

let tab = prefs.get('customizations.tab', 'skills')
let selectedRule = null // "scope:name"
let selectedMemory = null // "scope:name"
let memoryQuery = ''
let selectedSkill = null
let skillQuery = ''
let selectedNode = null // node name in Behavior Tree
let treeExpanded = new Set()
let treeQuery = ''
let treeNodes = [] // full recursive tree from /api/agent/tree?all=1
let treeViewMode = prefs.get('customizations.treeView', 'canvas') // 'canvas' | 'list'
let treeLayoutMode = prefs.get('customizations.treeLayout', 'radial') // 'radial' | 'up' | 'down' | 'right'
if (!TREE_LAYOUTS.includes(treeLayoutMode)) treeLayoutMode = 'radial'
let treeFocusMode = prefs.get('customizations.treeFocus', 'auto') // 'auto' | 'learned' | 'all'
let layoutMenuOpen = false
let treeDrawerInitForList = false
let newNodeDraft = { name: '', about: '', kind: 'leaf', under: '', do_kind: 'wake', do_arg: '' }
let canvasCollapsed = null // Set<string> of collapsed composite node names on canvas
let canvasExpandedCore = new Set() // Set<string> of planes with core nodes locally revealed in Learned mode
let treeDrawerOpen = false
let addingNode = false
let dragNode = null
let editorDirty = false
let simOpen = false
let simResult = null
let simDraft = { preset: 'owner', event: 'owner.message', place: 'main', addressed: true, facts: '' }

function highlight(text, lang) {
    if (window.hljs) {
        try {
            if (lang && window.hljs.getLanguage(lang)) return window.hljs.highlight(text, { language: lang, ignoreIllegals: true }).value
            return window.hljs.highlightAuto(text).value
        } catch { /* fallback */ }
    }
    return esc(text)
}

async function guardUnsaved() {
    if (!editorDirty) return true
    const leave = await confirm({
        title: tt('放弃未保存的修改？', 'Discard unsaved changes?'),
        text: tt('当前文件有尚未保存的编辑，切换后修改将会丢失。', 'Your edits in the current file have not been saved yet.'),
        yes: tt('放弃修改', 'Discard'),
        danger: true,
    })
    if (leave) editorDirty = false
    return leave
}

async function makeSubCtx(app) {
    const id = app.identity.id
    const [coreRes, ownRes] = await Promise.all([
        get('/api/app/settings'),
        get('/api/agent/settings', { identity: id }),
    ])
    let core = coreRes || { values: app.values || {}, schema: app.schema || {} }
    let own = ownRes || { values: {}, schema: {} }
    const split = (name) => { const at = name.indexOf('.'); return [name.slice(0, at), name.slice(at + 1)] }
    const spec = (name) => {
        const [section, key] = split(name)
        return (own.schema && own.schema[name]) || (core.schema[section] || {})[key] || {}
    }
    const mine = (name) => spec(name).scope === 'identity'
    const value = (name) => {
        const [section, key] = split(name)
        if (mine(name) && own.values && name in own.values) return own.values[name]
        const v = (core.values[section] || {})[key]
        return v !== undefined ? v : spec(name).default
    }
    const c = {
        app, section: tab, id, name: app.identity.name || id,
        many: app.identities.length > 1, pane: $('.pg-custom .cu-body'),
        get: (path, params) => get(path, params),
        spec, value, core: () => core, own: () => own, advanced: [],
        setting(name, options = {}) {
            const s = spec(name)
            if (s.shown === false) return ''
            if (Array.isArray(s.surfaces) && s.surfaces.length && !s.surfaces.includes('app')) return ''
            return settingRow({ name, spec: s, value: value(name), ...options })
        },
        group(title, names) {
            const rows = names.map((name) => c.setting(name)).join('')
            return rows ? `<div class="lg">${esc(title)}</div>${rows}` : ''
        },
        async save(name, v) {
            const [section, key] = split(name)
            const r = mine(name)
                ? await post('/api/agent/settings', { identity: id, key: name, value: v })
                : await post('/api/app/settings', { [section]: { [key]: v } })
            if (!r.ok) return r
            if (mine(name)) {
                if (r.data && r.data.values) own = r.data
            } else {
                if (r.data && r.data.values) core = { ...core, values: r.data.values }
                if (app.applied) app.applied(section, key, v)
            }
            return r
        },
        reload: () => render(app),
    }
    return c
}

export async function open(app, nextTab = null, opts = {}) {
    if (nextTab && TABS.some((t) => t[0] === nextTab)) {
        tab = nextTab
        prefs.set('customizations.tab', tab)
    }
    if (opts && opts.rule) selectedRule = opts.rule
    if (opts && opts.skill) selectedSkill = opts.skill
    if (opts && opts.memory) selectedMemory = opts.memory
    if (opts && opts.node) selectedNode = opts.node
    editorDirty = false
    return render(app)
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
    if (src.chat || src.from || src.source) {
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

export async function render(app) {
    const host = $('.pg-custom')
    if (!host) return
    editorDirty = false
    host.innerHTML = `<header class="cu-head">
        ${ic('sidebar', tt('展开左栏', 'Show sidebar'), { act: 'side-toggle', keys: keysOf('sidebar'), cls: 'show-side' })}
        <h2>${tt('自定义', 'Customizations')}</h2>
        <nav class="cu-tabs" role="tablist" aria-label="${tt('自定义分类', 'Customization tabs')}">
            ${TABS.map(([id, zh, en, icName]) => `<button type="button" role="tab" aria-selected="${tab === id}" class="${tab === id ? 'on' : ''}" data-cu-tab="${id}">${icon(icName, 14)}<span>${tt(zh, en)}</span></button>`).join('')}
        </nav>
    </header>
    <div class="cu-body">${loading()}</div>`
    host.querySelectorAll('[data-cu-tab]').forEach((b) => {
        b.onclick = async () => {
            if (b.dataset.cuTab === tab) return
            if (!(await guardUnsaved())) return
            tab = b.dataset.cuTab
            prefs.set('customizations.tab', tab)
            render(app)
        }
    })
    const body = host.querySelector('.cu-body')
    if (tab === 'skills') await renderSkills(app, body)
    else if (tab === 'rules') await renderRules(app, body)
    else if (tab === 'memory') await renderMemory(app, body)
    else if (tab === 'tree') await renderTree(app, body)
    else if (tab === 'connectors') await renderConnectors(app, body)
    else if (tab === 'packages') await renderPackages(app, body)
}

// ── 1. Skills (local list & detail updates preserve search input focus!) ──
async function renderSkills(app, body) {
    const [got, sources] = await Promise.all([
        get('/api/agent/learned', { identity: app.identity.id }),
        get('/api/agent/skill_sources', { identity: app.identity.id }),
    ])
    if (!got) { body.innerHTML = problem(failed.get('/api/agent/learned'), { retry: 'customizations' }); return }
    const allSkills = got.skills || []
    app.skills = allSkills
    const shared = (sources && sources.shared && sources.shared.length ? sources.shared : got.shared_libraries) || []
    if (selectedSkill && !allSkills.some((s) => s.name === selectedSkill)) selectedSkill = null
    if (!selectedSkill && allSkills.length) selectedSkill = allSkills[0].name

    body.innerHTML = `<div class="cu-split">
        <div class="cu-left">
            <div class="cu-bar">
                <input class="field" type="search" data-sk-q value="${esc(skillQuery)}" placeholder="${tt('搜索技能…', 'Search skills…')}">
                <button type="button" class="b" data-sk-src>${icon('plus', 13)}${tt('来源', 'Source')}</button>
            </div>
            <div class="cu-list" data-sk-list></div>
        </div>
        ${sashHtml('custom')}
        <div class="cu-right" data-sk-detail></div>
    </div>`

    const listEl = body.querySelector('[data-sk-list]')
    const detailEl = body.querySelector('[data-sk-detail]')

    const drawList = () => {
        const q = skillQuery.trim().toLowerCase()
        const filtered = q ? allSkills.filter((s) => `${s.name} ${s.description || ''}`.toLowerCase().includes(q)) : allSkills
        listEl.innerHTML = (filtered.length
            ? filtered.map((s) => `<button type="button" class="cu-item${s.name === selectedSkill ? ' on' : ''}${s.archived ? ' dim' : ''}" data-sk-sel="${esc(s.name)}">
                ${icon('command', 14)}<span class="cu-it-main"><b>${esc(s.name)}</b><small>${esc(s.description || '')}</small></span>
                ${s.archived ? mark(tt('已归档', 'archived'), 'off') : s.waiting ? mark(tt('待批准', 'pending'), 'prop') : ''}
            </button>`).join('')
            : empty(q ? tt('没有匹配的技能', 'No matching skills') : tt('暂无技能', 'No skills yet'), ''))
            + (shared.length ? `<div class="cu-sec">${tt('共享只读库', 'Shared libraries')}</div>` + shared.map((l) => {
                const sub = [l.path || l.folder || '', l.entries !== undefined ? tt(`${l.entries} 项`, `${l.entries} entries`) : ''].filter(Boolean).join(' · ')
                return `<div class="cu-item static">${icon('folder', 14)}<span class="cu-it-main"><b>${esc(l.name || l)}</b><small>${esc(sub)}</small></span></div>`
            }).join('') : '')
    }

    const drawDetail = async () => {
        const cur = allSkills.find((s) => s.name === selectedSkill) || null
        if (!cur) {
            detailEl.innerHTML = empty(tt('选择一个技能查看详情', 'Select a skill to inspect'), '')
            return
        }
        detailEl.innerHTML = loading()
        const files = await get('/api/app/skill', { identity: app.identity.id, name: cur.name })
        if (selectedSkill !== cur.name) return
        const e = evidence(cur.evidence)
        const doc = files && (files.files || []).find((f) => f.name === 'SKILL.md')
        const prog = files && (files.files || []).find((f) => f.name.endsWith('.py') && !f.name.startsWith('test'))
        const meta = skillMetaText(app, cur)
        const src = cur.source || {}
        const statusMark = cur.archived ? mark(tt('已归档', 'archived'), 'off') : cur.waiting ? mark(tt('待批准', 'pending'), 'prop') : ''
        detailEl.innerHTML = `<div class="cu-ins-head">
            <div><h3>${esc(cur.name)}</h3>${cur.description ? `<p class="cu-sub">${esc(cur.description)}</p>` : ''}${meta ? `<p class="cu-sub">${esc(meta)}</p>` : ''}</div>
            <div class="cu-ins-acts">
                ${mark(e.text, e.cls)}${statusMark}
                <span class="fv">${tt(`使用 ${cur.uses ?? 0} 次`, `${cur.uses ?? 0} uses`)}</span>
                ${src.chat && !src.expired ? `<button type="button" class="b quiet" data-sk-chat="${esc(src.chat)}">${tt('打开来源对话', 'Open chat')}</button>` : ''}
                ${cur.waiting ? `<button type="button" class="b" data-sk-act="approve" data-sk="${esc(cur.name)}">${tt('批准', 'Approve')}</button>` : ''}
                ${cur.archived || cur.loaded === false
                    ? `<button type="button" class="b" data-sk-act="restore" data-sk="${esc(cur.name)}">${tt('恢复', 'Restore')}</button>`
                    : `<button type="button" class="b quiet" data-sk-act="undo" data-sk="${esc(cur.name)}">${tt('撤销上一版', 'Undo')}</button>`}
                <button type="button" class="b quiet" data-sk-act="diff" data-sk="${esc(cur.name)}">${tt('差异', 'Diff')}</button>
                <button type="button" class="b quiet danger" data-sk-act="delete" data-sk="${esc(cur.name)}">${tt('删除', 'Delete')}</button>
            </div>
        </div>`
            + (doc ? `<div class="vt">SKILL.md</div><pre class="cu-code"><code class="hljs">${highlight(doc.text, 'markdown')}</code></pre>` : '')
            + (prog ? `<div class="vt">${esc(prog.name)}</div><pre class="cu-code"><code class="hljs">${highlight(prog.text, 'python')}</code></pre>` : '')
    }

    const qIn = body.querySelector('[data-sk-q]')
    if (qIn) qIn.oninput = () => { skillQuery = qIn.value; drawList() }
    body.onclick = async (e) => {
        const sel = e.target.closest('[data-sk-sel]')
        if (sel) { selectedSkill = sel.dataset.skSel; drawList(); drawDetail(); return }
        if (e.target.closest('[data-sk-src]')) { tab = 'connectors'; render(app); return }
        const chatBtn = e.target.closest('[data-sk-chat]')
        if (chatBtn) { if (app.openChat) await app.openChat(chatBtn.dataset.skChat); return }
        const ab = e.target.closest('[data-sk-act]')
        if (!ab) return
        const actName = ab.dataset.skAct, name = ab.dataset.sk
        if (actName === 'delete') {
            if (!(await confirm({ title: tt(`删除技能 ${name}？`, `Delete skill ${name}?`), text: tt('该技能将不再加载。', 'This skill will no longer be loaded.'), yes: tt('删除', 'Delete'), danger: true }))) return
        }
        const r = await post('/api/agent/learned', { identity: app.identity.id, action: actName, name })
        if (!r.ok) return said(r)
        if (actName === 'diff') {
            const txt = ((r.data.result || r.data).diff) || ''
            const d = dialog(`<h5>${tt('差异', 'Diff')} · ${esc(name)}</h5>` + (txt ? `<pre class="logtail">${formatSkillDiffHtml(txt)}</pre>` : `<p class="say">${tt('暂无历史版本差异。', 'No previous version diff.')}</p>`) + `<div class="row"><button type="button" class="btn" data-default data-dismiss>${tt('关闭', 'Close')}</button></div>`)
            d.classList.add('wide'); d.querySelector('[data-default]').onclick = closeDialog
            return
        }
        if (actName === 'delete') selectedSkill = null
        toast(tt('已更新', 'Updated'))
        renderSkills(app, body)
    }
    drawList()
    await drawDetail()
}

const chatScope = (app) => (
    app.chatScope ? app.chatScope()
        : (app.isDraft && app.isDraft() ? (app.draft && app.draft.place ? { place: app.draft.place } : {}) : { chat: app.chat })
)

// ── 2. Rules (Global / Project / Persona — Memory separated into its own tab) ──
async function renderRules(app, body) {
    const got = await get('/api/app/rules', { identity: app.identity.id, ...chatScope(app) })
    if (!got) { body.innerHTML = problem(failed.get('/api/app/rules'), { retry: 'customizations' }); return }
    const files = (got.files || []).filter((f) => f.scope !== 'memory' && f.name !== 'MEMORY.md')
    const keyOf = (f) => `${f.scope}:${f.name}`
    if (!selectedRule || !files.some((f) => keyOf(f) === selectedRule)) selectedRule = files[0] ? keyOf(files[0]) : null
    const cur = files.find((f) => keyOf(f) === selectedRule) || null
    const groups = [
        ['global', tt('全局规则', 'Global')],
        ...(got.project ? [['project', `${tt('项目', 'Project')} · ${got.project}`]] : []),
        ['persona', tt('身份人设', 'Persona')],
    ]
    editorDirty = false
    body.innerHTML = `<div class="cu-split">
        <div class="cu-left">
            <div class="cu-list">
                ${groups.map(([sc, label]) => {
                    const items = files.filter((f) => f.scope === sc)
                    if (!items.length) return ''
                    return `<div class="cu-sec">${esc(label)}</div>` + items.map((f) => `<button type="button" class="cu-item${keyOf(f) === selectedRule ? ' on' : ''}" data-rl-sel="${esc(keyOf(f))}">
                        ${icon('file', 14)}<span class="cu-it-main"><b>${esc(f.title || f.name)}</b><small>${f.exists ? tt('已存在', 'active') : tt('新建', 'new')}</small></span>
                    </button>`).join('')
                }).join('')}
            </div>
        </div>
        ${sashHtml('custom')}
        <div class="cu-right">
            ${cur ? `<div class="cu-ins-head">
                <div><h3>${esc(cur.title || cur.name)}</h3><p class="cu-sub">${esc(cur.path)}</p></div>
                <div class="cu-ins-acts"><span class="cu-dirty" data-dirty hidden>${tt('未保存', 'Unsaved')}</span><button type="button" class="b" data-rl-save>${tt('保存', 'Save')}</button></div>
            </div>
            <textarea class="cu-editor" data-rl-text spellcheck="false" placeholder="# ${esc(cur.name)}">${esc(cur.text || '')}</textarea>` : empty(tt('暂无规则文件', 'No rule files'))}
        </div>
    </div>`
    const ta = body.querySelector('[data-rl-text]'), dirty = body.querySelector('[data-dirty]')
    if (ta && dirty) ta.oninput = () => { editorDirty = ta.value !== (cur.text || ''); dirty.hidden = !editorDirty }
    body.onclick = async (e) => {
        const sel = e.target.closest('[data-rl-sel]')
        if (sel) {
            if (sel.dataset.rlSel === selectedRule) return
            if (!(await guardUnsaved())) return
            selectedRule = sel.dataset.rlSel
            renderRules(app, body)
            return
        }
        const save = e.target.closest('[data-rl-save]')
        if (save && cur && ta) {
            save.disabled = true
            const r = await post('/api/app/rules', { identity: app.identity.id, ...chatScope(app), scope: cur.scope, file: cur.name, text: ta.value })
            save.disabled = false
            if (!r.ok) return said(r)
            cur.text = ta.value
            editorDirty = false
            if (dirty) dirty.hidden = true
            toast(tt(`已保存 ${cur.title || cur.name}`, `Saved ${cur.title || cur.name}`))
        }
    }
}

// ── 3. Memory (scoped project/global/archive view with hot budget, search, + New, archive/restore, edit, delete) ──
let memoryFilter = 'all'

async function renderMemory(app, body) {
    const got = await get('/api/app/rules', { identity: app.identity.id, ...chatScope(app) })
    if (!got) { body.innerHTML = problem(failed.get('/api/app/rules'), { retry: 'customizations' }); return }
    const placeId = got.place || null
    const placeTitle = got.place_title || got.project || placeId || ''
    const stats = got.memory_stats || {}
    const memFiles = (got.files || []).filter((f) => f.scope === 'memory' || f.scope === 'memory_archive' || (f.scope === 'persona' && f.name === 'MEMORY.md'))
    const keyOf = (f) => `${f.scope}:${f.name}`
    const activeEntries = memFiles.filter((f) => f.scope === 'memory')
    const archivedEntries = memFiles.filter((f) => f.scope === 'memory_archive')
    const projectEntries = placeId ? activeEntries.filter((f) => f.mem_scope === 'project' && f.place === placeId) : []
    const globalEntries = activeEntries.filter((f) => (f.mem_scope || 'private') === 'private')
    const scopedEntries = activeEntries.filter((f) => f.mem_scope === 'scoped')
    const chatEntries = activeEntries.filter((f) => f.mem_scope === 'chat')
    const indexFile = memFiles.find((f) => f.name === 'MEMORY.md') || null

    if (memoryFilter === 'project' && !placeId) memoryFilter = 'all'
    if (memoryFilter === 'chat' && !chatEntries.length) memoryFilter = 'all'
    if (!selectedMemory || !memFiles.some((f) => keyOf(f) === selectedMemory)) {
        const first = projectEntries[0] || globalEntries[0] || scopedEntries[0] || chatEntries[0] || activeEntries[0] || archivedEntries[0] || indexFile
        selectedMemory = first ? keyOf(first) : null
    }

    const fmtChars = (n) => (n >= 1000 ? `${(n / 1000).toFixed(1)}k` : String(n || 0))
    const budgetText = stats.hot_limit ? `${fmtChars(stats.hot_chars || 0)} / ${fmtChars(stats.hot_limit)}` : ''

    const scopeLabel = (f) => {
        if (f.scope === 'memory_archive') return tt('已归档', 'Archived')
        if (f.mem_scope === 'project') {
            if (placeId && f.place === placeId) return tt('当前项目', 'Project')
            return f.place_title || f.place || tt('项目', 'Project')
        }
        if (f.mem_scope === 'scoped') return tt('按需挂载', 'Scoped')
        if (f.mem_scope === 'chat') return tt('对话', 'Chat')
        return tt('全局', 'Global')
    }

    const whyLabel = (f) => {
        const why = f.why_loaded || ''
        if (why === 'bt_on_demand') return tt('行为树按需挂载', 'BT on-demand')
        if (why === 'unmounted_scoped') return tt('未挂载', 'Unmounted')
        if (why === 'archived') return tt('已归档', 'Archived')
        if (why === 'always_hot:project') return tt('常驻 · 项目', 'Always hot · Project')
        if (why === 'always_hot:chat') return tt('常驻 · 对话', 'Always hot · Chat')
        if (why === 'always_hot:global') return tt('常驻 · 全局', 'Always hot · Global')
        return ''
    }

    const filterBtns = [
        ...(placeId ? [['project', `${tt('项目', 'Project')} ${projectEntries.length}`]] : []),
        ['global', `${tt('全局', 'Global')} ${globalEntries.length}`],
        ['scoped', `${tt('按需', 'Scoped')} ${scopedEntries.length}`],
        ...(chatEntries.length ? [['chat', `${tt('对话', 'Chat')} ${chatEntries.length}`]] : []),
        ['archive', `${tt('归档', 'Archive')} ${archivedEntries.length}`],
        ['all', `${tt('全部', 'All')}`],
    ]

    body.innerHTML = `<div class="cu-split">
        <div class="cu-left">
            <div class="cu-bar">
                <input class="field" type="search" data-mem-q value="${esc(memoryQuery)}" placeholder="${tt('搜索记忆…', 'Search memory…')}">
                <button type="button" class="b" data-mem-new>${icon('plus', 13)}${tt('新建', 'New')}</button>
            </div>
            <div class="cu-scope-bar">
                <div class="cu-scope-pills">${filterBtns.map(([id, label]) =>
                    `<button type="button" class="cu-scope-pill${memoryFilter === id ? ' on' : ''}" data-mem-filter="${id}">${esc(label)}</button>`
                ).join('')}</div>
                ${budgetText ? `<span class="cu-mem-budget" title="${tt('热记忆字符预算', 'Hot memory budget')}">${esc(budgetText)}</span>` : ''}
            </div>
            <div class="cu-list" data-mem-list></div>
        </div>
        ${sashHtml('custom')}
        <div class="cu-right" data-mem-detail></div>
    </div>`

    const listEl = body.querySelector('[data-mem-list]')
    const detailEl = body.querySelector('[data-mem-detail]')

    const poolForFilter = () => {
        if (memoryFilter === 'project') return projectEntries
        if (memoryFilter === 'global') return globalEntries
        if (memoryFilter === 'scoped') return scopedEntries
        if (memoryFilter === 'chat') return chatEntries
        if (memoryFilter === 'archive') return archivedEntries
        return activeEntries
    }

    const drawList = () => {
        const q = memoryQuery.trim().toLowerCase()
        const pool = poolForFilter()
        const filtered = q
            ? pool.filter((f) => {
                const nodes = (f.mounted_by || []).map((m) => `${m.node || ''} ${m.when || ''}`).join(' ')
                return `${f.title || ''} ${f.name} ${f.place_title || ''} ${nodes} ${f.text || ''}`.toLowerCase().includes(q)
            })
            : pool
        const idxHtml = (memoryFilter === 'all' && indexFile)
            ? `<div class="cu-sec">${tt('索引', 'Index')}</div>`
                + `<button type="button" class="cu-item${keyOf(indexFile) === selectedMemory ? ' on' : ''}" data-mem-sel="${esc(keyOf(indexFile))}">`
                + `${icon('context', 14)}<span class="cu-it-main"><b>MEMORY.md</b><small>${esc(budgetText || tt('只读', 'Read-only'))}</small></span></button>`
            : ''
        const secLabel = memoryFilter === 'project'
            ? `${placeTitle || tt('当前项目', 'Project')} (${filtered.length})`
            : memoryFilter === 'global'
                ? `${tt('全局', 'Global')} (${filtered.length})`
                : memoryFilter === 'scoped'
                    ? `${tt('按需挂载', 'Scoped')} (${filtered.length})`
                    : memoryFilter === 'chat'
                        ? `${tt('对话', 'Chat')} (${filtered.length})`
                        : memoryFilter === 'archive'
                            ? `${tt('已归档', 'Archived')} (${filtered.length})`
                            : `${tt('记忆', 'Memory')} (${filtered.length})`
        const entHtml = `<div class="cu-sec">${esc(secLabel)}</div>`
            + (filtered.length
                ? filtered.map((f) => {
                    const mounts = Array.isArray(f.mounted_by) ? f.mounted_by : []
                    const mountTag = mounts.length
                        ? `BT:${mounts.map((m) => m.node).filter(Boolean).join(',')}`
                        : (f.why_loaded === 'unmounted_scoped' ? tt('未挂载', 'Unmounted') : '')
                    const meta = [scopeLabel(f), mountTag, f.visibility === 'private' ? tt('仅私密', 'Private') : '', f.name].filter(Boolean).join(' · ')
                    return `<button type="button" class="cu-item${f.scope === 'memory_archive' ? ' dim' : ''}${keyOf(f) === selectedMemory ? ' on' : ''}" data-mem-sel="${esc(keyOf(f))}">`
                        + `${icon('file', 14)}<span class="cu-it-main"><b>${esc(f.title || f.name)}</b><small>${esc(meta)}</small></span></button>`
                }).join('')
                : empty(q ? tt('没有匹配', 'No matches') : tt('暂无条目', 'Empty'), ''))
        listEl.innerHTML = idxHtml + entHtml
    }

    const drawDetail = () => {
        editorDirty = false
        const cur = memFiles.find((f) => keyOf(f) === selectedMemory) || null
        if (!cur) {
            detailEl.innerHTML = empty(tt('未选择记忆', 'No memory selected'), '')
            return
        }
        const ro = !!cur.readonly
        const isArch = cur.scope === 'memory_archive'
        const isMem = cur.scope === 'memory'
        const curScopeVal = cur.mem_scope === 'project'
            ? 'project'
            : cur.mem_scope === 'scoped'
                ? 'scoped'
                : 'private'
        const curVisVal = cur.visibility === 'private' ? 'private' : 'shared'
        const scopeOpts = [
            ...(placeId ? [{ value: 'project', label: tt('当前项目', 'Project') }] : []),
            { value: 'private', label: tt('全局', 'Global') },
            { value: 'scoped', label: tt('按需挂载', 'Scoped') },
        ]
        const curScopeOpt = scopeOpts.find((o) => o.value === curScopeVal) || scopeOpts[0]
        const visOpts = [
            { value: 'shared', label: tt('共享', 'Shared') },
            { value: 'private', label: tt('仅私密', 'Private') },
        ]
        const curVisOpt = visOpts.find((o) => o.value === curVisVal) || visOpts[0]
        const scopeSelect = (isMem && cur.mem_scope !== 'chat')
            ? selectTriggerHtml({
                cls: 'cu-scope-sel',
                value: curScopeOpt.value,
                label: curScopeOpt.label,
                attrs: `data-mem-scope aria-label="${esc(tt('作用域', 'Scope'))}"`,
            })
            : ''
        const visSelect = isMem
            ? selectTriggerHtml({
                cls: 'cu-scope-sel',
                value: curVisOpt.value,
                label: curVisOpt.label,
                attrs: `data-mem-vis aria-label="${esc(tt('可见性', 'Visibility'))}"`,
            })
            : ''
        const mounts = Array.isArray(cur.mounted_by) ? cur.mounted_by : []
        const provWhy = whyLabel(cur)
        const provHtml = (isMem || isArch) && (provWhy || mounts.length)
            ? `<div class="cu-mem-prov" data-mem-prov>
                ${provWhy ? `<span class="cu-prov-pill${cur.why_loaded === 'unmounted_scoped' ? ' warn' : ''}">${esc(provWhy)}</span>` : ''}
                ${mounts.map((m) => `<span class="cu-prov-node${m.enabled === false ? ' dim' : ''}" title="${esc(m.when || '')}">${esc(m.node)}${m.when ? `<small>${esc(m.when)}</small>` : ''}${m.enabled === false ? `<em>${esc(tt('停用', 'off'))}</em>` : ''}</span>`).join('')}
              </div>`
            : ''
        const subLine = [scopeLabel(cur), curVisVal === 'private' ? tt('仅私密', 'Private') : '', cur.archive_reason || '', cur.path].filter(Boolean).join(' · ')
        detailEl.innerHTML = `<div class="cu-ins-head">
            <div><h3>${esc(cur.title || cur.name)}</h3><p class="cu-sub">${esc(subLine)}</p></div>
            <div class="cu-ins-acts">
                ${ro ? '' : `<span class="cu-dirty" data-dirty hidden>${tt('未保存', 'Unsaved')}</span>`}
                ${scopeSelect}
                ${visSelect}
                ${isMem ? `<button type="button" class="b quiet" data-mem-archive>${tt('归档', 'Archive')}</button>` : ''}
                ${isArch ? `<button type="button" class="b" data-mem-restore>${tt('恢复', 'Restore')}</button>` : ''}
                ${(isMem || isArch) ? `<button type="button" class="b quiet danger" data-mem-del>${tt('删除', 'Delete')}</button>` : ''}
                ${ro ? '' : `<button type="button" class="b" data-mem-save>${tt('保存', 'Save')}</button>`}
            </div>
        </div>
        ${provHtml}
        <textarea class="cu-editor" data-mem-text spellcheck="false"${ro ? ' readonly' : ''} placeholder="${tt('输入记忆内容…', 'Memory content…')}">${esc(cur.text || '')}</textarea>`
        const ta = detailEl.querySelector('[data-mem-text]'), dirty = detailEl.querySelector('[data-dirty]')
        const scSel = detailEl.querySelector('[data-mem-scope]')
        const visSel = detailEl.querySelector('[data-mem-vis]')
        const syncDirty = () => {
            if (!dirty) return
            const textChanged = ta ? ta.value !== (cur.text || '') : false
            const scopeChanged = scSel ? scSel.value !== curScopeVal : false
            const visChanged = visSel ? visSel.value !== curVisVal : false
            editorDirty = textChanged || scopeChanged || visChanged
            dirty.hidden = !editorDirty
        }
        if (ta && !ro) ta.oninput = syncDirty
        if (scSel) wireSelect(scSel, { options: scopeOpts, value: curScopeVal, align: 'end', onChange: syncDirty })
        if (visSel) wireSelect(visSel, { options: visOpts, value: curVisVal, align: 'end', onChange: syncDirty })
    }

    const openNewMemoryDialog = () => {
        const defaultScope = memoryFilter === 'scoped'
            ? 'scoped'
            : ((memoryFilter === 'global' || !placeId) ? 'private' : 'project')
        const newScopeOpts = [
            ...(placeId ? [{ value: 'project', label: `${tt('当前项目', 'Project')} · ${placeTitle}` }] : []),
            { value: 'private', label: tt('全局', 'Global') },
            { value: 'scoped', label: tt('按需挂载', 'Scoped') },
        ]
        const curNewScope = newScopeOpts.find((o) => o.value === defaultScope) || newScopeOpts[0]
        const newVisOpts = [
            { value: 'shared', label: tt('共享', 'Shared') },
            { value: 'private', label: tt('仅私密', 'Private') },
        ]
        const scopeRow = `<label><span>${tt('作用域', 'Scope')}</span>${selectTriggerHtml({ cls: 'field', value: curNewScope.value, label: curNewScope.label, attrs: 'data-m-scope' })}</label>
              <label><span>${tt('可见性', 'Visibility')}</span>${selectTriggerHtml({ cls: 'field', value: 'shared', label: newVisOpts[0].label, attrs: 'data-m-vis' })}</label>`
        const d = dialog(`<h5>${tt('新建记忆', 'New Memory')}</h5>
            <label><span>${tt('标题', 'Title')}</span><input class="field" data-m-title placeholder="${tt('例如：测试命令', 'e.g. Test command')}" autofocus></label>
            ${scopeRow}
            <label><span>${tt('文件名', 'Filename')}</span><input class="field" data-m-slug placeholder="test-command.md" spellcheck="false"></label>
            <label><span>${tt('内容', 'Content')}</span><textarea class="field" data-m-body rows="5" placeholder="${tt('记忆正文…', 'Content…')}"></textarea></label>
            <div class="row"><span class="res" role="status"></span><button type="button" class="btn quiet" data-no>${tt('取消', 'Cancel')}</button><button type="button" class="btn" data-default>${tt('创建', 'Create')}</button></div>`)
        const titleIn = d.querySelector('[data-m-title]'), slugIn = d.querySelector('[data-m-slug]')
        const bodyIn = d.querySelector('[data-m-body]'), scopeIn = d.querySelector('[data-m-scope]')
        const visIn = d.querySelector('[data-m-vis]'), res = d.querySelector('.res')
        if (scopeIn) wireSelect(scopeIn, { options: newScopeOpts, value: curNewScope.value })
        if (visIn) wireSelect(visIn, { options: newVisOpts, value: 'shared' })
        titleIn.oninput = () => {
            if (slugIn.dataset.touched) return
            const base = titleIn.value.trim().toLowerCase().replace(/[^a-z0-9\u4e00-\u9fa5_-]+/g, '-').replace(/^-+|-+$/g, '')
            slugIn.value = base ? `${base}.md` : ''
        }
        slugIn.oninput = () => { slugIn.dataset.touched = '1' }
        d.querySelector('[data-no]').onclick = closeDialog
        d.querySelector('[data-default]').onclick = async () => {
            const titleVal = titleIn.value.trim()
            let file = slugIn.value.trim().replace(/[\\/]/g, '')
            if (!file) file = `note-${Date.now().toString(36)}.md`
            if (!file.endsWith('.md')) file += '.md'
            if (file.startsWith('.')) { res.innerHTML = `<span class="c-failed">✕ ${tt('文件名不能以点开头', 'Filename cannot start with a dot')}</span>`; return }
            const content = bodyIn.value.trim()
            const chosenScope = scopeIn ? scopeIn.value : 'private'
            const chosenVis = visIn ? visIn.value : 'shared'
            const keyVal = titleVal || file.replace(/\.md$/i, '')
            const md = `---\nkey: ${JSON.stringify(keyVal)}\nscope: ${JSON.stringify(chosenScope)}\n`
                + (chosenVis === 'private' ? `visibility: "private"\n` : '')
                + (chosenScope === 'project' && placeId ? `place: ${JSON.stringify(placeId)}\n` : '')
                + `---\n${content || keyVal}\n`
            const r = await post('/api/app/rules', {
                identity: app.identity.id, ...chatScope(app), scope: 'memory',
                mem_scope: chosenScope, visibility: chosenVis,
                ...(chosenScope === 'project' && placeId ? { place: placeId } : {}),
                file, text: md,
            })
            if (!r.ok) { res.innerHTML = `<span class="c-failed">✕ ${esc(r.error)}</span>`; return }
            closeDialog()
            selectedMemory = `memory:${file}`
            if (memoryFilter === 'archive') memoryFilter = chosenScope === 'project' ? 'project' : (chosenScope === 'scoped' ? 'scoped' : 'global')
            toast(tt(`已创建 ${keyVal}`, `Created ${keyVal}`))
            renderMemory(app, body)
        }
    }

    const qIn = body.querySelector('[data-mem-q]')
    if (qIn) qIn.oninput = () => { memoryQuery = qIn.value; drawList() }
    body.onclick = async (e) => {
        const flt = e.target.closest('[data-mem-filter]')
        if (flt) {
            if (flt.dataset.memFilter === memoryFilter) return
            if (!(await guardUnsaved())) return
            memoryFilter = flt.dataset.memFilter
            body.querySelectorAll('[data-mem-filter]').forEach((b) => b.classList.toggle('on', b.dataset.memFilter === memoryFilter))
            const pool = poolForFilter()
            if (!pool.some((f) => keyOf(f) === selectedMemory)) {
                selectedMemory = pool[0] ? keyOf(pool[0]) : (memoryFilter === 'all' && indexFile ? keyOf(indexFile) : null)
            }
            drawList()
            drawDetail()
            return
        }
        if (e.target.closest('[data-mem-new]')) {
            if (!(await guardUnsaved())) return
            openNewMemoryDialog()
            return
        }
        const sel = e.target.closest('[data-mem-sel]')
        if (sel) {
            if (sel.dataset.memSel === selectedMemory) return
            if (!(await guardUnsaved())) return
            selectedMemory = sel.dataset.memSel
            drawList()
            drawDetail()
            return
        }
        const arch = e.target.closest('[data-mem-archive]')
        if (arch) {
            const cur = memFiles.find((f) => keyOf(f) === selectedMemory)
            if (!cur || cur.scope !== 'memory') return
            arch.disabled = true
            const r = await post('/api/app/rules', { identity: app.identity.id, ...chatScope(app), scope: 'memory', file: cur.name, action: 'archive' })
            arch.disabled = false
            if (!r.ok) return said(r)
            selectedMemory = null
            editorDirty = false
            toast(tt(`已归档 ${cur.title || cur.name}`, `Archived ${cur.title || cur.name}`))
            renderMemory(app, body)
            return
        }
        const rest = e.target.closest('[data-mem-restore]')
        if (rest) {
            const cur = memFiles.find((f) => keyOf(f) === selectedMemory)
            if (!cur || cur.scope !== 'memory_archive') return
            rest.disabled = true
            const r = await post('/api/app/rules', { identity: app.identity.id, ...chatScope(app), scope: 'memory_archive', file: cur.name, action: 'restore' })
            rest.disabled = false
            if (!r.ok) return said(r)
            selectedMemory = `memory:${cur.name}`
            memoryFilter = 'all'
            editorDirty = false
            toast(tt(`已恢复 ${cur.title || cur.name}`, `Restored ${cur.title || cur.name}`))
            renderMemory(app, body)
            return
        }
        const del = e.target.closest('[data-mem-del]')
        if (del) {
            const cur = memFiles.find((f) => keyOf(f) === selectedMemory)
            if (!cur || (cur.scope !== 'memory' && cur.scope !== 'memory_archive')) return
            if (!(await confirm({
                title: tt(`删除“${cur.title || cur.name}”？`, `Delete "${cur.title || cur.name}"?`),
                text: tt('此操作无法撤销。', 'This cannot be undone.'),
                yes: tt('删除', 'Delete'),
                danger: true,
            }))) return
            del.disabled = true
            const r = await post('/api/app/rules', { identity: app.identity.id, ...chatScope(app), scope: cur.scope, file: cur.name, action: 'delete' })
            del.disabled = false
            if (!r.ok) return said(r)
            selectedMemory = null
            editorDirty = false
            toast(tt(`已删除 ${cur.title || cur.name}`, `Deleted ${cur.title || cur.name}`))
            renderMemory(app, body)
            return
        }
        const save = e.target.closest('[data-mem-save]')
        if (save) {
            const cur = memFiles.find((f) => keyOf(f) === selectedMemory)
            const ta = detailEl.querySelector('[data-mem-text]'), scSel = detailEl.querySelector('[data-mem-scope]')
            const visSel = detailEl.querySelector('[data-mem-vis]')
            if (!cur || !ta) return
            const nextScope = scSel ? scSel.value : undefined
            const nextVis = visSel ? visSel.value : undefined
            save.disabled = true
            const r = await post('/api/app/rules', {
                identity: app.identity.id, ...chatScope(app), scope: 'memory', file: cur.name, text: ta.value,
                ...(nextScope ? { mem_scope: nextScope, ...(nextScope === 'project' && placeId ? { place: placeId } : {}) } : {}),
                ...(nextVis ? { visibility: nextVis } : {}),
            })
            save.disabled = false
            if (!r.ok) return said(r)
            editorDirty = false
            toast(tt(`已保存 ${cur.title || cur.name}`, `Saved ${cur.title || cur.name}`))
            renderMemory(app, body)
            return
        }
    }
    drawList()
    drawDetail()
}

// ── 4. Behavior Tree (Two-Pane File Explorer — local filter update preserves search focus!) ──
function flattenNodes(nodes, out = []) {
    for (const n of nodes || []) {
        out.push(n)
        if (n.children && n.children.length) flattenNodes(n.children, out)
    }
    return out
}

function findNode(nodes, name) {
    for (const n of nodes || []) {
        if (n.name === name) return n
        const hit = findNode(n.children, name)
        if (hit) return hit
    }
    return null
}

function siblingsOf(nodes, targetName, parent = null) {
    for (const n of nodes || []) {
        if (n.name === targetName) return { parent, list: nodes }
        const hit = siblingsOf(n.children, targetName, n.name)
        if (hit) return hit
    }
    return { parent: null, list: [] }
}

function matchesFilter(node, q) {
    if (!q) return true
    const lbl = node.label && typeof node.label === 'object' ? `${node.label.zh || ''} ${node.label.en || ''}` : ''
    if (`${node.name} ${node.about || ''} ${lbl}`.toLowerCase().includes(q)) return true
    return (node.children || []).some((c) => matchesFilter(c, q))
}

const KIND_GLYPH = { selector: '?', sequence: '→', parallel: '⇉' }
const nodeLabel = (n) => treeNodeLabel(n)

const SIM_PRESETS = {
    owner: { event: 'owner.message', place: 'main', addressed: true },
    folder: { event: 'folder.changed', place: 'repo', addressed: false },
    commons: { event: 'commons.message', place: 'commons', addressed: true },
    idle: { event: 'world.idle', place: '', addressed: false },
    facts: { event: '', place: '', addressed: false },
}

const simPresetOptions = () => {
    const base = Object.entries(SIM_PRESETS).map(([key, preset]) => ({
        value: key,
        label: preset.event || tt('仅事实', 'Facts only'),
    }))
    const seen = new Set(Object.values(SIM_PRESETS).map((p) => p.event).filter(Boolean))
    const dynamic = collectTreeProbes(treeNodes)
        .filter((p) => p.event ? !seen.has(p.event) || p.place : Boolean(p.action_desc))
        .slice(0, 12)
        .map((p) => ({ value: `dyn:${p.key}`, label: p.label, probe: p }))
    return [...base, ...dynamic]
}

const LAYOUT_LABELS = {
    up: ['↑ 向上生长', '↑ Upward'],
    radial: ['◎ 中心辐射', '◎ Radial'],
    down: ['↓ 自上而下', '↓ Top-down'],
    right: ['→ 从左到右', '→ Left-to-right'],
}

function layoutMenuHtml() {
    const items = TREE_LAYOUTS.map((mode) => {
        const [zh, en] = LAYOUT_LABELS[mode]
        const on = treeLayoutMode === mode
        return `<button type="button" class="st-layout-opt${on ? ' on' : ''}" data-bt-layout="${mode}" role="menuitemradio" aria-checked="${on}">${esc(tt(zh, en))}</button>`
    }).join('')
    return `<div class="st-layout-pop" data-bt-layout-pop${layoutMenuOpen ? '' : ' hidden'} role="menu" aria-label="${esc(tt('布局方式', 'Layout'))}">
        ${items}
        <div class="st-layout-sep"></div>
        <button type="button" class="st-layout-opt" data-bt-view="list" role="menuitemradio" aria-checked="false">${esc(tt('≡ 列表大纲', '≡ Outline list'))}</button>
    </div>`
}

function simFormHtml() {
    const opts = simPresetOptions()
    const cur = opts.find((o) => o.value === simDraft.preset) || opts[0]
    return `<form class="bt-sim" data-bt-sim-form>
        <div class="bt-sim-grid">
            <label><span>${tt('预设', 'Preset')}</span>${selectTriggerHtml({ cls: 'field', value: cur.value, label: cur.label, attrs: 'name="sim_preset" data-bt-sim-preset' })}</label>
            <label><span>${tt('事件', 'Event')}</span><input class="field" name="sim_event" value="${esc(simDraft.event)}"></label>
            <label><span>${tt('位置', 'Place')}</span><input class="field" name="sim_place" value="${esc(simDraft.place)}"></label>
            <label class="bt-sim-check"><input type="checkbox" name="sim_addressed"${simDraft.addressed ? ' checked' : ''}>${tt('被点名', 'Addressed')}</label>
            <label><span>${tt('事实 JSON', 'Facts JSON')}</span><input class="field" name="sim_facts" value="${esc(simDraft.facts)}" placeholder='{"battery": 15}'></label>
            <button type="submit" class="b pri" name="sim_run">${tt('运行', 'Run')}</button>
        </div>
        <div class="bt-sim-res" data-bt-sim-result aria-live="polite"></div>
    </form>`
}

function simResultHtml() {
    if (!simResult) return ''
    const { primary, zero_llm, duration_ms, contexts, lit_paths } = simResult
    return `<span class="bt-sim-badge${zero_llm ? ' zero' : ''}">${zero_llm ? '0-LLM' : 'LLM'}</span>
        <span>${esc(duration_ms)} ms</span>
        ${primary ? `<button type="button" class="bt-sim-path" data-bt-sel="${esc(primary.name)}">${esc(primary.name)}</button>` : ''}
        <span>${tt(`${contexts.length} 个上下文`, `Contexts: ${contexts.length}`)}</span>
        <button type="button" class="b quiet" data-bt-sim-clear>${tt('清除', 'Clear')}</button>
        ${lit_paths.length ? `<div class="bt-sim-paths">${lit_paths.map((path) =>
            `<button type="button" class="bt-sim-path" data-bt-sel="${esc(path.at(-1))}">${esc(path.join(' › '))}</button>`).join('')}</div>` : ''}`
}

function hasCustomInSubtree(node) {
    if (!node) return false
    if (node.custom) return true
    return (node.children || []).some((c) => hasCustomInSubtree(c))
}

function renderTreeNodesHtml(nodes, depth, q, pathSet, hitName, ctxSet, learnedOnly = false) {
    const visible = (nodes || []).filter((n) => {
        if (!matchesFilter(n, q)) return false
        if (learnedOnly && depth >= 1 && !q && !pathSet.has(n.name) && !ctxSet.has(n.name) && n.name !== hitName) {
            return hasCustomInSubtree(n)
        }
        return true
    })
    return visible.map((n, idx) => {
        const hasChildren = !!(n.children && n.children.length > 0)
        const kind = n.kind || (hasChildren || !n.do || n.slot ? 'selector' : 'leaf')
        const isFolder = kind !== 'leaf' || hasChildren || !n.do || !!n.slot
        const isOpen = isFolder && (treeExpanded.has(n.name) || (!!q && hasChildren))
        const pad = 8 + depth * 16
        const selected = !addingNode && selectedNode === n.name
        const glyph = KIND_GLYPH[kind] || ''
        const lbl = displayNodeLabel(n, depth)
        const tip = n.about && n.about !== lbl ? n.about : n.name
        const rowHtml = `<div class="bt-row${selected ? ' on' : ''}${n.enabled === false ? ' dim' : ''}${n.lit ? ' lit' : ''}${pathSet.has(n.name) ? ' sim-path' : ''}${n.name === hitName ? ' sim-hit' : ''}${ctxSet.has(n.name) ? ' sim-ctx' : ''}" draggable="true" data-bt-node="${esc(n.name)}" data-bt-folder="${isFolder ? '1' : '0'}" style="padding-left:${pad}px">
            <button type="button" class="bt-tw" data-bt-toggle="${esc(n.name)}" aria-label="${isOpen ? tt('折叠', 'Collapse') : tt('展开', 'Expand')}">${isFolder ? icon(isOpen ? 'down' : 'right', 11) : ''}</button>
            <button type="button" class="bt-pick" data-bt-sel="${esc(n.name)}" title="${esc(tip)}">
                <span class="bt-ord">${glyph || (idx + 1)}</span>
                ${icon(isFolder ? 'folder' : 'file', 14)}
                <span class="bt-name">${esc(lbl)}</span>
                ${isFolder && !hasChildren ? '<em class="bt-off">0</em>' : ''}
                ${n.lit ? '<i class="bt-dot" title="Active"></i>' : ''}
                ${n.enabled === false ? `<em class="bt-off">${tt('停用', 'off')}</em>` : ''}
            </button>
            <span class="bt-acts">
                ${idx > 0 ? `<button type="button" class="pa" data-bt-up="${esc(n.name)}" data-before="${esc(visible[idx - 1].name)}" data-tip="${tt('上移优先级', 'Move up')}">${icon('up', 12)}</button>` : ''}
                ${idx < visible.length - 1 ? `<button type="button" class="pa" data-bt-down="${esc(n.name)}" data-after="${esc(visible[idx + 1].name)}" data-tip="${tt('下移优先级', 'Move down')}">${icon('down', 12)}</button>` : ''}
            </span>
        </div>`
        const childrenHtml = isOpen
            ? (hasChildren
                ? renderTreeNodesHtml(n.children, depth + 1, q, pathSet, hitName, ctxSet, learnedOnly)
                : `<div class="bt-row dim" style="padding-left:${pad + 24}px"><span class="bt-off">${tt('空', 'Empty')}</span></div>`)
            : ''
        return rowHtml + childrenHtml
    }).join('')
}

function answerParts(doObj) {
    if (!doObj || typeof doObj !== 'object') return { kind: 'none', arg: '' }
    if ('wake' in doObj) return { kind: 'wake', arg: '' }
    if ('stop' in doObj && 'remind' in doObj) return { kind: 'stop_remind', arg: String(doObj.remind || '') }
    if ('stop' in doObj) return { kind: 'stop', arg: '' }
    if ('remind' in doObj) return { kind: 'remind', arg: String(doObj.remind || '') }
    if ('skill' in doObj) return { kind: 'skill', arg: String(doObj.skill || '') }
    if ('inject' in doObj) {
        const inj = doObj.inject
        if (typeof inj === 'string') return { kind: 'inject', arg: inj }
        if (inj && typeof inj === 'object') {
            if (inj.text && !inj.providers && !inj.memory && !inj.skills) {
                return { kind: 'inject', arg: String(inj.text) }
            }
            return { kind: 'inject', arg: JSON.stringify(inj) }
        }
        return { kind: 'inject', arg: '' }
    }
    if ('nothing' in doObj) return { kind: 'nothing', arg: '' }
    return { kind: 'none', arg: '' }
}

function buildAnswer(kind, arg) {
    if (kind === 'wake') return { wake: true }
    if (kind === 'stop') return { stop: true }
    if (kind === 'remind') return { remind: arg || 'Reminder' }
    if (kind === 'stop_remind') return { stop: true, remind: arg || 'Stopped' }
    if (kind === 'skill') return { skill: arg || '' }
    if (kind === 'inject') {
        const raw = String(arg || '').trim()
        if (raw.startsWith('{')) {
            try {
                const parsed = JSON.parse(raw)
                if (parsed && typeof parsed === 'object') return { inject: parsed }
            } catch {}
        }
        return { inject: { text: raw } }
    }
    if (kind === 'nothing') return { nothing: true }
    return null
}

const btKindOptions = () => [
    { value: 'leaf', label: tt('叶节点 (Leaf)', 'Leaf') },
    { value: 'selector', label: tt('选择组合 (Selector ?)', 'Selector (?)') },
    { value: 'sequence', label: tt('顺序组合 (Sequence →)', 'Sequence (→)') },
    { value: 'parallel', label: tt('并行组合 (Parallel ⇉)', 'Parallel (⇉)') },
]

const btUnderOptions = (situations) => [
    { value: '', label: tt('根目录', 'Root') },
    ...(situations || []).map((s) => ({ value: String(s.name), label: nodeLabel(s) })),
]

const btPresetOptions = () => [
    { value: 'event', label: tt('事件触发 (Event)', 'Event trigger') },
    { value: 'action', label: tt('原子行为情境 (Action)', 'Atomic action context') },
    { value: 'outcome', label: tt('动作结果 (Outcome)', 'Action outcome') },
    { value: 'fact', label: tt('黑板事实 (Blackboard fact)', 'Blackboard fact') },
]

const btDoOptions = (includeStopRemind = false) => [
    { value: 'wake', label: tt('唤醒 Agent', 'Wake agent') },
    { value: 'inject', label: tt('注入工作上下文', 'Inject working context') },
    { value: 'remind', label: tt('提醒用户', 'Remind owner') },
    { value: 'skill', label: tt('运行技能', 'Run skill') },
    { value: 'stop', label: tt('停止当前任务', 'Stop task') },
    ...(includeStopRemind ? [{ value: 'stop_remind', label: tt('停止并提醒', 'Stop & remind') }] : []),
    { value: 'nothing', label: tt('忽略', 'Do nothing') },
    { value: 'none', label: includeStopRemind ? tt('组合容器', 'Composite only') : tt('仅作为组合容器', 'Composite only (no action)') },
]

function withNewNodePreview(nodes, draft) {
    if (!nodes || !nodes.length) return nodes || []
    const targetParent = (draft && draft.under) || nodes[0].name
    const label = (draft && (String(draft.about || '').trim() || String(draft.name || '').trim())) || tt('新节点', 'New node')
    const kind = (draft && draft.kind) || 'leaf'
    const ghost = {
        name: '__new_preview__',
        label: { zh: label, en: label },
        about: label,
        kind,
        do: kind === 'leaf' ? buildAnswer((draft && draft.do_kind) || 'wake', (draft && draft.do_arg) || '') : null,
        custom: true,
        enabled: true,
        preview_new: true,
        children: [],
    }
    let inserted = false
    const attach = (list) => (list || []).map((n) => {
        if (n.name === targetParent) {
            inserted = true
            return { ...n, children: [...(n.children || []), ghost] }
        }
        if (!n.children || !n.children.length) return n
        const nextChildren = attach(n.children)
        return nextChildren === n.children ? n : { ...n, children: nextChildren }
    })
    const out = attach(nodes)
    if (!inserted && out[0]) {
        out[0] = { ...out[0], children: [...(out[0].children || []), ghost] }
    }
    return out
}

function inspectorHtml(node, situations) {
    if (addingNode) {
        const kindOpts = btKindOptions()
        const curKind = kindOpts.find((o) => o.value === newNodeDraft.kind) || kindOpts[0]
        const underOpts = btUnderOptions(situations)
        const curUnder = underOpts.find((o) => o.value === (newNodeDraft.under || selectedNode)) || underOpts[0]
        const presetOpts = btPresetOptions()
        const doOpts = btDoOptions(false)
        const curDo = doOpts.find((o) => o.value === newNodeDraft.do_kind) || doOpts[0]
        return `<form class="bt-form" data-bt-create>
            <div class="cu-ins-head"><h3>${tt('新建行为树节点', 'New behavior tree node')}</h3><button type="button" class="b quiet" data-bt-cancel>${tt('取消', 'Cancel')}</button></div>
            <label><span>${tt('名称 (ID)', 'Name (ID)')}</span><input class="field" name="name" required value="${esc(newNodeDraft.name)}" placeholder="low_battery_stop" spellcheck="false"></label>
            <label><span>${tt('说明', 'Label')}</span><input class="field" name="about" value="${esc(newNodeDraft.about)}" placeholder="${tt('电量低 → 停止当前任务', 'Low battery -> stop current task')}"></label>
            <label><span>${tt('节点类型', 'Node kind')}</span>${selectTriggerHtml({ cls: 'field', inputName: 'kind', value: curKind.value, label: curKind.label, attrs: 'data-bt-kind' })}</label>
            <label><span>${tt('所属目录', 'Parent folder')}</span>${selectTriggerHtml({ cls: 'field', inputName: 'under', value: curUnder.value, label: curUnder.label, attrs: 'data-bt-under' })}</label>
            <label><span>${tt('条件模板', 'Preset')}</span>${selectTriggerHtml({ cls: 'field', value: presetOpts[0].value, label: presetOpts[0].label, attrs: 'data-bt-preset' })}</label>
            <label><span>${tt('条件 (When)', 'Condition (When)')}</span><textarea class="field mono" name="when" rows="3" spellcheck="false">{"event": "*", "match": {"addressed": true}}</textarea></label>
            <label><span>${tt('动作 (Do)', 'Action (Do)')}</span>${selectTriggerHtml({ cls: 'field', inputName: 'do_kind', value: curDo.value, label: curDo.label, attrs: 'data-do-kind' })}</label>
            <label data-arg-row${['remind', 'stop_remind', 'skill', 'inject'].includes(curDo.value) ? '' : ' hidden'}><span>${tt('参数', 'Argument')}</span><input class="field" name="do_arg" value="${esc(newNodeDraft.do_arg)}" placeholder=""></label>
            <div class="cu-form-foot"><button type="submit" class="b">${tt('创建节点', 'Create node')}</button></div>
        </form>`
    }
    if (!node) return empty(tt('从左侧目录选择节点，或点击“新建”添加规则', 'Select a node from the tree or click New'), '')
    const isHard = node.invariant === 'hard' || !!node.core
    const e = evidence(isHard ? 'builtin' : (node.evidence || 'proposed'))
    const ans = answerParts(node.do)
    const editable = !isHard && node.editable !== false
    const nodeKind = node.kind || (!node.do || (node.children && node.children.length > 0) ? 'selector' : 'leaf')
    const actLabels = { wake: tt('唤醒 Ghost Bot', 'Wake Ghost Bot'), inject: tt('注入工作上下文', 'Inject context'), remind: tt('提醒用户', 'Remind owner'), skill: tt('运行技能', 'Run skill'), stop: tt('停止当前任务', 'Stop task'), stop_remind: tt('停止并提醒', 'Stop & remind'), nothing: tt('忽略', 'Do nothing'), none: tt('组合节点', 'Composite') }
    const kindLabels = { leaf: tt('叶节点', 'Leaf'), selector: 'Selector (?)', sequence: 'Sequence (→)', parallel: 'Parallel (⇉)' }
    const kindLabel = kindLabels[nodeKind] || nodeKind
    const doneCnt = Number(node.done ?? 0), failCnt = Number(node.failed ?? 0)
    const statsText = (doneCnt || failCnt)
        ? tt(`触发 ${node.uses ?? 0} · 成功 ${doneCnt} · 失败 ${failCnt}`, `${node.uses ?? 0} triggers · ${doneCnt} done · ${failCnt} failed`)
        : tt(`触发 ${node.uses ?? 0} 次`, `${node.uses ?? 0} triggers`)
    const originMeta = node.origin && typeof node.origin === 'object'
        ? [node.origin.chat ? `chat: ${node.origin.chat}` : '', node.origin.compiler ? `compiler: ${node.origin.compiler}` : ''].filter(Boolean).join(' · ')
        : ''
    const editDoOpts = btDoOptions(true)
    const curEditDo = editDoOpts.find((o) => o.value === ans.kind) || editDoOpts[editDoOpts.length - 1]
    const dispTitle = displayNodeLabel(node, 2)
    return `<form class="bt-form" data-bt-edit="${esc(node.name)}">
        <div class="cu-ins-head">
            <div><h3>${esc(dispTitle)}</h3><p class="cu-sub">${esc(node.name)} · ${kindLabel} · ${isHard ? tt('硬不变式', 'Hard invariant') : tt('可变节点', 'Soft')}${originMeta ? ' · ' + esc(originMeta) : ''}</p></div>
            <div class="cu-ins-acts">
                ${mark(e.text, e.cls)}
                <span class="fv">${statsText}</span>
                ${node.name === 'root' ? '' : `<button type="button" class="b quiet" data-bt-test-node="${esc(node.name)}" title="${esc(tt('按该节点条件运行推演', 'Simulate with this node condition'))}">${tt('测试', 'Test')}</button>`}
                ${node.name === 'root' ? '' : `<button type="button" class="b${node.enabled === false ? '' : ' quiet'}" data-bt-enable="${esc(node.name)}" data-on="${node.enabled === false ? '1' : '0'}">${node.enabled === false ? tt('启用', 'Enable') : tt('停用', 'Disable')}</button>`}
                ${isHard ? '' : `<button type="button" class="b quiet danger" data-bt-del="${esc(node.name)}">${tt('删除', 'Delete')}</button>`}
            </div>
        </div>
        ${!editable
            ? `${node.about ? `<label><span>${tt('完整说明', 'Description')}</span><div class="bt-readonly">${esc(node.about)}</div></label>` : ''}
               <label><span>${tt('触发条件 (When)', 'Condition (When)')}</span><div class="bt-readonly">${esc(JSON.stringify(node.when, null, 2))}</div></label>
               <label><span>${tt('执行动作 (Do)', 'Action (Do)')}</span><div class="bt-readonly">${esc(actLabels[ans.kind] || ans.kind)}${ans.arg ? ` · ${esc(ans.arg)}` : ''}</div></label>`
            : `<label><span>${tt('说明', 'Label')}</span><input class="field" name="about" value="${esc(node.about || dispTitle)}"></label>
               <label><span>${tt('触发条件 (When)', 'Condition (When)')}</span><textarea class="field mono" name="when" rows="4" spellcheck="false">${esc(JSON.stringify(node.when, null, 2))}</textarea></label>
               <label><span>${tt('执行动作 (Do)', 'Action (Do)')}</span>${selectTriggerHtml({ cls: 'field', inputName: 'do_kind', value: curEditDo.value, label: curEditDo.label, attrs: 'data-do-kind' })}</label>
               <label data-arg-row${['remind', 'stop_remind', 'skill', 'inject'].includes(ans.kind) ? '' : ' hidden'}><span>${tt('参数', 'Argument')}</span><input class="field" name="do_arg" value="${esc(ans.arg)}"></label>
               <div class="cu-form-foot"><button type="submit" class="b">${tt('保存修改', 'Save changes')}</button></div>`}
    </form>`
}

async function renderTree(app, body) {
    const got = await get('/api/agent/tree', { identity: app.identity.id, all: 1 })
    if (!got) { body.innerHTML = problem(failed.get('/api/agent/tree'), { retry: 'customizations' }); return }
    treeNodes = got.nodes || []
    simResult = null
    const git = got.git || null
    const summary = computeTreeSummary(treeNodes, got.summary || null, git)
    const flat = flattenNodes(treeNodes)
    const situations = flat.filter((n) => n.situation)
    if (treeExpanded.size === 0) {
        treeExpanded.add('root')
        treeExpanded.add('dispatch')
    }
    if (!selectedNode && flat.length) selectedNode = flat[0].name
    if (selectedNode && !findNode(treeNodes, selectedNode)) selectedNode = flat[0] ? flat[0].name : null

    const gitBranches = (git && git.available && Array.isArray(git.branches) && git.branches.length) ? git.branches : null
    const curGitBranch = gitBranches ? (git.branch || gitBranches[0] || '') : ''
    const isCanvas = treeViewMode !== 'list'
    if (!isCanvas && !treeDrawerInitForList) {
        treeDrawerOpen = true
        treeDrawerInitForList = true
    } else if (isCanvas) {
        treeDrawerInitForList = false
    }
    const hasCustom = summary.custom > 0
    const showFocusToggle = hasCustom && summary.custom < summary.total
    const effectiveFocus = !hasCustom
        ? 'all'
        : (treeFocusMode === 'auto' ? (summary.total > 24 ? 'learned' : 'all') : treeFocusMode)
    if (canvasCollapsed === null) {
        canvasCollapsed = defaultCollapsedSet(treeNodes, { focusMode: effectiveFocus })
    }
    const gitControls = gitBranches
        ? `<div class="bt-git-ctrl">
            ${selectTriggerHtml({ cls: 'field', value: curGitBranch, label: curGitBranch, attrs: `data-bt-branch aria-label="${esc(tt('分支', 'Branch'))}"` })}
            <span class="fv mono">${esc(git.head || '')}${git.clean === false ? ' *' : ''}</span>
           </div>`
        : ''

    const focusToggleHtml = showFocusToggle
        ? `<div class="bt-view-sw bt-focus-sw" role="group" aria-label="${esc(tt('聚焦范围', 'Focus scope'))}">
            <button type="button" class="${effectiveFocus === 'learned' ? 'on' : ''}" data-bt-focus="learned" aria-pressed="${effectiveFocus === 'learned'}">${esc(tt(`成长 ${summary.custom}`, `Learned ${summary.custom}`))}</button>
            <button type="button" class="${effectiveFocus === 'all' ? 'on' : ''}" data-bt-focus="all" aria-pressed="${effectiveFocus === 'all'}">${esc(tt(`全部 ${summary.total}`, `All ${summary.total}`))}</button>
           </div>`
        : ''

    const hudItems = [
        tt(`${summary.total} 节点`, `${summary.total} nodes`),
        summary.custom ? tt(`${summary.custom} 成长`, `${summary.custom} learned`) : '',
        summary.total_uses ? tt(`${summary.total_uses} 次触发`, `${summary.total_uses} triggers`) : '',
        summary.commits ? tt(`${summary.commits} 次提交`, `${summary.commits} commits`) : '',
    ].filter(Boolean)

    body.innerHTML = `<div class="bt-shell${isCanvas ? ' mode-canvas' : ' mode-list'}">
        <div class="bt-toolbar">
            <div class="bt-view-sw" role="group" aria-label="${esc(tt('视图模式', 'View mode'))}">
                <button type="button" class="${isCanvas ? 'on' : ''}" data-bt-view="canvas" aria-pressed="${isCanvas}">${icon('branch', 13)}<span>${tt('技能树', 'Tree')}</span></button>
                <button type="button" class="${!isCanvas ? 'on' : ''}" data-bt-view="list" aria-pressed="${!isCanvas}">${icon('menu', 13)}<span>${tt('列表', 'List')}</span></button>
            </div>
            ${focusToggleHtml}
            <input class="field bt-search" type="search" data-bt-q value="${esc(treeQuery)}" placeholder="${tt('搜索行为树节点…', 'Search tree…')}">
            ${gitControls}
            <div class="bt-tb-acts">
                ${isCanvas && git?.available ? `<button type="button" class="b" data-bt-history-toggle aria-controls="bt-history" aria-expanded="false">${tt('历史', 'History')}</button>` : ''}
                ${isCanvas && treeNodes.length ? `<div class="bt-export" role="group" aria-label="${tt('导出技能树', 'Export Skill Tree')}">
                    <button type="button" class="b quiet" data-bt-export="svg" aria-label="${tt('导出 SVG', 'Export SVG')}">SVG</button>
                    <button type="button" class="b quiet" data-bt-export="png" aria-label="${tt('导出 PNG', 'Export PNG')}">PNG</button>
                </div>` : ''}
                <button type="button" class="b" data-bt-new>${icon('plus', 13)}${tt('新建', 'New')}</button>
                <button type="button" class="b" data-bt-sim-toggle aria-pressed="${simOpen}">${tt('仿真', 'Simulate')}</button>
            </div>
        </div>
        ${isCanvas && git?.available ? `<section class="bt-history" id="bt-history" aria-label="${tt('Git 历史', 'Git history')}" hidden>
            <div class="bt-history-log">
                <div class="bt-history-status" role="status" data-bt-history-status></div>
                <ol class="bt-history-list" data-bt-history-list></ol>
                <button type="button" class="b" data-bt-history-more hidden>${tt('加载更早提交', 'Load older commits')}</button>
            </div>
            <div class="bt-history-detail">
                <div class="bt-history-status" role="status" data-bt-history-detail></div>
                <pre class="bt-history-diff" data-bt-history-diff tabindex="0" aria-label="${tt('提交差异', 'Commit diff')}" hidden></pre>
            </div>
        </section>` : ''}
        <div class="cu-split">
            <div class="cu-left bt-list-pane"${isCanvas ? ' hidden' : ''}>
                <div class="bt-explorer" data-bt-root></div>
            </div>
            ${sashHtml('custom')}
            <div class="bt-stage">
                <div class="st-hud" aria-label="${esc(tt('树统计', 'Tree stats'))}">
                    ${hudItems.map((txt) => `<span class="st-chip">${esc(txt)}</span>`).join('')}
                </div>
                <div class="st-canvas" data-bt-canvas></div>
                <div class="st-legend" aria-hidden="true">
                    <span><i class="sw sw-comp"></i>${tt('组合', 'Combinator')}</span>
                    <span><i class="sw sw-leaf"></i>${tt('效应', 'Effect')}</span>
                    <span><i class="sw sw-gate"></i>${tt('守卫', 'Guard')}</span>
                </div>
                <div class="st-zoom" role="group" aria-label="${esc(tt('画布视图', 'Canvas controls'))}">
                    ${layoutMenuHtml()}
                    <button type="button" class="b quiet st-fit" data-bt-layout-toggle aria-haspopup="menu" aria-expanded="${layoutMenuOpen}" title="${esc(tt('切换布局或列表视图', 'Switch layout or outline list'))}">${esc(tt('布局', 'Layout'))}</button>
                    <button type="button" class="b quiet st-fit" data-bt-fold-all>${canvasCollapsed.size > 0 ? tt('展开', 'Expand') : tt('收拢', 'Fold')}</button>
                    <button type="button" class="pa" data-st-zoom-out aria-label="${esc(tt('缩小', 'Zoom out'))}">${icon('minus', 12)}</button>
                    <span class="st-zoom-val" data-st-zoom-val title="${esc(tt('重置 100%', 'Reset 100%'))}">100%</span>
                    <button type="button" class="pa" data-st-zoom-in aria-label="${esc(tt('放大', 'Zoom in'))}">${icon('plus', 12)}</button>
                    <button type="button" class="b quiet st-fit" data-st-zoom-fit>${tt('适配', 'Fit')}</button>
                </div>
            </div>
            <div class="cu-right bt-detail-pane${!treeDrawerOpen && !addingNode && !simOpen ? ' collapsed' : ''}" data-bt-drawer>
                <div class="bt-drawer-bar"><span class="bt-drawer-title">${tt('节点详情', 'Inspector')}</span><button type="button" class="pa" data-bt-drawer-close aria-label="${esc(tt('收起', 'Close'))}">${icon('close', 13)}</button></div>
                <div data-bt-sim${simOpen ? '' : ' hidden'}>${simFormHtml()}</div>
                <div data-bt-detail></div>
            </div>
        </div>
    </div>`

    const exp = body.querySelector('[data-bt-root]')
    const canvasHost = body.querySelector('[data-bt-canvas]')
    const stageEl = body.querySelector('.bt-stage')
    const drawerEl = body.querySelector('[data-bt-drawer]')
    const detail = body.querySelector('[data-bt-detail]')
    const sim = body.querySelector('[data-bt-sim]')
    const simToggle = body.querySelector('[data-bt-sim-toggle]')
    const simForm = sim.querySelector('[data-bt-sim-form]')
    const simStrip = sim.querySelector('[data-bt-sim-result]')
    const foldAllBtn = body.querySelector('[data-bt-fold-all]')
    let curFocus = effectiveFocus
    let layout = null
    let viewport = null
    let changedNodes = new Set()

    const syncDrawer = () => {
        if (!drawerEl) return
        const show = treeDrawerOpen || addingNode || simOpen
        drawerEl.classList.toggle('collapsed', !show)
    }

    const syncFoldAllBtn = () => {
        if (!foldAllBtn) return
        const hasFolded = canvasCollapsed.size > 0
        foldAllBtn.textContent = hasFolded ? tt('展开', 'Expand') : tt('收拢', 'Fold')
    }

    const drawCanvas = ({ refit = false, anchorName = null, preserveViewport = false } = {}) => {
        if (!canvasHost) return
        if (!treeNodes.length) {
            canvasHost.innerHTML = empty(tt('行为树为空', 'No nodes'))
            return
        }
        const q = treeQuery.trim().toLowerCase()
        const pathSet = new Set(simResult?.lit_paths.flat())
        const hitName = simResult?.primary?.name || null
        const ctxSet = new Set(simResult?.contexts.map((node) => node.name))
        const forceVisible = new Set([...pathSet, ...ctxSet, ...changedNodes])
        if (hitName) forceVisible.add(hitName)
        const sourceNodes = addingNode ? withNewNodePreview(treeNodes, newNodeDraft) : treeNodes
        let activeCollapsed = canvasCollapsed
        if (addingNode) {
            const newAnc = ancestorSetOf(sourceNodes, '__new_preview__')
            for (const a of newAnc) forceVisible.add(a)
            activeCollapsed = new Set([...(canvasCollapsed || [])].filter((k) => !newAnc.has(k)))
        }
        const projected = projectSkillTree(sourceNodes, {
            focusMode: curFocus,
            collapsed: activeCollapsed,
            expandedCore: canvasExpandedCore,
            forceVisible,
            query: q,
        })
        const prevLayout = layout
        const prevState = viewport ? { ...viewport.state } : null
        const effectiveLayout = isCanvas ? treeLayoutMode : 'right'
        layout = computeTreeLayout(projected.nodes, { layout: effectiveLayout })

        let initialState = null
        if (!refit && prevLayout && prevState) {
            const rect = (stageEl || canvasHost).getBoundingClientRect
                ? (stageEl || canvasHost).getBoundingClientRect()
                : { width: 960, height: 560 }
            if (anchorName) {
                initialState = computeAnchoredViewport(prevLayout, layout, prevState, anchorName, rect)
            } else if (prevLayout.layoutMode === layout.layoutMode && (preserveViewport
                    || (Math.abs(layout.width - prevLayout.width) < 40 && Math.abs(layout.height - prevLayout.height) < 40))) {
                initialState = prevState
            }
        }

        canvasHost.innerHTML = renderSkillTreeSvg(layout, {
            selectedName: addingNode ? null : selectedNode,
            ancestors: addingNode ? ancestorSetOf(projected.nodes, '__new_preview__') : ancestorSetOf(projected.nodes, selectedNode),
            query: q,
            simPathSet: pathSet,
            simHitName: hitName,
            simCtxSet: ctxSet,
            simHalted: Boolean(simResult?.halted),
            changedNodes,
        })
        viewport = wireSkillTreeViewport(stageEl || canvasHost, layout, {
            initialState,
            onSelect: (name) => {
                addingNode = false
                selectedNode = name
                treeDrawerOpen = true
                syncDrawer()
                drawExplorer()
                drawCanvas({ anchorName: name })
                drawInspector()
            },
            onFold: (name) => {
                if (canvasCollapsed.has(name)) canvasCollapsed.delete(name)
                else canvasCollapsed.add(name)
                syncFoldAllBtn()
                drawCanvas({ anchorName: name })
            },
            onBackgroundClick: () => {
                if (layoutMenuOpen) {
                    layoutMenuOpen = false
                    const pop = body.querySelector('[data-bt-layout-pop]')
                    const btn = body.querySelector('[data-bt-layout-toggle]')
                    if (pop) pop.hidden = true
                    if (btn) btn.setAttribute('aria-expanded', 'false')
                }
                if (treeDrawerOpen && !simOpen && !addingNode) {
                    treeDrawerOpen = false
                    syncDrawer()
                }
            },
        })
        syncFoldAllBtn()
    }

    const drawExplorer = () => {
        if (!exp) return
        const q = treeQuery.trim().toLowerCase()
        const pathSet = new Set(simResult?.lit_paths.flat())
        const hitName = simResult?.primary?.name
        const ctxSet = new Set(simResult?.contexts.map((node) => node.name))
        exp.innerHTML = treeNodes.length
            ? (renderTreeNodesHtml(treeNodes, 0, q, pathSet, hitName, ctxSet, curFocus === 'learned') || empty(tt('没有匹配的节点', 'No matching nodes'), ''))
            : empty(tt('行为树为空', 'No nodes'))
        if (addingNode && exp.querySelectorAll) {
            const parentName = newNodeDraft.under || (treeNodes[0] && treeNodes[0].name) || ''
            exp.querySelectorAll('.bt-row[data-bt-node]').forEach((row) => {
                row.classList.toggle('bt-new-parent', row.dataset.btNode === parentName)
            })
        }
    }

    const drawInspector = () => {
        const cur = selectedNode ? findNode(treeNodes, selectedNode) : null
        detail.innerHTML = inspectorHtml(cur, situations)
        const refreshNewPreview = () => {
            if (!addingNode) return
            const parentName = newNodeDraft.under || (treeNodes[0] && treeNodes[0].name) || 'root'
            if (parentName) treeExpanded.add(parentName)
            drawExplorer()
            drawCanvas({ anchorName: parentName })
        }
        const kindSel = detail.querySelector('[data-bt-kind]')
        if (kindSel) wireSelect(kindSel, {
            options: btKindOptions(),
            value: kindSel.dataset.value || 'leaf',
            onChange: (val) => { if (addingNode) { newNodeDraft.kind = val; refreshNewPreview() } },
        })
        const underSel = detail.querySelector('[data-bt-under]')
        if (underSel) wireSelect(underSel, {
            options: btUnderOptions(situations),
            value: underSel.dataset.value || '',
            onChange: (val) => { if (addingNode) { newNodeDraft.under = val; refreshNewPreview() } },
        })
        const doSel = detail.querySelector('[data-do-kind]'), argRow = detail.querySelector('[data-arg-row]')
        if (doSel) {
            wireSelect(doSel, {
                options: btDoOptions(!addingNode),
                value: doSel.dataset.value || (addingNode ? 'wake' : 'none'),
            })
        }
        if (doSel && argRow) doSel.onchange = () => {
            argRow.hidden = !['remind', 'stop_remind', 'skill', 'inject'].includes(doSel.value)
            if (addingNode) { newNodeDraft.do_kind = doSel.value; refreshNewPreview() }
        }
        const preset = detail.querySelector('[data-bt-preset]'), whenTa = detail.querySelector('textarea[name="when"]')
        if (preset) wireSelect(preset, { options: btPresetOptions(), value: preset.dataset.value || 'event' })
        if (preset && whenTa) preset.onchange = () => {
            const map = {
                event: '{"event": "*", "match": {"addressed": true}}',
                action: '{"action": "send_message"}',
                outcome: '{"outcome": ["failed", "unknown"]}',
                fact: '{"fact": "battery", "below": 20}',
            }
            whenTa.value = map[preset.value] || map.event
            if (preset.value === 'fact' && doSel) { doSel.value = 'none'; if (addingNode) newNodeDraft.do_kind = 'none' }
            if (preset.value === 'action' && doSel) { doSel.value = 'inject'; if (argRow) argRow.hidden = false; if (addingNode) newNodeDraft.do_kind = 'inject' }
            if (addingNode) refreshNewPreview()
        }
        const createForm = detail.querySelector('[data-bt-create]')
        if (createForm) createForm.oninput = (e) => {
            const el = e.target
            if (!el || !el.name) return
            if (el.name === 'name' || el.name === 'about' || el.name === 'do_arg') {
                newNodeDraft[el.name] = el.value
                refreshNewPreview()
            }
        }
        if (createForm) createForm.onsubmit = async (e) => {
            e.preventDefault()
            const fd = new FormData(createForm)
            let whenObj
            try { whenObj = JSON.parse(String(fd.get('when') || '{}')) } catch { return toast(tt('条件 JSON 格式有误', 'Invalid JSON condition'), { error: true }) }
            const under = String(fd.get('under') || '') || null
            const kind = String(fd.get('kind') || 'leaf')
            const doVal = kind === 'leaf' ? buildAnswer(String(fd.get('do_kind') || 'wake'), String(fd.get('do_arg') || '').trim()) : null
            const r = await post('/api/agent/tree', {
                identity: app.identity.id, action: 'add', all: true,
                name: String(fd.get('name') || '').trim(), about: String(fd.get('about') || '').trim(),
                kind, under, when: whenObj, do: doVal,
            })
            if (!r.ok) return said(r)
            addingNode = false; selectedNode = String(fd.get('name') || '').trim(); treeDrawerOpen = true
            if (under) treeExpanded.add(under)
            toast(tt('已添加节点', 'Node created'))
            renderTree(app, body)
        }
        const editForm = detail.querySelector('[data-bt-edit]')
        if (editForm) editForm.onsubmit = async (e) => {
            e.preventDefault()
            const name = editForm.dataset.btEdit
            const node = findNode(treeNodes, name)
            const fd = new FormData(editForm)
            const payload = { identity: app.identity.id, action: 'edit', all: true, name, about: String(fd.get('about') || '').trim() }
            if (node && node.invariant !== 'hard' && node.editable !== false) {
                try { payload.when = JSON.parse(String(fd.get('when') || '{}')) } catch { return toast(tt('条件 JSON 格式有误', 'Invalid JSON condition'), { error: true }) }
                payload.do = buildAnswer(String(fd.get('do_kind') || 'none'), String(fd.get('do_arg') || '').trim())
            }
            const r = await post('/api/agent/tree', payload)
            if (!r.ok) return said(r)
            toast(tt('已保存', 'Saved'))
            renderTree(app, body)
        }
    }

    const { sim_preset: preset, sim_event: eventIn, sim_place: placeIn, sim_addressed: addressedIn,
        sim_facts: factsIn, sim_run: run } = simForm.elements
    const simOpts = simPresetOptions()
    if (preset) wireSelect(preset, { options: simOpts, value: simDraft.preset })
    simForm.oninput = () => {
        factsIn.setCustomValidity('')
        simDraft = { preset: preset.value, event: eventIn.value, place: placeIn.value,
            addressed: addressedIn.checked, facts: factsIn.value }
    }
    preset.onchange = () => {
        const dyn = simOpts.find((o) => o.value === preset.value && o.probe)
        if (dyn && dyn.probe) {
            eventIn.value = dyn.probe.event || ''
            placeIn.value = dyn.probe.place || ''
            addressedIn.checked = Boolean(dyn.probe.addressed)
            factsIn.value = dyn.probe.facts ? JSON.stringify(dyn.probe.facts) : ''
            simForm.oninput()
            return
        }
        const sample = SIM_PRESETS[preset.value]
        if (!sample) return
        eventIn.value = sample.event
        placeIn.value = sample.place
        addressedIn.checked = sample.addressed
        simForm.oninput()
    }
    const runSimulatePayload = async ({ event = null, action_desc = null, facts = null } = {}) => {
        run.disabled = true
        const payload = { identity: app.identity.id, action: 'simulate', event, facts }
        if (action_desc) payload.action_desc = action_desc
        const r = await post('/api/agent/tree', payload)
        run.disabled = false
        if (!simForm.isConnected) return
        if (!r.ok) return said(r)
        simResult = r.data
        for (const path of simResult.lit_paths) {
            for (const ancestor of path.slice(0, -1)) treeExpanded.add(ancestor)
        }
        if (simResult.primary) {
            selectedNode = simResult.primary.name
            addingNode = false
            treeDrawerOpen = true
        }
        syncDrawer()
        drawExplorer()
        drawCanvas({ refit: true })
        exp?.querySelector('.sim-hit')?.scrollIntoView({ block: 'nearest' })
        drawInspector()
        simStrip.innerHTML = simResultHtml()
    }
    simForm.onsubmit = async (e) => {
        e.preventDefault()
        const kind = eventIn.value.trim()
        const event = kind ? { kind, place: placeIn.value.trim(), addressed: addressedIn.checked } : null
        const rawFacts = factsIn.value.trim()
        let facts = null
        if (rawFacts) {
            try { facts = JSON.parse(rawFacts) } catch { facts = null }
            if (!facts || typeof facts !== 'object' || Array.isArray(facts)) {
                factsIn.setCustomValidity(tt('需要 JSON 对象', 'Expected a JSON object'))
                factsIn.reportValidity()
                return
            }
        }
        const dyn = simOpts.find((o) => o.value === preset.value && o.probe)
        const action_desc = !event && dyn?.probe?.action_desc ? dyn.probe.action_desc : null
        await runSimulatePayload({ event, action_desc, facts })
    }

    const history = body.querySelector('#bt-history')
    const historyToggle = body.querySelector('[data-bt-history-toggle]')
    if (history && historyToggle) {
        const list = history.querySelector('[data-bt-history-list]')
        const more = history.querySelector('[data-bt-history-more]')
        const status = history.querySelector('[data-bt-history-status]')
        const detailStatus = history.querySelector('[data-bt-history-detail]')
        const diff = history.querySelector('[data-bt-history-diff]')
        let commits = []
        let request = 0
        let selection = 0
        let active = null
        const isCurrent = (id) => request === id && body.contains(history) && !history.hidden

        let historyHead = ''
        let historyBranch = ''
        let nextOffset = 0
        let loadingPage = false
        const loadHistoryPage = async (id, first = false) => {
            if (loadingPage || !isCurrent(id)) return
            loadingPage = true
            more.disabled = true
            status.textContent = tt('加载中…', 'Loading…')
            const result = await post('/api/agent/tree', {
                identity: app.identity.id, action: 'git_log', limit: 50, offset: nextOffset,
            })
            if (!isCurrent(id)) return
            loadingPage = false
            more.disabled = false
            if (!result.ok) {
                status.textContent = tt('历史加载失败', 'Could not load history')
                return
            }
            const { log, history_head: head, branch, total_commits: total } = result.data || {}
            if (!first && (head !== historyHead || branch !== historyBranch)) {
                status.textContent = tt('历史已变化，重新打开以刷新', 'History changed. Reopen to refresh.')
                more.hidden = true
                return
            }
            historyHead = head
            historyBranch = branch
            const page = historyCommits(log)
            const known = new Set(commits.map((commit) => commit.sha))
            const added = page.filter((commit) => !known.has(commit.sha))
            const start = commits.length
            commits.push(...added)
            nextOffset += Array.isArray(log) ? log.length : 0
            status.textContent = !commits.length ? tt('无提交', 'No commits')
                : tt(`${commits.length} / ${total || commits.length} 次提交`, `${commits.length} / ${total || commits.length} commits`)
            more.hidden = !added.length || nextOffset >= Number(total || 0)
            list.insertAdjacentHTML('beforeend', added.map((commit, index) => `<li><button type="button" data-bt-commit="${start + index}" aria-pressed="false">
                <span class="bt-history-message">${esc(commit.message || commit.sha.slice(0, 10))}</span>
                <span class="bt-history-meta mono">${esc(commit.sha.slice(0, 10))} · ${esc(commit.date)} · ${tt(`${commit.nodes.length} 个节点`, `${commit.nodes.length} ${commit.nodes.length === 1 ? 'node' : 'nodes'}`)}</span>
            </button></li>`).join(''))
        }
        more.onclick = () => loadHistoryPage(request)

        historyToggle.onclick = () => {
            const open = history.hidden
            const id = ++request
            history.hidden = !open
            historyToggle.setAttribute('aria-expanded', String(open))
            active = null
            if (changedNodes.size) {
                changedNodes = new Set()
                drawCanvas({ preserveViewport: true })
            }
            if (!open) return

            commits = []
            nextOffset = 0
            loadingPage = false
            more.hidden = true
            list.replaceChildren()
            diff.hidden = true
            diff.textContent = ''
            detailStatus.textContent = tt('选择提交', 'Select a commit')
            return loadHistoryPage(id, true)
        }

        list.onclick = async (event) => {
            const button = event.target.closest('[data-bt-commit]')
            const commit = button && commits[Number(button.dataset.btCommit)]
            if (!commit || active === button) return
            active?.setAttribute('aria-pressed', 'false')
            button.setAttribute('aria-pressed', 'true')
            active = button
            const id = request
            const selected = ++selection
            changedNodes = new Set(commit.nodes)
            drawCanvas({ refit: true })
            diff.hidden = true
            diff.textContent = ''
            detailStatus.textContent = tt('加载差异…', 'Loading diff…')
            const result = await post('/api/agent/tree', { identity: app.identity.id, action: 'git_diff', ref: commit.sha })
            if (!isCurrent(id) || selection !== selected) return
            if (!result.ok) {
                detailStatus.textContent = tt('差异加载失败，重新选择提交重试', 'Could not load diff. Select the commit to retry.')
                active?.setAttribute('aria-pressed', 'false')
                active = null
                changedNodes = new Set()
                drawCanvas({ preserveViewport: true })
                return
            }
            // Keep historic or deleted node names visible even if no live node remains to highlight.
            const names = commit.nodes.join(', ')
            detailStatus.textContent = names || tt('无节点变更', 'No node changes')
            diff.textContent = result.data?.diff || tt('无差异', 'No diff')
            diff.hidden = false
            diff.scrollTop = 0
            diff.scrollLeft = 0
        }
    }

    for (const button of body.querySelectorAll('[data-bt-export]')) {
        button.onclick = async () => {
            const svg = canvasHost.querySelector('.st-svg')
            if (button.disabled || !svg) return
            button.disabled = true
            try {
                const extension = button.dataset.btExport
                const snapshot = skillTreeSnapshot(svg, getComputedStyle(stageEl).backgroundColor)
                const blob = extension === 'png' ? await skillTreePng(snapshot) : snapshot.blob
                downloadBlob(blob, `skill-tree.${extension}`)
            } catch {
                toast(tt('导出技能树失败，请重试', 'Could not export Skill Tree. Try again.'), { error: true })
            } finally {
                button.disabled = false
            }
        }
    }

    const qIn = body.querySelector('[data-bt-q]')
    if (qIn) qIn.oninput = () => { treeQuery = qIn.value; drawExplorer(); drawCanvas() }
    const branchSel = body.querySelector('[data-bt-branch]')
    if (branchSel && gitBranches) {
        wireSelect(branchSel, {
            options: gitBranches.map((b) => ({ value: b, label: b })),
            value: curGitBranch,
        })
    }
    if (branchSel) branchSel.onchange = async () => {
        const ref = branchSel.value
        const r = await post('/api/agent/tree', { identity: app.identity.id, action: 'git_checkout', all: true, ref })
        if (!r.ok) { said(r); renderTree(app, body); return }
        toast(ref)
        renderTree(app, body)
    }

    if (exp) {
        exp.ondragstart = (e) => { const r = e.target.closest('[data-bt-node]'); if (r) { dragNode = r.dataset.btNode; e.dataTransfer.effectAllowed = 'move' } }
        exp.ondragover = (e) => { const r = e.target.closest('[data-bt-node]'); if (r && dragNode && r.dataset.btNode !== dragNode) { e.preventDefault(); $$('.bt-row.over', exp).forEach((x) => x.classList.remove('over')); r.classList.add('over') } }
        exp.ondragleave = (e) => { const r = e.target.closest('[data-bt-node]'); if (r) r.classList.remove('over') }
        exp.ondrop = async (e) => {
            e.preventDefault()
            $$('.bt-row.over', exp).forEach((x) => x.classList.remove('over'))
            const target = e.target.closest('[data-bt-node]')
            if (!target || !dragNode || target.dataset.btNode === dragNode) { dragNode = null; return }
            const targetName = target.dataset.btNode, moving = dragNode; dragNode = null
            const isFolder = target.dataset.btFolder === '1'
            const sib = siblingsOf(treeNodes, targetName)
            const bodyReq = isFolder
                ? { identity: app.identity.id, action: 'move', all: true, name: moving, under: targetName }
                : { identity: app.identity.id, action: 'move', all: true, name: moving, under: sib.parent, before: targetName }
            const r = await post('/api/agent/tree', bodyReq)
            if (!r.ok) return said(r)
            if (isFolder) treeExpanded.add(targetName)
            renderTree(app, body)
        }
    }

    body.onclick = async (e) => {
        const layoutToggle = e.target.closest('[data-bt-layout-toggle]')
        if (layoutToggle) {
            layoutMenuOpen = !layoutMenuOpen
            const pop = body.querySelector('[data-bt-layout-pop]')
            if (pop) pop.hidden = !layoutMenuOpen
            layoutToggle.setAttribute('aria-expanded', String(layoutMenuOpen))
            return
        }
        const layoutBtn = e.target.closest('[data-bt-layout]')
        if (layoutBtn) {
            const nextLayout = layoutBtn.dataset.btLayout
            if (TREE_LAYOUTS.includes(nextLayout)) {
                treeLayoutMode = nextLayout
                prefs.set('customizations.treeLayout', nextLayout)
                layoutMenuOpen = false
                const pop = body.querySelector('[data-bt-layout-pop]')
                const togBtn = body.querySelector('[data-bt-layout-toggle]')
                if (pop) {
                    pop.hidden = true
                    pop.querySelectorAll('[data-bt-layout]').forEach((b) => {
                        const on = b.dataset.btLayout === treeLayoutMode
                        b.classList.toggle('on', on)
                        b.setAttribute('aria-checked', String(on))
                    })
                }
                if (togBtn) togBtn.setAttribute('aria-expanded', 'false')
                drawCanvas({ refit: true })
            }
            return
        }
        const viewBtn = e.target.closest('[data-bt-view]')
        if (viewBtn) {
            layoutMenuOpen = false
            const next = viewBtn.dataset.btView === 'list' ? 'list' : 'canvas'
            if (next !== treeViewMode) {
                treeViewMode = next
                prefs.set('customizations.treeView', treeViewMode)
                await renderTree(app, body)
            }
            return
        }
        const focusBtn = e.target.closest('[data-bt-focus]')
        if (focusBtn) {
            const next = focusBtn.dataset.btFocus === 'learned' ? 'learned' : 'all'
            if (next !== curFocus) {
                curFocus = next
                treeFocusMode = next
                prefs.set('customizations.treeFocus', next)
                canvasExpandedCore = new Set()
                canvasCollapsed = defaultCollapsedSet(treeNodes, { focusMode: curFocus })
                body.querySelectorAll('[data-bt-focus]').forEach((b) => {
                    const on = b.dataset.btFocus === curFocus
                    b.classList.toggle('on', on)
                    b.setAttribute('aria-pressed', String(on))
                })
                drawExplorer()
                drawCanvas({ refit: true })
            }
            return
        }
        const foldBtn = e.target.closest('[data-bt-fold]')
        if (foldBtn) {
            const name = foldBtn.dataset.btFold
            if (canvasCollapsed.has(name)) canvasCollapsed.delete(name)
            else canvasCollapsed.add(name)
            drawCanvas({ anchorName: name })
            return
        }
        const coreBtn = e.target.closest('[data-bt-core-toggle]')
        if (coreBtn) {
            const name = coreBtn.dataset.btCoreToggle
            if (canvasExpandedCore.has(name)) canvasExpandedCore.delete(name)
            else canvasExpandedCore.add(name)
            drawCanvas({ anchorName: name })
            return
        }
        if (e.target.closest('[data-bt-fold-all]')) {
            if (canvasCollapsed.size > 0) {
                canvasCollapsed = new Set()
                drawCanvas({ anchorName: selectedNode || 'root' })
            } else {
                canvasCollapsed = defaultCollapsedSet(treeNodes, { focusMode: curFocus, budget: 0 })
                drawCanvas({ refit: true })
            }
            return
        }
        const testNodeBtn = e.target.closest('[data-bt-test-node]')
        if (testNodeBtn) {
            const target = findNode(treeNodes, testNodeBtn.dataset.btTestNode)
            if (!target) return
            const probe = deriveProbeFromWhen(target.when)
            simOpen = true
            sim.hidden = false
            simToggle.setAttribute('aria-pressed', 'true')
            eventIn.value = probe.event?.kind || ''
            placeIn.value = probe.event?.place || ''
            addressedIn.checked = Boolean(probe.event?.addressed)
            factsIn.value = probe.facts ? JSON.stringify(probe.facts) : ''
            simForm.oninput()
            syncDrawer()
            await runSimulatePayload(probe)
            return
        }
        if (e.target.closest('[data-bt-drawer-close]')) {
            const wasAdding = addingNode
            treeDrawerOpen = false
            addingNode = false
            syncDrawer()
            if (wasAdding) { drawExplorer(); drawCanvas() }
            return
        }
        if (e.target.closest('[data-bt-sim-toggle]')) {
            simOpen = !simOpen
            sim.hidden = !simOpen
            simToggle.setAttribute('aria-pressed', String(simOpen))
            syncDrawer()
            return
        }
        if (e.target.closest('[data-bt-sim-clear]')) {
            simResult = null
            simStrip.innerHTML = ''
            drawExplorer()
            drawCanvas()
            return
        }
        if (e.target.closest('[data-bt-new]')) {
            const defaultUnder = situations.some((s) => s.name === selectedNode) ? selectedNode : ''
            newNodeDraft = { name: '', about: '', kind: 'leaf', under: defaultUnder, do_kind: 'wake', do_arg: '' }
            addingNode = true
            treeDrawerOpen = true
            if (defaultUnder) treeExpanded.add(defaultUnder)
            syncDrawer()
            drawExplorer()
            drawCanvas({ anchorName: defaultUnder || 'root' })
            drawInspector()
            return
        }
        if (e.target.closest('[data-bt-cancel]')) { addingNode = false; syncDrawer(); drawExplorer(); drawCanvas(); drawInspector(); return }
        const tog = e.target.closest('[data-bt-toggle]')
        if (tog) {
            const name = tog.dataset.btToggle
            if (treeExpanded.has(name)) treeExpanded.delete(name); else treeExpanded.add(name)
            drawExplorer(); return
        }
        const sel = e.target.closest('[data-bt-sel]')
        if (sel) {
            addingNode = false
            selectedNode = sel.dataset.btSel
            treeDrawerOpen = true
            syncDrawer()
            drawExplorer()
            drawCanvas({ anchorName: selectedNode })
            drawInspector()
            return
        }
        const up = e.target.closest('[data-bt-up]')
        if (up) {
            const name = up.dataset.btUp, sib = siblingsOf(treeNodes, name)
            const r = await post('/api/agent/tree', { identity: app.identity.id, action: 'move', all: true, name, under: sib.parent, before: up.dataset.before })
            if (!r.ok) return said(r)
            renderTree(app, body); return
        }
        const down = e.target.closest('[data-bt-down]')
        if (down) {
            const name = down.dataset.btDown, sib = siblingsOf(treeNodes, name)
            const idx = sib.list.findIndex((x) => x.name === down.dataset.after)
            const afterNext = sib.list[idx + 1] ? sib.list[idx + 1].name : null
            const r = await post('/api/agent/tree', { identity: app.identity.id, action: 'move', all: true, name, under: sib.parent, before: afterNext })
            if (!r.ok) return said(r)
            renderTree(app, body); return
        }
        const en = e.target.closest('[data-bt-enable]')
        if (en) {
            const r = await post('/api/agent/tree', { identity: app.identity.id, action: en.dataset.on === '1' ? 'enable' : 'disable', all: true, name: en.dataset.btEnable })
            if (!r.ok) return said(r)
            renderTree(app, body); return
        }
        const del = e.target.closest('[data-bt-del]')
        if (del) {
            const name = del.dataset.btDel
            if (!(await confirm({ title: tt(`删除节点 ${name}？`, `Delete node ${name}?`), text: tt('该节点及其子节点将被移除。', 'This node and any child nodes will be removed.'), yes: tt('删除', 'Delete'), danger: true }))) return
            const r = await post('/api/agent/tree', { identity: app.identity.id, action: 'remove', all: true, name })
            if (!r.ok) return said(r)
            selectedNode = null; toast(tt('已删除', 'Deleted')); renderTree(app, body)
        }
    }
    drawExplorer()
    drawCanvas()
    drawInspector()
}

// ── 5. MCP & Connectors (real settings context) ──
async function renderConnectors(app, body) {
    const ctx = await makeSubCtx(app)
    body.innerHTML = `<div class="cu-page">${await connectors.drawPage(ctx)}</div>`
    connectors.wire(ctx, body)
    wireSettings(body, (name, v) => ctx.save(name, v), (name, told) => rulesDialog(ctx, name, told))
}

// ── 6. Packages (real settings context) ──
async function renderPackages(app, body) {
    const ctx = await makeSubCtx(app)
    body.innerHTML = `<div class="cu-page">${await packages.draw(ctx)}</div>`
    wireSettings(body, (name, v) => ctx.save(name, v), (name, told) => rulesDialog(ctx, name, told))
    if (packages.wire && !body.querySelector('.st-problem')) packages.wire(ctx, body)
}

export function actions(app) {
    connectors.actions(app)
    packages.actions(app)
    on('customizations-jump', async (n) => {
        const targetTab = (n && n.dataset && n.dataset.arg) || 'skills'
        const targetId = (n && n.dataset && n.dataset.identity) || ''
        const opts = {}
        if (n && n.dataset && n.dataset.rule) opts.rule = n.dataset.rule
        if (n && n.dataset && n.dataset.skill) opts.skill = n.dataset.skill
        if (targetId && app.identity && targetId !== app.identity.id) {
            const row = (app.identities || []).find((i) => i.id === targetId)
            if (row && row.moved) return
            if (app.switchIdentity) await app.switchIdentity(targetId)
        }
        if (app.openCustomizations) return app.openCustomizations(targetTab, opts)
    })
}
