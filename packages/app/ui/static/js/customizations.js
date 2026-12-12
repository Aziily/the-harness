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
let canvasCollapsed = null // Set<string> of collapsed composite node names on canvas
let canvasExpandedCore = new Set() // Set<string> of planes with core nodes locally revealed in Learned mode
let treeDrawerOpen = false
let addingNode = false
let dragNode = null
let editorDirty = false
let simOpen = false
let simResult = null
let simDraft = { preset: 'owner', event: 'owner.message', place: 'main', addressed: true, facts: '' }
let treeOpMode = '' // '' | 'share' | 'import' | 'compress'
let treeOpIdentity = ''
let impactAnimTimer = null
const prefersReducedMotion = () => (typeof window !== 'undefined' && typeof window.matchMedia === 'function' && window.matchMedia('(prefers-reduced-motion: reduce)').matches)
let shareState = {
    scope: '__all__',
    includeSkills: true,
    bundle: null,
    shareId: '',
    statusText: '',
    loading: false,
    error: '',
    phase: 'scope',
}
let importState = {
    sourceMode: 'identity', // 'identity' | 'share_id' | 'branch' | 'bundle'
    sourceIdentity: '',
    sourceBranch: '',
    shareId: '',
    publishedIds: [],
    bundleText: '',
    defaultStrategy: 'skip',
    enableImported: false,
    nodeStrategies: {},
    skillStrategies: {},
    preview: null,
    loading: false,
    error: '',
    phase: 'after',
}
let compressState = {
    data: null,
    selectedRoot: '',
    preview: null,
    loading: false,
    error: '',
    phase: 'before',
}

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

function inspectorHtml(node, situations) {
    if (addingNode) {
        const kindOpts = btKindOptions()
        const underOpts = btUnderOptions(situations)
        const curUnder = underOpts.find((o) => o.value === selectedNode) || underOpts[0]
        const presetOpts = btPresetOptions()
        const doOpts = btDoOptions(false)
        return `<form class="bt-form" data-bt-create>
            <div class="cu-ins-head"><h3>${tt('新建行为树节点', 'New behavior tree node')}</h3><button type="button" class="b quiet" data-bt-cancel>${tt('取消', 'Cancel')}</button></div>
            <label><span>${tt('名称 (ID)', 'Name (ID)')}</span><input class="field" name="name" required placeholder="low_battery_stop" spellcheck="false"></label>
            <label><span>${tt('说明', 'Label')}</span><input class="field" name="about" placeholder="${tt('电量低 → 停止当前任务', 'Low battery -> stop current task')}"></label>
            <label><span>${tt('节点类型', 'Node kind')}</span>${selectTriggerHtml({ cls: 'field', inputName: 'kind', value: kindOpts[0].value, label: kindOpts[0].label, attrs: 'data-bt-kind' })}</label>
            <label><span>${tt('所属目录', 'Parent folder')}</span>${selectTriggerHtml({ cls: 'field', inputName: 'under', value: curUnder.value, label: curUnder.label, attrs: 'data-bt-under' })}</label>
            <label><span>${tt('条件模板', 'Preset')}</span>${selectTriggerHtml({ cls: 'field', value: presetOpts[0].value, label: presetOpts[0].label, attrs: 'data-bt-preset' })}</label>
            <label><span>${tt('条件 (When)', 'Condition (When)')}</span><textarea class="field mono" name="when" rows="3" spellcheck="false">{"event": "*", "match": {"addressed": true}}</textarea></label>
            <label><span>${tt('动作 (Do)', 'Action (Do)')}</span>${selectTriggerHtml({ cls: 'field', inputName: 'do_kind', value: doOpts[0].value, label: doOpts[0].label, attrs: 'data-do-kind' })}</label>
            <label data-arg-row hidden><span>${tt('参数', 'Argument')}</span><input class="field" name="do_arg" placeholder=""></label>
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
    const compressedCount = Number(node.origin?.compressed_count || 0)
    const canCompressNode = !isHard && node.name !== 'root' && Array.isArray(node.children) && node.children.length > 0
    return `<form class="bt-form" data-bt-edit="${esc(node.name)}">
        <div class="cu-ins-head">
            <div><h3>${esc(dispTitle)}</h3><p class="cu-sub">${esc(node.name)} · ${kindLabel} · ${isHard ? tt('硬不变式', 'Hard invariant') : tt('可变节点', 'Soft')}${originMeta ? ' · ' + esc(originMeta) : ''}</p></div>
            <div class="cu-ins-acts">
                ${mark(e.text, e.cls)}
                <span class="fv">${statsText}</span>
                ${node.name === 'root' ? '' : `<button type="button" class="b quiet" data-bt-test-node="${esc(node.name)}" title="${esc(tt('按该节点条件运行推演', 'Simulate with this node condition'))}">${tt('测试', 'Test')}</button>`}
                ${compressedCount > 0 ? `<button type="button" class="b quiet" data-bt-decompress-node="${esc(node.name)}">${tt('解压还原', 'Decompress')}</button>` : ''}
                ${canCompressNode ? `<button type="button" class="b quiet" data-bt-compress-node="${esc(node.name)}">${tt('压缩', 'Compress')}</button>` : ''}
                ${!isHard && node.name !== 'root' ? `<button type="button" class="b quiet" data-bt-share-node="${esc(node.name)}">${tt('分享', 'Share')}</button>` : ''}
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

function downloadJsonFile(filename, obj) {
    const blob = new Blob([JSON.stringify(obj, null, 2) + '\n'], { type: 'application/json' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = filename
    document.body.appendChild(a)
    a.click()
    a.remove()
    setTimeout(() => URL.revokeObjectURL(url), 1000)
}

const IMPORT_STRATEGY_OPTIONS = () => [
    { value: 'skip', label: tt('保留本地', 'Keep ours') },
    { value: 'theirs', label: tt('采用传入', 'Take theirs') },
    { value: 'rename', label: tt('重命名共存', 'Rename both') },
]

function importBadgeHtml(status, strategy) {
    if (status === 'add') return `<span class="bt-op-badge add">+ ${tt('新增', 'Add')}</span>`
    if (status === 'conflict') {
        const s = strategy === 'theirs' ? tt('覆盖', 'theirs') : strategy === 'rename' ? tt('重命名', 'rename') : tt('保留', 'ours')
        return `<span class="bt-op-badge conflict">~ ${tt('冲突', 'Diff')} · ${s}</span>`
    }
    if (status === 'protected') return `<span class="bt-op-badge protected">⊘ ${tt('锁定', 'Locked')}</span>`
    return `<span class="bt-op-badge same">${tt('一致', 'Same')}</span>`
}

function renderSharePanelHtml(app, curNode) {
    const canSubtree = !!(curNode && curNode.name && curNode.name !== 'root' && curNode.invariant !== 'hard')
    const scopeOpts = [
        { value: '__all__', label: tt('全部自定义技能树', 'All custom skill tree') },
        ...(canSubtree ? [{ value: curNode.name, label: `${tt('当前子树', 'Subtree')} · ${displayNodeLabel(curNode, 2)}` }] : []),
    ]
    const curOpt = scopeOpts.find((o) => o.value === shareState.scope) || scopeOpts[0]
    const b = shareState.bundle
    const nodes = (b && b.nodes) || []
    const skills = (b && b.skills) || []
    const scrubbed = (b && b.scrubbed) || {}
    const hardCount = (scrubbed.hard_invariants_excluded || []).length

    let bodyHtml = ''
    if (shareState.loading) bodyHtml = `<div class="bt-op-status">${loading()}</div>`
    else if (shareState.error) bodyHtml = `<div class="bt-op-status c-failed">✕ ${esc(shareState.error)}</div>`
    else if (b) {
        bodyHtml = `<div class="bt-op-summary">
                <span class="bt-op-badge add">${tt(`${nodes.length} 节点`, `${nodes.length} nodes`)}</span>
                <span class="bt-op-badge skill">${tt(`${skills.length} 技能`, `${skills.length} skills`)}</span>
                <span class="bt-op-badge same">${tt(`排除 ${hardCount} 硬不变式`, `${hardCount} hard excluded`)}</span>
            </div>
            ${shareState.shareId ? `<div class="bt-op-id-bar">
                <code class="mono">${esc(shareState.shareId)}</code>
                <button type="button" class="b quiet" data-sh-copy>${icon('copy', 12)}${tt('复制', 'Copy')}</button>
            </div>` : ''}
            ${shareState.statusText ? `<div class="fv mono">${esc(shareState.statusText)}</div>` : ''}
            ${nodes.length ? `<div class="bt-op-chips">${nodes.map((n) => `<button type="button" class="bt-op-chip" data-bt-sel="${esc(n.name)}">${esc(n.name)}</button>`).join('')}</div>` : `<div class="bt-op-empty">${tt('无可导出节点', 'No exportable nodes')}</div>`}
            ${skills.length ? `<div class="cu-sec">${tt('关联技能', 'Skills')} (${skills.length})</div><div class="bt-op-chips">${skills.map((s) => `<span class="bt-op-chip skill">${icon('bolt', 11)}${esc(s.name)}</span>`).join('')}</div>` : ''}`
    }

    const canExport = !!(b && !shareState.loading)
    const canPub = !!(b && !shareState.loading && (nodes.length > 0 || skills.length > 0))
    return `<div class="bt-op-panel" data-bt-op-panel="share">
        <div class="bt-op-head">
            <div>
                <h3>${icon('share', 14)} ${tt('分享技能树', 'Share Skill Tree')}</h3>
                <p class="cu-sub">${esc(app.identity.name || app.identity.id)}</p>
            </div>
            <button type="button" class="b quiet" data-bt-op-close>${tt('关闭', 'Close')}</button>
        </div>
        <div class="bt-op-scroll">
            <div class="bt-op-fields">
                <label><span>${tt('范围', 'Scope')}</span>${selectTriggerHtml({ cls: 'field', value: curOpt.value, label: curOpt.label, attrs: 'data-sh-scope' })}</label>
                <label class="bt-sim-check"><input type="checkbox" data-sh-skills${shareState.includeSkills ? ' checked' : ''}><span>${tt('包含关联技能', 'Include linked skills')}</span></label>
            </div>
            ${bodyHtml}
        </div>
        <div class="bt-op-foot">
            <button type="button" class="b quiet" data-sh-dl${canExport ? '' : ' disabled'}>${icon('download', 12)}${tt('导出 .pack', 'Export .pack')}</button>
            <button type="button" class="b pri" data-sh-pub${canPub ? '' : ' disabled'}>${icon('share', 12)}${tt('获取共享 ID', 'Get Share ID')}</button>
        </div>
    </div>`
}

function renderImportPanelHtml(app, { gitBranches, curGitBranch }) {
    const otherIdentities = (app.identities || []).filter((i) => i.id !== app.identity.id && !i.moved)
    const otherBranches = (gitBranches || []).filter((b) => b !== curGitBranch)
    if (importState.sourceMode === 'identity' && !otherIdentities.length) {
        importState.sourceMode = 'share_id'
    }
    if (!importState.sourceIdentity && otherIdentities.length) importState.sourceIdentity = otherIdentities[0].id
    if (!importState.sourceBranch && otherBranches.length) importState.sourceBranch = otherBranches[0]

    const stratOpts = IMPORT_STRATEGY_OPTIONS()
    const curStrat = stratOpts.find((o) => o.value === importState.defaultStrategy) || stratOpts[0]

    let sourceHtml = ''
    if (importState.sourceMode === 'identity') {
        const curId = otherIdentities.find((i) => i.id === importState.sourceIdentity) || otherIdentities[0]
        sourceHtml = otherIdentities.length
            ? `<label><span>${tt('来源身份', 'Source identity')}</span>${selectTriggerHtml({ cls: 'field', value: curId.id, label: curId.name || curId.id, attrs: 'data-imp-src-id' })}</label>`
            : `<div class="bt-op-empty">${tt('无其他本地身份', 'No other identities')}</div>`
    } else if (importState.sourceMode === 'share_id') {
        const pubList = Array.isArray(importState.publishedIds) ? importState.publishedIds : []
        sourceHtml = `<div class="bt-op-id-in">
            <input class="field mono" data-imp-share-id value="${esc(importState.shareId)}" spellcheck="false" placeholder="${esc(tt('粘贴共享 ID（如 research-ops-500d81）', 'Paste Share ID'))}">
            <button type="button" class="b" data-imp-load>${tt('读取', 'Load')}</button>
        </div>
        ${pubList.length ? `<div class="bt-op-chips">${pubList.slice(0, 6).map((item) => `<button type="button" class="bt-op-chip${importState.shareId === item.share_id ? ' on' : ''}" data-imp-pick-id="${esc(item.share_id)}">${esc(item.share_id)}</button>`).join('')}</div>` : ''}`
    } else if (importState.sourceMode === 'branch') {
        const curBr = otherBranches.includes(importState.sourceBranch) ? importState.sourceBranch : (otherBranches[0] || '')
        sourceHtml = otherBranches.length
            ? `<label><span>${tt('来源分支', 'Source branch')}</span>${selectTriggerHtml({ cls: 'field', value: curBr, label: curBr, attrs: 'data-imp-src-br' })}</label>`
            : `<div class="bt-op-empty">${tt('无其他 Git 分支', 'No other branches')}</div>`
    } else {
        sourceHtml = `<div class="bt-op-id-in">
            <input type="file" accept=".json,.skilltree.json,application/json" data-imp-file>
            <button type="button" class="b quiet" data-imp-load>${tt('读取', 'Load')}</button>
        </div>
        <textarea class="field mono" rows="3" data-imp-json spellcheck="false" placeholder='${esc('{"format":"harness.skill_tree.v1","nodes":[...]}')}' >${esc(importState.bundleText)}</textarea>`
    }

    const pv = importState.preview
    const sum = pv && pv.summary ? pv.summary : null
    const canApply = !!(pv && sum && sum.total_changes > 0 && !importState.loading)

    let bodyHtml = ''
    if (importState.loading) bodyHtml = `<div class="bt-op-status">${loading()}</div>`
    else if (importState.error) bodyHtml = `<div class="bt-op-status c-failed">✕ ${esc(importState.error)}</div>`
    else if (pv) {
        const nodesList = pv.nodes || []
        const skillsList = pv.skills || []
        const stratBtns = (kind, item) => {
            if (item.status !== 'conflict') return ''
            return `<div class="bt-op-res">${[['skip', tt('保留', 'Ours')], ['theirs', tt('覆盖', 'Theirs')], ['rename', tt('重命名', 'Rename')]].map(([v, l]) =>
                `<button type="button" class="cu-scope-pill${item.strategy === v ? ' on' : ''}" data-imp-item-strat="${v}" data-imp-kind="${kind}" data-imp-name="${esc(item.name)}">${esc(l)}</button>`
            ).join('')}</div>`
        }
        bodyHtml = `<div class="bt-op-summary">
                <span class="bt-op-badge add">+${sum.nodes_add} ${tt('节点', 'nodes')}</span>
                <span class="bt-op-badge conflict">~${sum.nodes_conflict} ${tt('冲突', 'conflicts')}</span>
                ${sum.nodes_protected ? `<span class="bt-op-badge protected">⊘${sum.nodes_protected}</span>` : ''}
                <span class="bt-op-badge skill">⚡ +${sum.skills_add}</span>
            </div>
            ${nodesList.length ? `<div class="cu-sec">${tt('节点变更', 'Nodes')} (${nodesList.length})</div>` + nodesList.map((n) => `<div class="bt-op-row ms-${esc(n.status)}" data-imp-row="${esc(n.final_name)}">
                <div class="bt-op-row-top"><b>${esc(n.final_name)}</b>${importBadgeHtml(n.status, n.strategy)}</div>
                ${stratBtns('node', n)}
                <div class="bt-op-meta mono">parent: ${esc(n.resolved_parent || 'root')}${n.diff_fields?.length ? ` · ${esc(n.diff_fields.join(', '))}` : ''}</div>
            </div>`).join('') : ''}
            ${skillsList.length ? `<div class="cu-sec">${tt('关联技能', 'Skills')} (${skillsList.length})</div>` + skillsList.map((s) => `<div class="bt-op-row ms-${esc(s.status)}">
                <div class="bt-op-row-top"><b>${esc(s.final_name)}</b>${importBadgeHtml(s.status, s.strategy)}</div>
                ${stratBtns('skill', s)}
            </div>`).join('') : ''}`
    } else {
        bodyHtml = `<div class="bt-op-empty">${tt('选择来源以查看变动', 'Select a source')}</div>`
    }

    return `<div class="bt-op-panel" data-bt-op-panel="import">
        <div class="bt-op-head">
            <div>
                <h3>${icon('merge', 14)} ${tt('导入技能树', 'Import Skill Tree')}</h3>
                <p class="cu-sub">${esc(app.identity.name || app.identity.id)} · ${esc(curGitBranch || 'main')}</p>
            </div>
            <button type="button" class="b quiet" data-bt-op-close>${tt('关闭', 'Close')}</button>
        </div>
        <div class="bt-op-scroll">
            <div class="cu-scope-pills" role="tablist">
                ${[['identity', tt('身份', 'Identity')], ['share_id', tt('共享 ID', 'Share ID')], ['branch', tt('分支', 'Branch')], ['bundle', tt('文件', 'Pack')]].map(([m, l]) =>
                    `<button type="button" class="cu-scope-pill${importState.sourceMode === m ? ' on' : ''}" data-imp-mode="${m}">${esc(l)}</button>`
                ).join('')}
            </div>
            <div class="bt-op-fields">
                ${sourceHtml}
                <label><span>${tt('冲突策略', 'Conflict policy')}</span>${selectTriggerHtml({ cls: 'field', value: curStrat.value, label: curStrat.label, attrs: 'data-imp-strat' })}</label>
                <label class="bt-sim-check"><input type="checkbox" data-imp-disabled${importState.enableImported ? '' : ' checked'}><span>${tt('导入节点默认停用', 'Start imported disabled')}</span></label>
            </div>
            ${bodyHtml}
        </div>
        <div class="bt-op-foot">
            <button type="button" class="b quiet" data-bt-op-close>${tt('取消', 'Cancel')}</button>
            <button type="button" class="b pri" data-imp-apply${canApply ? '' : ' disabled'}>${icon('check', 12)}${tt('确认导入', 'Apply import')}</button>
        </div>
    </div>`
}

function renderCompressPanelHtml(app) {
    const data = compressState.data
    const candidates = (data && data.candidates) || []
    const compressed = (data && data.compressed) || []
    const pv = compressState.preview

    let detailHtml = ''
    if (compressState.loading) detailHtml = `<div class="bt-op-status">${loading()}</div>`
    else if (compressState.error) detailHtml = `<div class="bt-op-status c-failed">✕ ${esc(compressState.error)}</div>`
    else if (pv) {
        detailHtml = `<div class="bt-op-summary">
                <span class="bt-op-badge compress">${pv.before_count} → 1 ${tt('节点', 'node')}</span>
                <span class="bt-op-badge skill">⚡ ${esc(pv.skill_name)}</span>
            </div>
            <div class="bt-op-chips">${(pv.folded_nodes || []).map((n) => `<span class="bt-op-chip">${esc(n)}</span>`).join('')}</div>
            <details class="bt-op-fold"><summary>${tt('合成条件 (When)', 'Composed condition')}</summary><pre class="cu-code"><code>${esc(JSON.stringify(pv.composed_when, null, 2))}</code></pre></details>
            <details class="bt-op-fold"><summary>${tt('合成技能 (SKILL.md)', 'Synthesized skill')}</summary><pre class="cu-code"><code>${esc(pv.skill_md)}</code></pre></details>`
    }

    const candRows = candidates.length
        ? candidates.map((c) => `<button type="button" class="bt-op-row bt-cmp-pick${compressState.selectedRoot === c.root_node ? ' on' : ''}" data-cmp-pick="${esc(c.root_node)}">
            <div class="bt-op-row-top"><b>${esc(c.root_node)}</b><span class="bt-op-badge compress">${c.total_nodes}→1</span></div>
            <div class="bt-op-meta">${esc(c.about)}</div>
        </button>`).join('')
        : `<div class="bt-op-empty">${tt('无可压缩子树', 'No compressible subtrees')}</div>`

    const decompRows = compressed.length
        ? `<div class="cu-sec">${tt('已压缩节点', 'Compressed')} (${compressed.length})</div>`
            + compressed.map((c) => `<div class="bt-op-row">
                <div class="bt-op-row-top"><b>${esc(c.name)}</b><button type="button" class="b quiet" data-bt-decompress-node="${esc(c.name)}">${tt('解压还原', 'Decompress')}</button></div>
                <div class="bt-op-meta mono">${esc((c.original_nodes || []).join(' · '))}</div>
            </div>`).join('')
        : ''

    return `<div class="bt-op-panel" data-bt-op-panel="compress">
        <div class="bt-op-head">
            <div>
                <h3>${tt('子树压缩 (N → 1)', 'Subtree Compression')}</h3>
                <p class="cu-sub">${esc(app.identity.name || app.identity.id)} · ${candidates.length} ${tt('候选', 'candidates')} · ${compressed.length} ${tt('已压缩', 'compressed')}</p>
            </div>
            <button type="button" class="b quiet" data-bt-op-close>${tt('关闭', 'Close')}</button>
        </div>
        <div class="bt-op-scroll">
            <div class="cu-sec">${tt('可压缩子树', 'Compressible subtrees')} (${candidates.length})</div>
            ${candRows}
            ${detailHtml}
            ${decompRows}
        </div>
        <div class="bt-op-foot">
            <button type="button" class="b quiet" data-bt-op-close>${tt('取消', 'Cancel')}</button>
            <button type="button" class="b pri" data-cmp-apply${pv && !compressState.loading ? '' : ' disabled'}>${icon('check', 12)}${tt('确认压缩', 'Apply')}</button>
        </div>
    </div>`
}

function renderImpactBarHtml() {
    if (treeOpMode === 'compress' && compressState.preview && compressState.selectedRoot) {
        const pv = compressState.preview
        return `<span class="st-imp-dot compress"></span>
            <span class="st-imp-text">${tt(`压缩 · ${pv.before_count}→1`, `Compress · ${pv.before_count}→1`)} <small class="mono">${esc(pv.skill_name || '')}</small></span>
            <button type="button" class="b quiet" data-bt-op-close>${tt('取消', 'Cancel')}</button>
            <button type="button" class="b pri" data-cmp-apply>${icon('check', 11)}${tt('确认压缩', 'Apply')}</button>`
    }
    if (treeOpMode === 'import' && importState.preview && importState.preview.summary) {
        const s = importState.preview.summary
        const canApply = Number(s.total_changes || 0) > 0
        return `<span class="st-imp-dot import"></span>
            <span class="st-imp-text">${tt('导入', 'Import')} <span class="bt-op-badge add">+${s.nodes_add || 0}</span>${s.nodes_conflict ? ` <span class="bt-op-badge conflict">~${s.nodes_conflict}</span>` : ''}</span>
            <button type="button" class="b quiet" data-bt-op-close>${tt('取消', 'Cancel')}</button>
            <button type="button" class="b pri" data-imp-apply${canApply ? '' : ' disabled'}>${icon('check', 11)}${tt('确认导入', 'Import')}</button>`
    }
    if (treeOpMode === 'share' && shareState.bundle) {
        const cnt = (shareState.bundle.nodes || []).length
        return `<span class="st-imp-dot share"></span>
            <span class="st-imp-text">${tt(`分享范围 · ${cnt} 节点`, `Share · ${cnt} nodes`)}</span>
            <button type="button" class="b quiet" data-bt-op-close>${tt('关闭', 'Close')}</button>`
    }
    return ''
}

async function renderTree(app, body) {
    if (treeOpIdentity && app.identity && app.identity.id !== treeOpIdentity) {
        if (impactAnimTimer) { clearInterval(impactAnimTimer); impactAnimTimer = null }
        treeOpMode = ''
        shareState.bundle = null
        shareState.shareId = ''
        shareState.statusText = ''
        importState.preview = null
        importState.error = ''
        importState.nodeStrategies = {}
        importState.skillStrategies = {}
        compressState.data = null
        compressState.preview = null
        compressState.selectedRoot = ''
        compressState.error = ''
        canvasCollapsed = null
    }
    treeOpIdentity = (app.identity && app.identity.id) || ''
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
                <button type="button" class="b${treeOpMode === 'share' ? ' pri' : ' quiet'}" data-bt-share aria-pressed="${treeOpMode === 'share'}">${icon('share', 12)}${tt('分享', 'Share')}</button>
                <button type="button" class="b${treeOpMode === 'import' ? ' pri' : ' quiet'}" data-bt-import aria-pressed="${treeOpMode === 'import'}">${icon('merge', 12)}${tt('导入', 'Import')}</button>
                <button type="button" class="b${treeOpMode === 'compress' ? ' pri' : ' quiet'}" data-bt-compress aria-pressed="${treeOpMode === 'compress'}">${tt('压缩', 'Compress')}</button>
                <button type="button" class="b" data-bt-new>${icon('plus', 13)}${tt('新建', 'New')}</button>
                <button type="button" class="b" data-bt-sim-toggle aria-pressed="${simOpen}">${tt('仿真', 'Simulate')}</button>
            </div>
        </div>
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
                <div class="st-impact-bar" data-bt-impact-bar hidden></div>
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
            <div class="cu-right bt-detail-pane${!treeDrawerOpen && !addingNode && !simOpen && !treeOpMode ? ' collapsed' : ''}" data-bt-drawer>
                <div class="bt-drawer-bar"><span class="bt-drawer-title" data-bt-drawer-title>${tt('节点详情', 'Inspector')}</span><button type="button" class="pa" data-bt-drawer-close aria-label="${esc(tt('收起', 'Close'))}">${icon('close', 13)}</button></div>
                <div data-bt-sim${simOpen ? '' : ' hidden'}>${simFormHtml()}</div>
                <div data-bt-detail></div>
            </div>
        </div>
    </div>`

    const exp = body.querySelector('[data-bt-root]')
    const canvasHost = body.querySelector('[data-bt-canvas]')
    const impactBar = body.querySelector('[data-bt-impact-bar]')
    const stageEl = body.querySelector('.bt-stage')
    const drawerEl = body.querySelector('[data-bt-drawer]')
    const drawerTitle = body.querySelector('[data-bt-drawer-title]')
    const detail = body.querySelector('[data-bt-detail]')
    const sim = body.querySelector('[data-bt-sim]')
    const simToggle = body.querySelector('[data-bt-sim-toggle]')
    const simForm = sim.querySelector('[data-bt-sim-form]')
    const simStrip = sim.querySelector('[data-bt-sim-result]')
    const foldAllBtn = body.querySelector('[data-bt-fold-all]')
    let curFocus = effectiveFocus
    let layout = null
    let viewport = null

    const stopImpactAnim = () => {
        if (impactAnimTimer) { clearInterval(impactAnimTimer); impactAnimTimer = null }
    }

    const syncOpButtons = () => {
        for (const [sel, mode] of [['[data-bt-share]', 'share'], ['[data-bt-import]', 'import'], ['[data-bt-compress]', 'compress']]) {
            body.querySelectorAll(sel).forEach((b) => {
                const on = treeOpMode === mode
                b.setAttribute('aria-pressed', String(on))
                b.classList.toggle('pri', on)
                b.classList.toggle('quiet', !on)
            })
        }
        if (drawerTitle) {
            drawerTitle.textContent = treeOpMode === 'share'
                ? tt('分享技能树', 'Share')
                : treeOpMode === 'import'
                    ? tt('导入技能树', 'Import')
                    : treeOpMode === 'compress'
                        ? tt('子树压缩', 'Compress')
                        : tt('节点详情', 'Inspector')
        }
    }

    const syncDrawer = () => {
        syncOpButtons()
        if (!drawerEl) return
        const show = treeDrawerOpen || addingNode || simOpen || Boolean(treeOpMode)
        drawerEl.classList.toggle('collapsed', !show)
    }

    const syncFoldAllBtn = () => {
        if (!foldAllBtn) return
        const hasFolded = canvasCollapsed.size > 0
        foldAllBtn.textContent = hasFolded ? tt('展开', 'Expand') : tt('收拢', 'Fold')
    }

    const syncImpactBar = () => {
        if (!impactBar) return
        const html = renderImpactBarHtml()
        impactBar.innerHTML = html
        impactBar.hidden = !html
    }

    const syncImpactAnim = () => {
        stopImpactAnim()
        if (prefersReducedMotion() || !treeOpMode) return
        const hasData = (treeOpMode === 'compress' && compressState.preview)
            || (treeOpMode === 'import' && importState.preview)
            || (treeOpMode === 'share' && shareState.bundle)
        if (!hasData) return
        impactAnimTimer = setInterval(() => {
            if (!body.isConnected || !treeOpMode) { stopImpactAnim(); return }
            let nextPhase = ''
            if (treeOpMode === 'compress' && compressState.preview) {
                compressState.phase = compressState.phase === 'before' ? 'after' : 'before'
                nextPhase = compressState.phase
            } else if (treeOpMode === 'import' && importState.preview) {
                importState.phase = importState.phase === 'after' ? 'before' : 'after'
                nextPhase = importState.phase
            } else if (treeOpMode === 'share' && shareState.bundle) {
                shareState.phase = shareState.phase === 'scope' ? 'all' : 'scope'
                nextPhase = shareState.phase
            } else {
                stopImpactAnim()
                return
            }
            const svg = canvasHost && canvasHost.querySelector('.st-svg')
            if (svg) svg.dataset.stPhase = nextPhase
            if (exp) exp.dataset.stPhase = nextPhase
        }, 2000)
        if (impactAnimTimer && typeof impactAnimTimer.unref === 'function') impactAnimTimer.unref()
    }

    const closeOpMode = () => {
        stopImpactAnim()
        treeOpMode = ''
        syncDrawer()
        syncImpactBar()
        drawExplorer()
        drawCanvas()
        drawInspector()
    }

    const collectMergeForcedNames = (nodes, out) => {
        for (const n of nodes || []) {
            if (n.merge_status && n.merge_status !== 'existing') out.add(n.name)
            if (n.children) collectMergeForcedNames(n.children, out)
        }
    }

    const drawCanvas = ({ refit = false, anchorName = null } = {}) => {
        syncImpactBar()
        if (!canvasHost) return
        if (!treeNodes.length) {
            canvasHost.innerHTML = empty(tt('行为树为空', 'No nodes'))
            return
        }
        const q = treeQuery.trim().toLowerCase()
        const pathSet = new Set(simResult?.lit_paths.flat())
        const hitName = simResult?.primary?.name || null
        const ctxSet = new Set(simResult?.contexts.map((node) => node.name))
        const forceVisible = new Set([...pathSet, ...ctxSet])
        if (hitName) forceVisible.add(hitName)

        let sourceNodes = treeNodes
        let impact = null
        let activeCollapsed = canvasCollapsed
        if (treeOpMode === 'import' && importState.preview && Array.isArray(importState.preview.preview_tree)) {
            sourceNodes = importState.preview.preview_tree
            collectMergeForcedNames(sourceNodes, forceVisible)
            impact = { mode: 'import', phase: importState.phase }
            activeCollapsed = new Set()
        } else if (treeOpMode === 'compress' && compressState.preview && compressState.selectedRoot) {
            const folded = compressState.preview.folded_nodes || []
            for (const fn of folded) forceVisible.add(fn)
            impact = {
                mode: 'compress',
                phase: compressState.phase,
                foldRoot: compressState.selectedRoot,
                foldSet: new Set(folded),
                beforeCount: compressState.preview.before_count,
            }
            activeCollapsed = new Set([...canvasCollapsed].filter((k) => !folded.includes(k)))
        } else if (treeOpMode === 'share' && shareState.bundle) {
            const sharedNames = (shareState.bundle.nodes || []).map((n) => n.name)
            for (const sn of sharedNames) forceVisible.add(sn)
            impact = {
                mode: 'share',
                phase: shareState.phase,
                shareSet: new Set(sharedNames),
            }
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
            } else if (prevLayout.layoutMode === layout.layoutMode && Math.abs(layout.width - prevLayout.width) < 40 && Math.abs(layout.height - prevLayout.height) < 40) {
                initialState = prevState
            }
        }

        canvasHost.innerHTML = renderSkillTreeSvg(layout, {
            selectedName: addingNode ? null : selectedNode,
            ancestors: addingNode ? new Set() : ancestorSetOf(projected.nodes, selectedNode),
            query: q,
            simPathSet: pathSet,
            simHitName: hitName,
            simCtxSet: ctxSet,
            simHalted: Boolean(simResult?.halted),
            impact,
        })
        viewport = wireSkillTreeViewport(stageEl || canvasHost, layout, {
            initialState,
            onSelect: (name) => {
                addingNode = false
                selectedNode = name
                if (treeOpMode === 'compress') {
                    const cands = (compressState.data && compressState.data.candidates) || []
                    if (cands.some((c) => c.root_node === name) && name !== compressState.selectedRoot) {
                        runCompressPreview(name)
                        return
                    }
                    drawCanvas({ anchorName: name })
                    return
                }
                if (treeOpMode === 'share') {
                    const picked = findNode(treeNodes, name)
                    if (picked && picked.name !== 'root' && picked.invariant !== 'hard') {
                        shareState.scope = name
                        runSharePreview()
                        return
                    }
                    drawCanvas({ anchorName: name })
                    return
                }
                if (treeOpMode === 'import') {
                    drawCanvas({ anchorName: name })
                    const row = detail && detail.querySelector(`[data-imp-row="${CSS.escape ? CSS.escape(name) : name}"]`)
                    if (row) {
                        detail.querySelectorAll('.bt-op-row.is-spot').forEach((el) => el.classList.remove('is-spot'))
                        row.classList.add('is-spot')
                        if (row.scrollIntoView) row.scrollIntoView({ behavior: 'smooth', block: 'nearest' })
                    }
                    return
                }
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
                if (treeOpMode) {
                    closeOpMode()
                    return
                }
                if (treeDrawerOpen && !simOpen && !addingNode) {
                    treeDrawerOpen = false
                    syncDrawer()
                }
            },
        })
        syncFoldAllBtn()
        syncImpactAnim()
    }

    const drawExplorer = () => {
        if (!exp) return
        const q = treeQuery.trim().toLowerCase()
        const pathSet = new Set(simResult?.lit_paths.flat())
        const hitName = simResult?.primary?.name
        const ctxSet = new Set(simResult?.contexts.map((node) => node.name))
        const source = (treeOpMode === 'import' && importState.preview && Array.isArray(importState.preview.preview_tree))
            ? importState.preview.preview_tree
            : treeNodes
        exp.innerHTML = source.length
            ? (renderTreeNodesHtml(source, 0, q, pathSet, hitName, ctxSet, curFocus === 'learned') || empty(tt('没有匹配的节点', 'No matching nodes'), ''))
            : empty(tt('行为树为空', 'No nodes'))
        if (treeOpMode) {
            exp.dataset.stImpact = treeOpMode
            exp.dataset.stPhase = treeOpMode === 'compress' ? compressState.phase : treeOpMode === 'import' ? importState.phase : shareState.phase
            const shareSet = treeOpMode === 'share' ? new Set((shareState.bundle?.nodes || []).map((n) => n.name)) : null
            const foldSet = treeOpMode === 'compress' ? new Set(compressState.preview?.folded_nodes || []) : null
            const impMap = treeOpMode === 'import' ? new Map((importState.preview?.nodes || []).map((n) => [n.final_name, n.status])) : null
            exp.querySelectorAll('.bt-row[data-bt-node]').forEach((row) => {
                const nm = row.dataset.btNode
                if (shareSet) row.classList.add(shareSet.has(nm) ? 'bt-op-in' : 'bt-op-out')
                if (foldSet && compressState.selectedRoot) {
                    if (nm === compressState.selectedRoot) row.classList.add('bt-op-fold-target')
                    else if (foldSet.has(nm)) row.classList.add('bt-op-fold-child')
                }
                if (impMap) {
                    const st = impMap.get(nm)
                    if (st && st !== 'same') row.classList.add(`bt-op-${st}`)
                }
            })
        } else {
            delete exp.dataset.stImpact
            delete exp.dataset.stPhase
        }
    }

    const buildImportPayload = () => {
        const base = {
            identity: app.identity.id,
            default_strategy: importState.defaultStrategy,
            node_strategies: importState.nodeStrategies,
            skill_strategies: importState.skillStrategies,
            include_skills: true,
        }
        if (importState.sourceMode === 'identity') {
            if (!importState.sourceIdentity) return null
            return { ...base, source_identity: importState.sourceIdentity }
        }
        if (importState.sourceMode === 'share_id') {
            const sid = importState.shareId.trim()
            if (!sid) return null
            return { ...base, share_id: sid }
        }
        if (importState.sourceMode === 'branch') {
            if (!importState.sourceBranch) return null
            return { ...base, source_branch: importState.sourceBranch }
        }
        const raw = importState.bundleText.trim()
        if (!raw) return null
        return { ...base, bundle: JSON.parse(raw) }
    }

    const runSharePreview = async () => {
        shareState.loading = true
        shareState.error = ''
        shareState.shareId = ''
        shareState.statusText = ''
        drawInspector()
        const root_node = shareState.scope === '__all__' ? null : shareState.scope
        const r = await post('/api/agent/tree', {
            identity: app.identity.id,
            action: 'export_bundle',
            root_node,
            include_skills: shareState.includeSkills,
        })
        shareState.loading = false
        if (!r.ok) {
            shareState.bundle = null
            shareState.error = r.error || tt('导出失败', 'Export failed')
        } else {
            shareState.bundle = r.data
            shareState.error = ''
            shareState.phase = 'scope'
        }
        drawInspector()
        drawExplorer()
        drawCanvas()
    }

    const loadPublishedIds = async () => {
        const r = await post('/api/agent/tree', { identity: app.identity.id, action: 'list_share_ids' })
        if (r.ok && r.data && Array.isArray(r.data.items)) {
            importState.publishedIds = r.data.items
            if (treeOpMode === 'import' && importState.sourceMode === 'share_id') drawInspector()
        }
    }

    const runImportPreview = async () => {
        let payload
        try {
            payload = buildImportPayload()
        } catch {
            importState.preview = null
            importState.error = tt('JSON 格式有误', 'Invalid JSON')
            drawInspector()
            return
        }
        if (!payload) {
            importState.preview = null
            importState.error = ''
            drawInspector()
            drawExplorer()
            drawCanvas()
            return
        }
        importState.loading = true
        importState.error = ''
        drawInspector()
        const r = await post('/api/agent/tree', { ...payload, action: 'merge_preview' })
        importState.loading = false
        if (!r.ok) {
            importState.preview = null
            importState.error = r.error || tt('读取失败', 'Preview failed')
        } else {
            importState.preview = r.data
            importState.error = ''
            importState.phase = 'after'
        }
        drawInspector()
        drawExplorer()
        drawCanvas({ refit: true })
    }

    const runCompressPreview = async (rootName) => {
        compressState.selectedRoot = rootName || ''
        if (!rootName) {
            compressState.preview = null
            compressState.error = ''
            drawInspector()
            drawExplorer()
            drawCanvas()
            return
        }
        compressState.loading = true
        compressState.error = ''
        compressState.phase = 'before'
        drawInspector()
        const r = await post('/api/agent/tree', { identity: app.identity.id, action: 'compress_preview', root_node: rootName })
        compressState.loading = false
        if (!r.ok) {
            compressState.preview = null
            compressState.error = r.error || tt('压缩预览失败', 'Compression preview failed')
        } else {
            compressState.preview = r.data
            compressState.error = ''
            compressState.phase = 'before'
        }
        drawInspector()
        drawExplorer()
        drawCanvas({ anchorName: rootName })
    }

    const openCompressPanel = async (preferredRoot = '') => {
        stopImpactAnim()
        treeOpMode = 'compress'
        treeDrawerOpen = true
        compressState.loading = true
        compressState.error = ''
        compressState.preview = null
        syncDrawer()
        drawInspector()
        const r = await post('/api/agent/tree', { identity: app.identity.id, action: 'compress_candidates' })
        compressState.loading = false
        if (!r.ok) {
            compressState.error = r.error || tt('扫描失败', 'Scan failed')
            drawInspector()
            return
        }
        compressState.data = r.data
        const cands = (r.data && r.data.candidates) || []
        const pick = (preferredRoot && cands.some((c) => c.root_node === preferredRoot))
            ? preferredRoot
            : (cands[0] ? cands[0].root_node : '')
        if (pick) await runCompressPreview(pick)
        else { drawInspector(); drawExplorer(); drawCanvas() }
    }

    const drawInspector = () => {
        syncOpButtons()
        if (treeOpMode === 'share') {
            const cur = selectedNode ? findNode(treeNodes, selectedNode) : null
            detail.innerHTML = renderSharePanelHtml(app, cur)
            const canSubtree = !!(cur && cur.name && cur.name !== 'root' && cur.invariant !== 'hard')
            const scopeOpts = [
                { value: '__all__', label: tt('全部自定义技能树', 'All custom skill tree') },
                ...(canSubtree ? [{ value: cur.name, label: `${tt('当前子树', 'Subtree')} · ${displayNodeLabel(cur, 2)}` }] : []),
            ]
            const scopeSel = detail.querySelector('[data-sh-scope]')
            if (scopeSel) {
                wireSelect(scopeSel, {
                    options: scopeOpts,
                    value: scopeOpts.some((o) => o.value === shareState.scope) ? shareState.scope : '__all__',
                    onChange: (val) => { shareState.scope = val; runSharePreview() },
                })
            }
            const skCk = detail.querySelector('[data-sh-skills]')
            if (skCk) skCk.onchange = () => { shareState.includeSkills = skCk.checked; runSharePreview() }
            return
        }
        if (treeOpMode === 'import') {
            detail.innerHTML = renderImportPanelHtml(app, { gitBranches, curGitBranch })
            const otherIdentities = (app.identities || []).filter((i) => i.id !== app.identity.id && !i.moved)
            const otherBranches = (gitBranches || []).filter((b) => b !== curGitBranch)
            const srcIdSel = detail.querySelector('[data-imp-src-id]')
            if (srcIdSel && otherIdentities.length) {
                wireSelect(srcIdSel, {
                    options: otherIdentities.map((i) => ({ value: i.id, label: i.name || i.id })),
                    value: importState.sourceIdentity,
                    onChange: (val) => {
                        importState.sourceIdentity = val
                        importState.nodeStrategies = {}
                        importState.skillStrategies = {}
                        runImportPreview()
                    },
                })
            }
            const srcBrSel = detail.querySelector('[data-imp-src-br]')
            if (srcBrSel && otherBranches.length) {
                wireSelect(srcBrSel, {
                    options: otherBranches.map((b) => ({ value: b, label: b })),
                    value: importState.sourceBranch,
                    onChange: (val) => {
                        importState.sourceBranch = val
                        importState.nodeStrategies = {}
                        importState.skillStrategies = {}
                        runImportPreview()
                    },
                })
            }
            const stratSel = detail.querySelector('[data-imp-strat]')
            if (stratSel) {
                wireSelect(stratSel, {
                    options: IMPORT_STRATEGY_OPTIONS(),
                    value: importState.defaultStrategy,
                    onChange: (val) => { importState.defaultStrategy = val; runImportPreview() },
                })
            }
            const disCk = detail.querySelector('[data-imp-disabled]')
            if (disCk) disCk.onchange = () => { importState.enableImported = !disCk.checked }
            const sidIn = detail.querySelector('[data-imp-share-id]')
            if (sidIn) sidIn.oninput = () => { importState.shareId = sidIn.value }
            const jsonTa = detail.querySelector('[data-imp-json]')
            if (jsonTa) jsonTa.oninput = () => { importState.bundleText = jsonTa.value }
            const fileIn = detail.querySelector('[data-imp-file]')
            if (fileIn) fileIn.onchange = async () => {
                const f = fileIn.files && fileIn.files[0]
                if (!f) return
                importState.bundleText = await f.text()
                importState.nodeStrategies = {}
                importState.skillStrategies = {}
                runImportPreview()
            }
            return
        }
        if (treeOpMode === 'compress') {
            detail.innerHTML = renderCompressPanelHtml(app)
            return
        }
        const cur = selectedNode ? findNode(treeNodes, selectedNode) : null
        detail.innerHTML = inspectorHtml(cur, situations)
        const kindSel = detail.querySelector('[data-bt-kind]')
        if (kindSel) wireSelect(kindSel, { options: btKindOptions(), value: kindSel.dataset.value || 'leaf' })
        const underSel = detail.querySelector('[data-bt-under]')
        if (underSel) wireSelect(underSel, { options: btUnderOptions(situations), value: underSel.dataset.value || '' })
        const doSel = detail.querySelector('[data-do-kind]'), argRow = detail.querySelector('[data-arg-row]')
        if (doSel) {
            wireSelect(doSel, {
                options: btDoOptions(!addingNode),
                value: doSel.dataset.value || (addingNode ? 'wake' : 'none'),
            })
        }
        if (doSel && argRow) doSel.onchange = () => { argRow.hidden = !['remind', 'stop_remind', 'skill', 'inject'].includes(doSel.value) }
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
            if (preset.value === 'fact' && doSel) doSel.value = 'none'
            if (preset.value === 'action' && doSel) { doSel.value = 'inject'; if (argRow) argRow.hidden = false }
        }
        const createForm = detail.querySelector('[data-bt-create]')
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
            stopImpactAnim()
            const next = viewBtn.dataset.btView === 'list' ? 'list' : 'canvas'
            if (next !== treeViewMode) {
                treeViewMode = next
                if (next === 'list') treeDrawerOpen = true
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
        if (e.target.closest('[data-bt-share]')) {
            if (treeOpMode === 'share') { closeOpMode(); return }
            stopImpactAnim()
            addingNode = false
            treeOpMode = 'share'
            treeDrawerOpen = true
            const cur = selectedNode ? findNode(treeNodes, selectedNode) : null
            shareState.scope = (cur && cur.name !== 'root' && cur.invariant !== 'hard') ? cur.name : '__all__'
            shareState.bundle = null
            shareState.shareId = ''
            shareState.statusText = ''
            syncDrawer()
            runSharePreview()
            return
        }
        const shareNodeBtn = e.target.closest('[data-bt-share-node]')
        if (shareNodeBtn) {
            stopImpactAnim()
            addingNode = false
            treeOpMode = 'share'
            treeDrawerOpen = true
            shareState.scope = shareNodeBtn.dataset.btShareNode || '__all__'
            shareState.bundle = null
            shareState.shareId = ''
            shareState.statusText = ''
            syncDrawer()
            runSharePreview()
            return
        }
        if (e.target.closest('[data-sh-dl]')) {
            if (!shareState.bundle) return
            const tag = shareState.bundle.source?.root_node ? `-${shareState.bundle.source.root_node}` : ''
            downloadJsonFile(`${app.identity.id}${tag}.skilltree.json`, shareState.bundle)
            shareState.statusText = `✓ ${tt('已导出 .pack', 'Exported')}`
            drawInspector()
            return
        }
        if (e.target.closest('[data-sh-pub]')) {
            const btn = e.target.closest('[data-sh-pub]')
            btn.disabled = true
            const root_node = shareState.scope === '__all__' ? null : shareState.scope
            const r = await post('/api/agent/tree', {
                identity: app.identity.id,
                action: 'publish_share_id',
                root_node,
                include_skills: shareState.includeSkills,
            })
            btn.disabled = false
            if (!r.ok) shareState.statusText = `✕ ${r.error || tt('发布失败', 'Publish failed')}`
            else {
                shareState.shareId = r.data.share_id || ''
                shareState.statusText = `✓ ${tt('共享 ID 已生成', 'Share ID ready')}`
            }
            drawInspector()
            return
        }
        if (e.target.closest('[data-sh-copy]')) {
            if (shareState.shareId) {
                try {
                    await navigator.clipboard.writeText(shareState.shareId)
                    shareState.statusText = `✓ ${tt('已复制', 'Copied')}`
                    drawInspector()
                } catch {}
            }
            return
        }
        if (e.target.closest('[data-bt-import]')) {
            if (treeOpMode === 'import') { closeOpMode(); return }
            stopImpactAnim()
            addingNode = false
            treeOpMode = 'import'
            treeDrawerOpen = true
            syncDrawer()
            drawInspector()
            loadPublishedIds()
            if ((importState.sourceMode !== 'bundle' || importState.bundleText.trim())
                && (importState.sourceMode !== 'share_id' || importState.shareId.trim())) {
                runImportPreview()
            }
            return
        }
        const impModeBtn = e.target.closest('[data-imp-mode]')
        if (impModeBtn) {
            importState.sourceMode = impModeBtn.dataset.impMode
            importState.nodeStrategies = {}
            importState.skillStrategies = {}
            importState.preview = null
            importState.error = ''
            drawInspector()
            drawExplorer()
            drawCanvas()
            if (importState.sourceMode === 'share_id') loadPublishedIds()
            if ((importState.sourceMode !== 'bundle' || importState.bundleText.trim())
                && (importState.sourceMode !== 'share_id' || importState.shareId.trim())) {
                runImportPreview()
            }
            return
        }
        const pickSid = e.target.closest('[data-imp-pick-id]')
        if (pickSid) {
            importState.shareId = pickSid.dataset.impPickId
            importState.nodeStrategies = {}
            importState.skillStrategies = {}
            runImportPreview()
            return
        }
        if (e.target.closest('[data-imp-load]')) {
            runImportPreview()
            return
        }
        const impStrat = e.target.closest('[data-imp-item-strat]')
        if (impStrat) {
            if (impStrat.dataset.impKind === 'node') importState.nodeStrategies[impStrat.dataset.impName] = impStrat.dataset.impItemStrat
            else importState.skillStrategies[impStrat.dataset.impName] = impStrat.dataset.impItemStrat
            runImportPreview()
            return
        }
        if (e.target.closest('[data-imp-apply]')) {
            let payload
            try { payload = buildImportPayload() } catch { return toast(tt('JSON 格式有误', 'Invalid JSON'), { error: true }) }
            if (!payload) return
            const btn = e.target.closest('[data-imp-apply]')
            btn.disabled = true
            const r = await post('/api/agent/tree', { ...payload, action: 'merge_apply', enable_imported: importState.enableImported })
            btn.disabled = false
            if (!r.ok) return said(r)
            const ap = r.data?.applied || {}
            const nCnt = (ap.nodes_added || []).length + (ap.nodes_updated || []).length + (ap.nodes_renamed || []).length
            const sCnt = (ap.skills_added || []).length + (ap.skills_updated || []).length + (ap.skills_renamed || []).length
            toast(tt(`导入完成：${nCnt} 个节点，${sCnt} 个技能`, `Imported ${nCnt} node(s), ${sCnt} skill(s)`))
            stopImpactAnim()
            treeOpMode = ''
            importState.preview = null
            canvasCollapsed = null
            renderTree(app, body)
            return
        }
        if (e.target.closest('[data-bt-compress]')) {
            if (treeOpMode === 'compress') { closeOpMode(); return }
            addingNode = false
            openCompressPanel(selectedNode || '')
            return
        }
        const cmpNodeBtn = e.target.closest('[data-bt-compress-node]')
        if (cmpNodeBtn) {
            addingNode = false
            openCompressPanel(cmpNodeBtn.dataset.btCompressNode || '')
            return
        }
        const cmpPick = e.target.closest('[data-cmp-pick]')
        if (cmpPick) {
            runCompressPreview(cmpPick.dataset.cmpPick)
            return
        }
        if (e.target.closest('[data-cmp-apply]')) {
            if (!compressState.selectedRoot) return
            stopImpactAnim()
            const btn = e.target.closest('[data-cmp-apply]')
            btn.disabled = true
            const r = await post('/api/agent/tree', { identity: app.identity.id, action: 'compress_apply', root_node: compressState.selectedRoot })
            btn.disabled = false
            if (!r.ok) return said(r)
            const info = r.data?.compressed || {}
            toast(tt(`已压缩：${info.before_count} → 1 (${info.node})`, `Compressed ${info.before_count} → 1 (${info.node})`))
            treeOpMode = ''
            compressState.preview = null
            selectedNode = info.node || selectedNode
            canvasCollapsed = null
            renderTree(app, body)
            return
        }
        const decompBtn = e.target.closest('[data-bt-decompress-node]')
        if (decompBtn) {
            stopImpactAnim()
            const targetName = decompBtn.dataset.btDecompressNode
            decompBtn.disabled = true
            const r = await post('/api/agent/tree', { identity: app.identity.id, action: 'decompress_apply', node_name: targetName })
            decompBtn.disabled = false
            if (!r.ok) return said(r)
            const dec = r.data?.decompressed || {}
            toast(tt(`已解压还原 ${dec.count || 0} 个节点`, `Decompressed ${dec.count || 0} nodes`))
            treeOpMode = ''
            selectedNode = targetName
            canvasCollapsed = null
            renderTree(app, body)
            return
        }
        if (e.target.closest('[data-bt-op-close]')) {
            closeOpMode()
            return
        }
        if (e.target.closest('[data-bt-drawer-close]')) {
            if (treeOpMode) { closeOpMode(); treeDrawerOpen = false; syncDrawer(); return }
            treeDrawerOpen = false
            addingNode = false
            syncDrawer()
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
        if (e.target.closest('[data-bt-new]')) { stopImpactAnim(); treeOpMode = ''; addingNode = true; treeDrawerOpen = true; syncDrawer(); drawExplorer(); drawCanvas(); drawInspector(); return }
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
            if (treeOpMode === 'compress') {
                const cands = (compressState.data && compressState.data.candidates) || []
                if (cands.some((c) => c.root_node === selectedNode) && selectedNode !== compressState.selectedRoot) {
                    runCompressPreview(selectedNode)
                    return
                }
                drawExplorer()
                drawCanvas({ anchorName: selectedNode })
                return
            }
            if (treeOpMode === 'share') {
                const picked = findNode(treeNodes, selectedNode)
                if (picked && picked.name !== 'root' && picked.invariant !== 'hard') {
                    shareState.scope = selectedNode
                    runSharePreview()
                    return
                }
                drawExplorer()
                drawCanvas({ anchorName: selectedNode })
                return
            }
            if (treeOpMode === 'import') {
                drawExplorer()
                drawCanvas({ anchorName: selectedNode })
                return
            }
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
