// The composer, after Hermes Desktop's "Chat" and "Choosing a model":
//   - Enter sends, Shift+Enter is a new line, and an input method that is composing keeps its
//     Enter; while it works, what is sent joins the queue;
//   - the queue sits above the composer: each waiting message can be edited, deleted or sent
//     now. It is the host's (GET/POST /api/agent/queue), so it survives a restart and every
//     window on the chat shows the same list. Stop (or Esc) with messages waiting holds the
//     queue and opens it; Resume lets it go on;
//   - an unsent draft is kept per chat (this window's storage, prefs.js);
//   - Up and Down in an empty composer recall the messages sent in this chat;
//   - files dropped anywhere on the chat, pasted images and the + button become attachments
//     of the next message;
//   - the model picker beside the input changes the model of this chat only; signed-in agents,
//     keys and local models are one list. Settings › Model changes the default.
import { esc, tt, modelName } from './i18n.js'
import { get, post, failed, agent } from './api.js'
import { $, ic, toast, said, menu, closeMenu, overlayHost, confirm, dialog, closeDialog } from './ui.js'
import { icon } from './icons.js'
import { renderAttachments, attachmentUrl, openAttachmentPreview, isImageAttachment } from './attachments.js'
import { perChat } from './prefs.js'
import { recordPromptSent } from './star_prompt.js'
import { label } from './keys.js'
import * as models from './models.js'
import * as onboarding from './onboarding.js'
import * as plugins from './plugins.js'

const drafts = perChat('draft')
const state = new Map() // "identity/chat" -> {files: [attachment], editing: queued id | null}
const key = (app) => `${app.identity.id}/${app.chat}`
const of = (app) => { if (!state.has(key(app))) state.set(key(app), { files: [], editing: null }); return state.get(key(app)) }

let mountedApp = null
let shown = null // the chat whose draft the textarea holds
let queueOpen = true // the list of waiting messages is shown, not only its heading
let recall = null // browsing sent messages: {at, kept (what was in the composer before)}
let saving = null
let sources = { status: null, models: [], found: null, read: false } // what the model picker lists

export function frameHtml() {
    return `<div class="pg-queue" hidden></div><div class="pg-approval-bar" hidden></div>
    <form class="pg-compose"><div class="pg-atts" hidden></div><div class="pg-ac" hidden role="listbox"></div><textarea rows="1" placeholder="${tt('输入消息，@ 引用上下文，/ 调起命令…', 'Ask anything, @ to mention, / for actions…')}" aria-label="${tt('消息', 'Message')}"></textarea>
      <div class="pg-tools">${ic('plus', tt('添加文件', 'Attach files'), { act: 'attach' })}<input type="file" multiple hidden tabindex="-1" aria-hidden="true">`
        + `<button type="button" class="pick model" data-act="model-pick" data-tip="${tt('模型', 'Model')}"></button><button type="button" class="pick effort" data-act="effort-pick" data-tip="${tt('思考强度', 'Reasoning effort')}" hidden></button>`
        + `<span class="grow"></span>`
        + `<button type="button" class="pick mode" data-act="mode-pick" data-tip="${tt('权限模式', 'Permission mode')}"></button>`
        + `<button type="button" class="stop" data-act="turn-stop" aria-label="${tt('停止', 'Stop')}" data-tip="${tt('停止', 'Stop')}" data-keys="Esc" hidden>${icon('stop')}</button>`
        + `<button type="submit" class="send" disabled aria-label="${tt('发送', 'Send')}" data-tip="${tt('发送', 'Send')}" data-keys="${label('enter')}">${icon('send')}</button></div></form>`
}

const area = () => $('.pg-compose textarea')
function inputChanged() {
    const a = area()
    a.style.height = 'auto'
    a.style.height = Math.min(180, a.scrollHeight) + 'px'
    if (mountedApp) drawSend(mountedApp)
}
export function focus() { const a = area(); if (a && !a.disabled) a.focus() }
export function insertText(text) {
    const a = area(); if (!a || a.disabled) return
    const start = a.selectionStart ?? a.value.length, end = a.selectionEnd ?? a.value.length
    const before = a.value.slice(0, start), after = a.value.slice(end)
    const pad = before && !/\s$/.test(before) ? ' ' : ''
    a.value = before + pad + text + after
    const pos = before.length + pad.length + text.length
    inputChanged(); a.focus(); a.setSelectionRange(pos, pos)
}
function setText(text) { const a = area(); a.value = text; inputChanged(); a.setSelectionRange(text.length, text.length) }

export function loadText(text) { setText(String(text || '')); focus() }

// ── @ context mention picker (Antigravity-style Browse / Plugins & Skills) and / slash commands ──
let ac = { open: false, kind: null, items: [], index: -1, start: 0, end: 0, timer: null, seq: 0 }
const selectable = (it) => !!(it && !it.head && !it.hint)
function firstSelectable(items, preferNonBack = false) {
    if (preferNonBack) {
        const idx = items.findIndex((it) => selectable(it) && !it.back)
        if (idx >= 0) return idx
    }
    return items.findIndex((it) => selectable(it))
}
function moveAc(app, step) {
    const n = ac.items.length
    if (!n) return
    let idx = ac.index
    for (let tried = 0; tried < n; tried++) {
        idx = idx < 0 ? (step > 0 ? 0 : n - 1) : (idx + step + n) % n
        if (selectable(ac.items[idx])) {
            ac.index = idx
            drawAc(app)
            const active = $('.pg-ac .ac-item.on')
            if (active && active.scrollIntoView) active.scrollIntoView({ block: 'nearest' })
            return
        }
    }
}

function mentionCategories() {
    return [
        { scope: 'rule', icon: 'log', label: tt('规则', 'Rules'), sub: tt('浏览全局、项目与人设规则', 'Browse rules'), drill: '@rule:', keys: 'rule rules 规则 agents claude persona' },
        { scope: 'chat', icon: 'chat', label: tt('对话', 'Conversation'), sub: tt('搜索并引用历史对话', 'Search conversations'), drill: '@chat:', keys: 'chat conversation 对话 会话' },
        { scope: 'memory', icon: 'context', label: tt('记忆', 'Memory'), sub: tt('浏览长期记忆与偏好', 'Browse memory'), drill: '@memory:', keys: 'memory mem 记忆 偏好' },
        { scope: 'artifact', icon: 'plan', label: tt('方案与文档', 'Artifacts'), sub: tt('浏览当前对话的方案文档', 'Browse artifacts'), drill: '@artifact:', keys: 'artifact artifacts plan 文档 方案' },
        { scope: 'file', icon: 'folder', label: tt('文件', 'Files'), sub: tt('浏览当前工作区项目文件', 'Browse project files'), drill: '@file:', keys: 'file files folder 文件 代码 目录' },
    ]
}

function browseMenuItems(app) {
    const items = [
        { head: tt('浏览', 'Browse') },
        ...mentionCategories(),
    ]
    const skills = (app.skills || []).filter((s) => !s.archived)
    const places = (app.life.places || []).filter((p) => p.kind === 'browser' || p.kind === 'desktop')
    items.push({ head: tt('插件与技能', 'Plugins & Skills') })
    for (const s of skills.slice(0, 6)) {
        items.push({
            icon: 'plugins',
            label: s.name,
            sub: s.description || tt('技能', 'Skill'),
            insert: `@skill:${s.name} `,
            mono: true,
        })
    }
    if (skills.length > 6) {
        items.push({
            icon: 'plugins',
            label: tt('全部技能', 'All Skills'),
            sub: tt(`搜索全部 ${skills.length} 个技能`, `Search all ${skills.length} skills`),
            drill: '@skill:',
        })
    }
    for (const p of places) {
        items.push({
            icon: p.kind === 'browser' ? 'browser' : 'terminal',
            label: p.title || p.id,
            sub: p.online === false ? tt('未连接环境', 'Offline place') : tt('已连接环境', 'Connected place'),
            insert: `@${p.id} `,
        })
    }
    items.push({
        icon: 'settings',
        label: tt('技能与 MCP', 'Skills & MCP'),
        sub: tt('设置', 'Settings'),
        run: () => app.openSettings && app.openSettings('skills'),
    })
    return items
}

const SCOPE_LABELS = {
    rule: () => tt('规则', 'Rules'),
    chat: () => tt('对话', 'Conversations'),
    memory: () => tt('记忆', 'Memory'),
    artifact: () => tt('方案与文档', 'Artifacts'),
    file: () => tt('项目文件', 'Project Files'),
    skill: () => tt('技能', 'Skills'),
}

const RULE_SCOPE_LABELS = {
    global: () => tt('全局规则', 'Global rule'),
    project: () => tt('项目规则', 'Project rule'),
    persona: () => tt('人设规则', 'Persona'),
}

function memorySnippet(text) {
    if (!text) return ''
    let body = String(text)
    if (body.startsWith('---\n')) {
        const end = body.indexOf('\n---\n', 4)
        if (end !== -1) body = body.slice(end + 5)
    }
    const line = body.split(/\r?\n/).map((s) => s.trim()).find(Boolean) || ''
    return line.slice(0, 72)
}

let slashCache = { key: null, items: null, loading: false }

export function invalidateSlashCommands() {
    slashCache = { key: null, items: null, loading: false }
}

async function loadSlashCommands(app, { force = false } = {}) {
    if (!app.identity || !app.chat) return
    const k = `${app.identity.id}/${app.chat}`
    if (!force && slashCache.key === k && Array.isArray(slashCache.items)) return
    if (slashCache.loading && slashCache.key === k) return
    slashCache.key = k
    slashCache.loading = true
    const cmdChat = app.isDraft && app.isDraft() ? 'main' : app.chat
    const got = await agent.commands(app.identity.id, cmdChat)
    slashCache.loading = false
    if (slashCache.key !== k) return
    if (got && Array.isArray(got.commands)) {
        slashCache.items = got.commands
        if (ac.open && ac.kind === 'slash') updateAc(app)
    }
}

const SLASH_GROUPS = [
    ['workflow', '工作流', 'Workflows'],
    ['action', '会话与控制', 'Actions'],
    ['custom', '技能与自定义命令', 'Skills & Commands'],
    ['acp', 'ACP 命令', 'ACP Commands'],
]

function fallbackSlashCatalog(app) {
    const items = [
        { name: 'goal', kind: 'workflow', group: 'workflow', icon: 'bolt', description_zh: '设定可验证验收标准，自动排查修复直到目标达成', description_en: 'Execute relentlessly with verifiable checks until the goal is achieved', arg_hint_zh: '<目标>', arg_hint_en: '<goal>', needs_arg: true, keywords: 'goal 目标 闭环' },
        { name: 'learn', kind: 'workflow', group: 'workflow', icon: 'plugins', description_zh: '将对话中的纠正与流程沉淀为技能、记忆或规则', description_en: 'Turn corrections or workflows into a durable skill, memory, or rule', arg_hint_zh: '[主题]', arg_hint_en: '[topic]', needs_arg: false, keywords: 'learn 学习 沉淀' },
        { name: 'plan', kind: 'workflow', group: 'workflow', icon: 'plan', description_zh: '切换只读规划模式；带任务参数时直接产出方案', description_en: 'Switch to Plan mode or generate a step-by-step plan for a task', arg_hint_zh: '[任务]', arg_hint_en: '[task]', needs_arg: false, keywords: 'plan 计划 规划' },
        { name: 'grill-me', kind: 'workflow', group: 'workflow', icon: 'chat', description_zh: '高密度问答澄清模糊需求与架构权衡', description_en: 'Interactive interview to resolve ambiguities and design decisions', arg_hint_zh: '<想法>', arg_hint_en: '<idea>', needs_arg: true, keywords: 'grill 拷问 访谈' },
        { name: 'schedule', kind: 'workflow', group: 'workflow', icon: 'calendar', description_zh: '在日历中创建一次性或周期定时任务', description_en: 'Schedule a one-shot or recurring task on the calendar', arg_hint_zh: '<时间> <任务>', arg_hint_en: '<when> <task>', needs_arg: true, keywords: 'schedule 定时 调度' },
        { name: 'review', kind: 'workflow', group: 'workflow', icon: 'log', description_zh: '审查未提交改动、分支差异或 PR', description_en: 'Review uncommitted changes, branch diff, or a PR', arg_hint_zh: '[范围]', arg_hint_en: '[scope]', needs_arg: false, keywords: 'review 审查' },
        { name: 'init', kind: 'workflow', group: 'workflow', icon: 'file', description_zh: '扫描项目并生成或完善 AGENTS.md', description_en: 'Create or refine the project AGENTS.md guide', arg_hint_zh: '', arg_hint_en: '', needs_arg: false, keywords: 'init agents' },
        { name: 'boost', kind: 'workflow', group: 'workflow', icon: 'bolt', description_zh: '复杂研发/调研：深度分析、权衡与严格验证', description_en: 'Deep first-principles analysis and strict verification', arg_hint_zh: '<复杂任务>', arg_hint_en: '<task>', needs_arg: true, keywords: 'boost 深度 攻坚' },
        { name: 'teamwork', kind: 'workflow', group: 'workflow', icon: 'plugins', description_zh: '拆分大型任务并行协作推进并统一验收', description_en: 'Split a large task into parallel workstreams and integrate results', arg_hint_zh: '<大型任务>', arg_hint_en: '<project>', needs_arg: true, keywords: 'teamwork 协作 并行' },
        { name: 'compact', kind: 'action', group: 'action', icon: 'context', description_zh: '压缩上下文（可选指定保留重点）', description_en: 'Compact context (optional focus instructions)', arg_hint_zh: '[保留重点]', arg_hint_en: '[focus]', needs_arg: false, keywords: 'compact 压缩' },
        { name: 'new', aliases: ['clear', 'reset'], kind: 'action', group: 'action', icon: 'edit', description_zh: '开始新对话', description_en: 'Start a fresh conversation', keywords: 'new clear 新建 清空' },
        { name: 'continue', kind: 'action', group: 'action', icon: 'play', description_zh: '继续未完成的任务（断点续跑）', description_en: 'Continue interrupted task', keywords: 'continue 继续' },
        { name: 'stop', aliases: ['cancel'], kind: 'action', group: 'action', icon: 'stop', description_zh: '停止当前回合', description_en: 'Stop current turn', keywords: 'stop cancel 停止' },
        { name: 'rename', kind: 'action', group: 'action', icon: 'edit', description_zh: '重命名当前对话', description_en: 'Rename this conversation', arg_hint_zh: '<新标题>', arg_hint_en: '<title>', needs_arg: true, keywords: 'rename 重命名' },
        { name: 'rewind', aliases: ['undo'], kind: 'action', group: 'action', icon: 'arrowLeft', description_zh: '回退到前第 N 条消息', description_en: 'Rewind to an earlier turn', arg_hint_zh: '[步数]', arg_hint_en: '[N]', needs_arg: false, keywords: 'rewind undo 回退 撤销' },
        { name: 'model', aliases: ['models'], kind: 'action', group: 'action', icon: 'model', description_zh: '切换模型与参数', description_en: 'Switch model and options', keywords: 'model 模型' },
        { name: 'effort', kind: 'action', group: 'action', icon: 'sliders', description_zh: '设置思考强度', description_en: 'Set reasoning effort', arg_hint_zh: '[档位]', arg_hint_en: '[level]', needs_arg: false, keywords: 'effort 思考 强度' },
        { name: 'ask', kind: 'action', group: 'action', icon: 'shield', description_zh: '询问模式（操作前确认）', description_en: 'Ask mode (approve actions)', keywords: 'ask 询问' },
        { name: 'auto', kind: 'action', group: 'action', icon: 'shield', description_zh: '自动模式（工作区自动执行）', description_en: 'Auto mode (workspace auto)', keywords: 'auto 自动' },
        { name: 'full', kind: 'action', group: 'action', icon: 'bolt', description_zh: '完整权限（免审批直接执行）', description_en: 'Full Access (no prompts)', keywords: 'full 完整' },
        { name: 'project', aliases: ['where'], kind: 'action', group: 'action', icon: 'folder', description_zh: '切换或打开项目', description_en: 'Switch or open project', keywords: 'project 项目' },
        { name: 'diff', kind: 'action', group: 'action', icon: 'changes', description_zh: '查看当前工作区改动', description_en: 'Open Changes / Diff pane', keywords: 'diff 改动' },
        { name: 'context', kind: 'action', group: 'action', icon: 'context', description_zh: '查看上下文占用拆解', description_en: 'Inspect context breakdown', keywords: 'context 上下文' },
        { name: 'usage', aliases: ['cost'], kind: 'action', group: 'action', icon: 'sliders', description_zh: '查看用量与费用', description_en: 'Open usage and cost', keywords: 'usage cost 费用' },
        { name: 'status', kind: 'action', group: 'action', icon: 'overview', description_zh: '查看当前会话状态', description_en: 'Show session status', keywords: 'status 状态' },
        { name: 'memory', kind: 'action', group: 'action', icon: 'context', description_zh: '查看和编辑长期记忆', description_en: 'View and edit memory', keywords: 'memory 记忆' },
        { name: 'rules', kind: 'action', group: 'action', icon: 'log', description_zh: '查看和编辑规则', description_en: 'View and edit rules', keywords: 'rules 规则' },
        { name: 'skills', kind: 'action', group: 'action', icon: 'plugins', description_zh: '浏览与管理技能', description_en: 'Manage skills', keywords: 'skills 技能' },
        { name: 'mcp', kind: 'action', group: 'action', icon: 'plugins', description_zh: '管理 MCP 服务器', description_en: 'Manage MCP servers', keywords: 'mcp 服务' },
        { name: 'tree', aliases: ['customizations'], kind: 'action', group: 'action', icon: 'branch', description_zh: '打开行为树', description_en: 'Open Behavior Tree', keywords: 'tree behavior customizations 行为树 自定义' },
        { name: 'calendar', kind: 'action', group: 'action', icon: 'calendar', description_zh: '打开日程与定时任务', description_en: 'Open calendar', keywords: 'calendar 日历' },
        { name: 'export', kind: 'action', group: 'action', icon: 'file', description_zh: '导出对话为 Markdown', description_en: 'Export chat as Markdown', keywords: 'export 导出' },
        { name: 'copy', kind: 'action', group: 'action', icon: 'copy', description_zh: '复制最新回复', description_en: 'Copy last reply', keywords: 'copy 复制' },
        { name: 'settings', aliases: ['config', 'permissions'], kind: 'action', group: 'action', icon: 'settings', description_zh: '打开设置与权限', description_en: 'Open settings', keywords: 'settings config 设置' },
        { name: 'help', kind: 'action', group: 'action', icon: 'keyboard', description_zh: '快捷键与命令帮助', description_en: 'Shortcuts and help', keywords: 'help 帮助' },
    ]
    for (const s of (app.skills || []).filter((x) => !x.archived)) {
        items.push({ name: s.name, kind: 'skill', group: 'custom', icon: 'plugins', description_zh: s.description || '技能', description_en: s.description || 'Skill', keywords: `${s.name} ${s.description || ''}` })
    }
    return items
}

async function runSlashAction(app, name, arg = '') {
    const cmd = String(name || '').toLowerCase()
    const rest = String(arg || '').trim()
    if (cmd === 'compact') {
        const r = await post('/api/agent/compact', { identity: app.identity.id, chat: app.chat, ...(rest ? { instructions: rest } : {}) })
        if (!r.ok) return said(r)
        toast(tt('已压缩上下文', 'Context compacted'))
        app.kick()
        return true
    }
    if (cmd === 'new' || cmd === 'clear' || cmd === 'reset') { app.newChat && app.newChat(); return true }
    if (cmd === 'continue') { send(app, tt('继续', 'Continue')); return true }
    if (cmd === 'stop' || cmd === 'cancel') { stop(app); return true }
    if (cmd === 'plan') {
        await setMode(app, 'plan')
        if (rest) return false // also send `/plan <task>` so backend expands structured planning workflow
        return true
    }
    if (cmd === 'ask' || cmd === 'auto' || cmd === 'full') { await setMode(app, cmd); return true }
    if (cmd === 'mode') {
        const target = rest.toLowerCase()
        if (['plan', 'ask', 'auto', 'full'].includes(target)) { await setMode(app, target); return true }
        pickMode(app)
        return true
    }
    if (cmd === 'rename') {
        if (!rest) {
            const cur = chatRow(app).title || ''
            const d = dialog(`<h5>${tt('重命名对话', 'Rename conversation')}</h5>`
                + `<label><span>${tt('标题', 'Title')}</span><input class="field" data-t value="${esc(cur)}" autocomplete="off"></label>`
                + `<div class="row"><span class="res"></span><button type="button" class="btn quiet" data-no>${tt('取消', 'Cancel')}</button><button type="button" class="btn" data-default>${tt('保存', 'Save')}</button></div>`)
            const inp = d.querySelector('[data-t]')
            d.querySelector('[data-no]').onclick = closeDialog
            const save = async () => {
                const v = inp.value.trim(); if (!v) return
                closeDialog()
                await runSlashAction(app, 'rename', v)
            }
            d.querySelector('[data-default]').onclick = save
            inp.onkeydown = (e) => { if (e.key === 'Enter') { e.preventDefault(); save() } }
            inp.focus(); inp.select()
            return true
        }
        const r = await agent.chatsAct(app.identity.id, 'rename', app.chat, { title: rest })
        if (!r.ok) return said(r)
        if (r.data && Array.isArray(r.data.chats)) app.chats = r.data.chats
        app.refreshList && app.refreshList()
        toast(tt('已重命名对话', 'Conversation renamed'))
        return true
    }
    if (cmd === 'rewind' || cmd === 'undo') { app.rewindLast && app.rewindLast(rest || 1); return true }
    if (cmd === 'model' || cmd === 'models') { pickModel(app); return true }
    if (cmd === 'effort') {
        const m = current(app), row = chatRow(app)
        if (rest && m && Array.isArray(m.efforts) && m.efforts.length) {
            const wanted = rest.toLowerCase()
            const hit = m.efforts.find((lvl) => lvl.toLowerCase() === wanted) || (wanted === 'default' ? 'default' : null)
            if (hit) {
                const effToSend = effortChoiceToSend(app, row, m, hit)
                const r = await agent.chatsAct(app.identity.id, 'model', app.chat, {
                    model: row.model || m.id,
                    effort: effToSend,
                    model_options: row.model_options || null,
                })
                if (!r.ok) return said(r)
                if (r.data && Array.isArray(r.data.chats)) app.chats = r.data.chats
                draw(app)
                toast(`${tt('思考强度', 'Effort')}: ${models.effortLabel(hit, m)}`)
                return true
            }
            toast(tt(`不支持的思考强度：${rest}`, `Unsupported effort: ${rest}`), { error: true })
            return true
        }
        pickModel(app)
        return true
    }
    if (cmd === 'project' || cmd === 'where') { pickWhere(app, null, { fromSlash: true }); return true }
    if (cmd === 'diff') { app.openPanel && app.openPanel('changes'); return true }
    if (cmd === 'context') { app.openContext && app.openContext(); return true }
    if (cmd === 'usage' || cmd === 'cost' || cmd === 'stats') { app.openSettings && app.openSettings('usage'); return true }
    if (cmd === 'status') { app.showStatus && app.showStatus(); return true }
    if (cmd === 'memory') { app.openSettings && app.openSettings('learned'); return true }
    if (cmd === 'rules') { app.openSettings && app.openSettings('rules'); return true }
    if (cmd === 'skills') { app.openSettings && app.openSettings('skills'); return true }
    if (cmd === 'mcp') { app.openSettings && app.openSettings('mcp'); return true }
    if (cmd === 'packages') { app.openSettings && app.openSettings('packages'); return true }
    if (cmd === 'calendar') { app.openCalendar && app.openCalendar(); return true }
    if (cmd === 'export') { app.exportChat && app.exportChat(); return true }
    if (cmd === 'copy') { app.copyLastReply && app.copyLastReply(); return true }
    if (cmd === 'ghost' || cmd === 'agent' || cmd === 'profile') { app.openSettings && app.openSettings('profile'); return true }
    if (cmd === 'settings' || cmd === 'config') { app.openSettings && app.openSettings('general'); return true }
    if (cmd === 'permissions') { app.openSettings && app.openSettings('permissions'); return true }
    if (cmd === 'access') { app.openSettings && app.openSettings('access'); return true }
    if (cmd === 'tree' || cmd === 'customizations') { app.openCustomizations && app.openCustomizations('tree'); return true }
    if (cmd === 'help') { app.openHelp && app.openHelp(); return true }
    if (await plugins.runSlash(cmd, rest)) return true
    return false
}

async function tryRunTypedSlash(app, rawText) {
    const trimmed = String(rawText || '').trim()
    const m = trimmed.match(/^\/([A-Za-z0-9][A-Za-z0-9_.:-]*)(?:\s+([\s\S]*))?$/)
    if (!m) return false
    return await runSlashAction(app, m[1], m[2] || '')
}

function slashCommands(app) {
    const k = app.identity && app.chat ? `${app.identity.id}/${app.chat}` : null
    const base = (slashCache.key === k && Array.isArray(slashCache.items)) ? slashCache.items : fallbackSlashCatalog(app)
    const raw = [...base]
    const known = new Set()
    for (const c of base) {
        if (c && c.name) known.add(String(c.name).toLowerCase())
        for (const a of (Array.isArray(c && c.aliases) ? c.aliases : [])) known.add(String(a).toLowerCase())
    }
    for (const spec of plugins.slashCatalog(app)) {
        const key = String((spec && spec.name) || '').toLowerCase()
        if (!key || known.has(key)) continue
        const aliases = (Array.isArray(spec.aliases) ? spec.aliases : []).filter((a) => !known.has(String(a).toLowerCase()))
        raw.push({ ...spec, aliases })
        known.add(key)
        for (const a of aliases) known.add(String(a).toLowerCase())
    }
    return raw.map((c) => {
        const sub = tt(c.description_zh || c.description_en || '', c.description_en || c.description_zh || '')
        const argHint = tt(c.arg_hint_zh || c.arg_hint_en || '', c.arg_hint_en || c.arg_hint_zh || '')
        const aliases = Array.isArray(c.aliases) ? c.aliases : []
        const isAction = c.kind === 'action' || c.name === 'plan'
        const autoRun = isAction && !c.needs_arg
        return {
            id: `/${c.name}`,
            name: c.name,
            aliases,
            kind: c.kind || 'action',
            group: c.group || (c.kind === 'workflow' ? 'workflow' : c.kind === 'action' ? 'action' : c.kind === 'acp' ? 'acp' : 'custom'),
            label: `/${c.name}`,
            argHint,
            sub,
            icon: c.icon || 'command',
            keys: `${c.name} ${aliases.join(' ')} ${c.title_zh || ''} ${c.title_en || ''} ${c.keywords || ''} ${sub}`.toLowerCase(),
            insert: `/${c.name} `,
            ...(autoRun ? { run: () => runSlashAction(app, c.name, '') } : {}),
        }
    })
}

function buildSlashMenuItems(app, q) {
    const ql = String(q || '').trim().toLowerCase()
    const all = slashCommands(app)
    const matched = ql
        ? all.filter((c) => c.label.toLowerCase().includes(ql) || c.aliases.some((al) => al.toLowerCase().includes(ql)) || c.keys.includes(ql))
            .sort((a, b) => {
                const as = a.name.toLowerCase().startsWith(ql) ? 0 : a.aliases.some((al) => al.toLowerCase().startsWith(ql)) ? 1 : 2
                const bs = b.name.toLowerCase().startsWith(ql) ? 0 : b.aliases.some((al) => al.toLowerCase().startsWith(ql)) ? 1 : 2
                return as - bs
            })
        : all
    if (!matched.length) return []
    const items = []
    for (const [gid, zh, en] of SLASH_GROUPS) {
        const rows = matched.filter((c) => c.group === gid)
        if (!rows.length) continue
        items.push({ head: tt(zh, en) })
        for (const r of rows) items.push({ ...r, mono: true })
    }
    return items
}

async function setMode(app, id) {
    const names = { plan: tt('计划模式', 'Plan mode'), ask: tt('询问模式', 'Ask mode'), auto: tt('自动模式', 'Auto mode'), full: tt('完整权限模式', 'Full Access mode') }
    if (app.isDraft && app.isDraft()) {
        app.updateDraft({ mode: id })
        draw(app)
        return toast(names[id] || id)
    }
    const row = chatRow(app), prev = row.mode
    if (row && row.chat === app.chat) { row.mode = id; draw(app) }
    const r = await agent.chatsAct(app.identity.id, 'mode', app.chat, { mode: id })
    if (!r.ok) {
        if (row && row.chat === app.chat) { row.mode = prev; draw(app) }
        return said(r)
    }
    if (r.data && Array.isArray(r.data.chats)) app.chats = r.data.chats
    draw(app)
    toast(names[id] || id)
}

export function closeAc() {
    ac.open = false; ac.items = []; ac.index = -1; ac.seq++
    clearTimeout(ac.timer)
    const box = $('.pg-ac')
    if (box) { box.hidden = true; box.innerHTML = '' }
}

function drawAc(app) {
    const box = $('.pg-ac')
    if (!box) return
    if (!ac.open || !ac.items.length) { box.hidden = true; box.innerHTML = ''; return }
    box.hidden = false
    box.innerHTML = ac.items.map((it, i) => {
        if (it.head) return `<div class="ac-head" role="presentation">${esc(it.head)}</div>`
        const active = !it.hint && i === ac.index
        const cls = `ac-item${it.back ? ' ac-back' : ''}${it.mono ? ' mono' : ''}${it.hint ? ' hint' : (active ? ' on' : '')}`
        const chev = it.drill && !it.back ? `<span class="ac-chev">${icon('right', 12)}</span>` : ''
        return `<button type="button" class="${cls}" role="option" aria-selected="${active}" data-ac-i="${i}"${it.hint ? ' disabled' : ''}>`
            + `${icon(it.icon || 'file', 14)}<b>${esc(it.label)}</b>${it.argHint ? `<span class="ac-arg">${esc(it.argHint)}</span>` : ''}${it.sub ? `<small>${esc(it.sub)}</small>` : ''}${chev}</button>`
    }).join('')
    box.onmousedown = (e) => {
        const b = e.target.closest('[data-ac-i]')
        if (!b || b.disabled) return
        e.preventDefault()
        applyAc(app, +b.dataset.acI)
    }
}

function applyAc(app, idx, { insertOnly = false } = {}) {
    const item = ac.items[idx]
    if (!selectable(item)) return
    const a = area()
    if (item.drill) {
        const val = a.value
        const rep = item.drill
        a.value = val.slice(0, ac.start) + rep + val.slice(ac.end)
        const pos = ac.start + rep.length
        inputChanged(); a.focus(); a.setSelectionRange(pos, pos)
        updateAc(app)
        return
    }
    const start = ac.start, end = ac.end, kind = ac.kind
    closeAc()
    if (item.run && !insertOnly) {
        if (kind === 'slash') {
            a.value = ''; inputChanged(); drafts.set(app, '')
        } else {
            const val = a.value
            a.value = (val.slice(0, start) + val.slice(end)).replace(/\s{2,}/g, ' ')
            inputChanged(); drafts.set(app, a.value)
        }
        item.run()
        return
    }
    const val = a.value
    const rep = item.insert || `${item.label} `
    a.value = val.slice(0, start) + rep + val.slice(end)
    const pos = start + rep.length
    drafts.set(app, a.value)
    inputChanged(); a.focus(); a.setSelectionRange(pos, pos)
}

async function loadScopedMention(app, scope, q, mySeq) {
    const ql = q.toLowerCase()
    const backRow = {
        back: true,
        icon: 'arrowLeft',
        label: tt('返回', 'Back'),
        sub: SCOPE_LABELS[scope] ? SCOPE_LABELS[scope]() : scope,
        drill: '@',
    }
    let rows = []
    const scopeParams = app.chatScope ? app.chatScope() : (app.isDraft && app.isDraft() ? (app.draft && app.draft.place ? { place: app.draft.place } : {}) : { chat: app.chat })
    if (scope === 'rule') {
        const got = await get('/api/app/rules', { identity: app.identity.id, ...scopeParams })
        if (mySeq !== ac.seq) return
        const files = ((got && got.files) || [])
            .filter((f) => f.scope !== 'memory' && f.name !== 'MEMORY.md')
            .filter((f) => !ql || `${f.scope} ${f.name} ${f.title || ''}`.toLowerCase().includes(ql))
            .sort((a, b) => Number(!!b.exists) - Number(!!a.exists))
        rows = files.map((f) => ({
            icon: 'log',
            label: f.name,
            sub: `${RULE_SCOPE_LABELS[f.scope] ? RULE_SCOPE_LABELS[f.scope]() : f.scope}${f.exists ? '' : tt(' · 未创建', ' · not created')}`,
            insert: `@rule:${f.scope}/${f.name} `,
            mono: true,
        }))
        if (!rows.length) rows = [{ icon: 'log', label: tt('没有匹配的规则文件', 'No matching rule files'), sub: q || tt('可在设置 › 规则中创建', 'Create rules in Settings › Rules'), hint: true }]
    } else if (scope === 'memory') {
        const got = await get('/api/app/rules', { identity: app.identity.id, ...scopeParams })
        if (mySeq !== ac.seq) return
        const placeId = (got && got.place) || null
        const visibleMem = (f) => {
            if (f.scope === 'persona' && f.name === 'MEMORY.md') return true
            if (f.scope !== 'memory' && f.scope !== 'memory_archive') return false
            const ms = f.mem_scope || 'private'
            if (ms === 'private') return true
            if (ms === 'project') return !!placeId && f.place === placeId
            return false
        }
        const files = ((got && got.files) || [])
            .filter(visibleMem)
            .filter((f) => f.exists)
            .filter((f) => !ql || `${f.title || ''} ${f.name} ${f.text || ''}`.toLowerCase().includes(ql))
        rows = files.slice(0, 14).map((f) => {
            const isArch = f.scope === 'memory_archive'
            const tag = f.name === 'MEMORY.md' ? '' : (isArch ? tt('归档', 'Archive') : (f.mem_scope === 'project' ? tt('项目', 'Project') : (f.mem_scope === 'scoped' ? tt('按需', 'Scoped') : tt('全局', 'Global'))))
            const snip = memorySnippet(f.text) || f.name
            return {
                icon: 'context',
                label: f.name === 'MEMORY.md' ? tt('记忆总览 (MEMORY.md)', 'Memory Index (MEMORY.md)') : (f.title || f.name),
                sub: tag ? `${tag} · ${snip}` : snip,
                insert: `@memory:${isArch ? `archive/${f.name}` : f.name} `,
            }
        })
        if (!rows.length) rows = [{ icon: 'context', label: tt('暂无匹配的记忆条目', 'No matching memory entries'), sub: q || tt('无匹配项', 'Empty'), hint: true }]
    } else if (scope === 'chat') {
        let list = Array.isArray(app.chats) ? app.chats.slice() : []
        if (ql) {
            const found = await agent.chats(app.identity.id, { q })
            if (mySeq !== ac.seq) return
            if (found && Array.isArray(found.chats)) list = found.chats
        }
        const filtered = list
            .filter((c) => !c.archived)
            .filter((c) => !ql || `${c.title || ''} ${c.chat}`.toLowerCase().includes(ql))
            .sort((a, b) => Number(a.chat === app.chat) - Number(b.chat === app.chat))
        rows = filtered.slice(0, 12).map((c) => ({
            icon: 'chat',
            label: c.title || c.chat,
            sub: c.chat === app.chat ? tt('当前对话', 'Current conversation') : (c.kind === 'main' ? tt('主对话', 'Main conversation') : c.chat),
            insert: `@chat:${c.chat} `,
        }))
        if (!rows.length) rows = [{ icon: 'chat', label: tt('没有匹配的对话', 'No matching conversations'), sub: q, hint: true }]
    } else if (scope === 'artifact') {
        const arts = app.isDraft && app.isDraft() ? { artifacts: [] } : await get('/api/app/artifacts', { identity: app.identity.id, chat: app.chat })
        if (mySeq !== ac.seq) return
        const list = ((arts && arts.artifacts) || [])
            .filter((x) => !ql || `${x.name} ${x.title || ''}`.toLowerCase().includes(ql))
        rows = list.slice(0, 12).map((x) => ({
            icon: 'plan',
            label: x.title || x.name,
            sub: x.name,
            insert: `@artifact:${x.name} `,
        }))
        if (!rows.length) rows = [{ icon: 'plan', label: tt('当前对话暂无方案文档', 'No artifacts in this chat'), sub: q || tt('在计划模式或方案输出后会自动生成', 'Generated plans and specs appear here'), hint: true }]
    } else if (scope === 'file') {
        const got = await get('/api/app/place_search', { identity: app.identity.id, ...scopeParams, q })
        if (mySeq !== ac.seq) return
        rows = ((got && got.matches) || []).slice(0, 14).map((m) => ({
            icon: m.dir ? 'folder' : 'file',
            label: m.path,
            sub: m.dir ? tt('文件夹', 'Folder') : (got.folder || ''),
            insert: `@file:${m.path} `,
            mono: true,
        }))
        if (!rows.length) {
            rows = [{
                icon: 'folder',
                label: got && got.folder ? tt('没有匹配的项目文件', 'No matching files') : tt('当前对话未绑定项目', 'No project folder bound'),
                sub: got && got.folder ? q : tt('输入 /project 绑定项目后可浏览文件', 'Run /project to bind a folder'),
                hint: true,
            }]
        }
    } else if (scope === 'skill') {
        const skills = (app.skills || [])
            .filter((s) => !s.archived)
            .filter((s) => !ql || `${s.name} ${s.description || ''}`.toLowerCase().includes(ql))
        rows = skills.slice(0, 14).map((s) => ({
            icon: 'plugins',
            label: s.name,
            sub: s.description || tt('技能', 'Skill'),
            insert: `@skill:${s.name} `,
            mono: true,
        }))
        if (!rows.length) rows = [{ icon: 'plugins', label: tt('没有匹配的技能', 'No matching skills'), sub: q || tt('可在设置 › 技能中管理', 'Manage skills in Settings › Skills'), hint: true }]
    }
    ac.items = [backRow, ...rows]
    ac.index = firstSelectable(ac.items, true)
    ac.open = true
    drawAc(app)
}

async function loadGlobalMentionSearch(app, q, mySeq) {
    const ql = q.toLowerCase()
    const scopeParams = app.chatScope ? app.chatScope() : (app.isDraft && app.isDraft() ? (app.draft && app.draft.place ? { place: app.draft.place } : {}) : { chat: app.chat })
    const [rulesRes, artsRes, filesRes] = await Promise.all([
        get('/api/app/rules', { identity: app.identity.id, ...scopeParams }),
        app.isDraft && app.isDraft() ? Promise.resolve({ artifacts: [] }) : get('/api/app/artifacts', { identity: app.identity.id, chat: app.chat }),
        get('/api/app/place_search', { identity: app.identity.id, ...scopeParams, q }),
    ])
    if (mySeq !== ac.seq) return
    const items = []
    const cats = mentionCategories().filter((c) => `${c.label} ${c.sub} ${c.keys}`.toLowerCase().includes(ql))
    if (cats.length) items.push({ head: tt('浏览', 'Browse') }, ...cats)

    const chats = (app.chats || [])
        .filter((c) => !c.archived && `${c.title || ''} ${c.chat}`.toLowerCase().includes(ql))
        .slice(0, 3)
        .map((c) => ({ icon: 'chat', label: c.title || c.chat, sub: c.chat, insert: `@chat:${c.chat} ` }))
    if (chats.length) items.push({ head: tt('对话', 'Conversations') }, ...chats)

    const allRuleFiles = (rulesRes && rulesRes.files) || []
    const rules = allRuleFiles
        .filter((f) => f.scope !== 'memory' && f.name !== 'MEMORY.md' && f.exists && `${f.scope} ${f.name}`.toLowerCase().includes(ql))
        .slice(0, 3)
        .map((f) => ({ icon: 'log', label: f.name, sub: RULE_SCOPE_LABELS[f.scope] ? RULE_SCOPE_LABELS[f.scope]() : f.scope, insert: `@rule:${f.scope}/${f.name} `, mono: true }))
    if (rules.length) items.push({ head: tt('规则', 'Rules') }, ...rules)

    const mems = allRuleFiles
        .filter((f) => (f.scope === 'memory' || (f.scope === 'persona' && f.name === 'MEMORY.md')) && f.exists && `${f.title || ''} ${f.name} ${f.text || ''}`.toLowerCase().includes(ql))
        .slice(0, 3)
        .map((f) => ({ icon: 'context', label: f.title || f.name, sub: memorySnippet(f.text) || f.name, insert: `@memory:${f.name} ` }))
    if (mems.length) items.push({ head: tt('记忆', 'Memory') }, ...mems)

    const arts = ((artsRes && artsRes.artifacts) || [])
        .filter((x) => `${x.name} ${x.title || ''}`.toLowerCase().includes(ql))
        .slice(0, 3)
        .map((x) => ({ icon: 'plan', label: x.title || x.name, sub: x.name, insert: `@artifact:${x.name} ` }))
    if (arts.length) items.push({ head: tt('方案与文档', 'Artifacts') }, ...arts)

    const skills = (app.skills || [])
        .filter((s) => !s.archived && `${s.name} ${s.description || ''}`.toLowerCase().includes(ql))
        .slice(0, 3)
        .map((s) => ({ icon: 'plugins', label: s.name, sub: s.description || tt('技能', 'Skill'), insert: `@skill:${s.name} `, mono: true }))
    if (skills.length) items.push({ head: tt('插件与技能', 'Plugins & Skills') }, ...skills)

    const files = ((filesRes && filesRes.matches) || [])
        .slice(0, 5)
        .map((m) => ({ icon: m.dir ? 'folder' : 'file', label: m.path, sub: m.dir ? tt('文件夹', 'Folder') : (filesRes.folder || ''), insert: `@file:${m.path} `, mono: true }))
    if (files.length) items.push({ head: tt('项目文件', 'Project Files') }, ...files)

    if (!items.length) {
        items.push({ icon: 'search', label: tt('没有匹配的上下文', 'No matching context'), sub: q, hint: true })
    }
    ac.items = items
    ac.index = firstSelectable(items)
    ac.open = true
    drawAc(app)
}

function updateAc(app) {
    const a = area()
    if (!a || a.disabled) return closeAc()
    const pos = a.selectionStart ?? a.value.length
    const before = a.value.slice(0, pos)
    // Slash commands: single-token /cmd at start of composer
    const sm = before.match(/^\/([^\s]*)$/)
    if (sm && !a.value.slice(pos).trim()) {
        const q = sm[1].toLowerCase()
        ac.seq++
        clearTimeout(ac.timer)
        loadSlashCommands(app)
        ac.kind = 'slash'; ac.start = 0; ac.end = pos
        ac.items = buildSlashMenuItems(app, q)
        ac.index = firstSelectable(ac.items)
        ac.open = ac.items.length > 0
        drawAc(app)
        return
    }
    // @ structured context mention picker (Antigravity-style; supports both space and CJK/punctuation boundaries)
    const am = before.match(/(?:^|[^A-Za-z0-9._%+-])@([^\s@]*)$/)
    if (am) {
        const raw = am[1]
        ac.kind = 'mention'; ac.start = pos - raw.length - 1; ac.end = pos
        clearTimeout(ac.timer)
        const mySeq = ++ac.seq
        // Level 0: bare `@` opens structured Browse + Plugins/Skills menu immediately (no raw file dump)
        if (!raw) {
            ac.items = browseMenuItems(app)
            ac.index = firstSelectable(ac.items)
            ac.open = true
            drawAc(app)
            return
        }
        // Level 1: scoped drill-down `@rule:`, `@chat:`, `@memory:`, `@artifact:`, `@file:`, `@skill:`
        const scoped = raw.match(/^(rule|chat|memory|artifact|file|skill):(.*)$/i)
        if (scoped) {
            const scope = scoped[1].toLowerCase(), q = scoped[2]
            ac.timer = setTimeout(() => loadScopedMention(app, scope, q, mySeq), 45)
            return
        }
        // Level 1b: unscoped `@<query>` cross-category grouped search
        ac.timer = setTimeout(() => loadGlobalMentionSearch(app, raw, mySeq), 70)
        return
    }
    closeAc()
}

export function mount(app) {
    mountedApp = app
    const a = area(), form = $('.pg-compose')
    a.addEventListener('input', () => {
        inputChanged(); recall = null
        clearTimeout(saving)
        const mine = key(app)
        saving = setTimeout(() => { if (key(app) === mine) drafts.set(app, a.value) }, 250)
        updateAc(app)
    })
    a.addEventListener('compositionend', () => updateAc(app))
    a.addEventListener('click', () => updateAc(app))
    a.addEventListener('keydown', (e) => {
        if (e.isComposing || e.keyCode === 229) return // the input method's own Enter and arrows
        if (ac.open && ac.items.length) {
            if (e.key === 'ArrowDown') { e.preventDefault(); moveAc(app, 1); return }
            if (e.key === 'ArrowUp') { e.preventDefault(); moveAc(app, -1); return }
            if (e.key === 'Tab' || (e.key === 'Enter' && !e.shiftKey)) {
                if (ac.index >= 0 && selectable(ac.items[ac.index])) {
                    e.preventDefault(); applyAc(app, ac.index, { insertOnly: e.key === 'Tab' && ac.kind === 'slash' }); return
                }
                if (e.key === 'Tab') { e.preventDefault(); return }
            }
            if (e.key === 'Escape') { e.preventDefault(); closeAc(); return }
        }
        if (e.key === 'Enter' && !e.shiftKey && !e.ctrlKey && !e.metaKey && !e.altKey) {
            e.preventDefault()
            send(app); return
        }
        if ((e.key === 'ArrowUp' || e.key === 'ArrowDown') && !e.shiftKey && !e.ctrlKey && !e.metaKey && !e.altKey && (recall || !a.value)) {
            if (history(app, e.key === 'ArrowUp' ? -1 : 1)) e.preventDefault()
        }
    })
    a.addEventListener('blur', () => { setTimeout(() => { if (document.activeElement !== a) closeAc() }, 120) })
    a.addEventListener('paste', (e) => {
        const files = [...((e.clipboardData && e.clipboardData.files) || [])]
        if (!files.length) return
        e.preventDefault(); attach(app, files)
    })
    form.addEventListener('submit', (e) => { e.preventDefault(); send(app) })
    const picker = form.querySelector('input[type=file]')
    picker.addEventListener('change', () => { attach(app, [...picker.files]); picker.value = '' })
    // files dropped anywhere on the chat
    const zone = $('.pg-chatarea')
    let depth = 0
    const carries = (e) => {
        const dt = e && e.dataTransfer
        if (!dt) return false
        if (dt.types && [...dt.types].includes('Files')) return true
        return Boolean(dt.files && dt.files.length > 0)
    }
    zone.addEventListener('dragenter', (e) => { if (!carries(e)) return; e.preventDefault(); depth++; zone.classList.add('dropping') })
    zone.addEventListener('dragover', (e) => { if (carries(e)) { e.preventDefault(); e.dataTransfer.dropEffect = 'copy' } })
    zone.addEventListener('dragleave', (e) => { if (!carries(e)) return; depth = Math.max(0, depth - 1); if (!depth) zone.classList.remove('dropping') })
    zone.addEventListener('drop', (e) => {
        if (!carries(e)) return
        e.preventDefault(); depth = 0; zone.classList.remove('dropping')
        const files = [...((e.dataTransfer && e.dataTransfer.files) || [])]
        if (files.length) attach(app, files)
        focus()
    })
    // Prevent the browser/WebView from navigating to a local file dropped outside the chat area.
    const preventFileNav = (e) => {
        if (!carries(e) || e.defaultPrevented) return
        e.preventDefault()
        if (e.type === 'dragover' && e.dataTransfer) e.dataTransfer.dropEffect = 'none'
    }
    if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
        window.addEventListener('dragover', preventFileNav)
        window.addEventListener('drop', preventFileNav)
    }
    // a queued message being edited: Enter saves it
    $('.pg-queue').addEventListener('keydown', (e) => {
        if (e.target.tagName !== 'TEXTAREA' || e.isComposing || e.keyCode === 229) return
        if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); queueSave(app) }
    })
}

// The chat that is open changed: its own draft and attachments.
export function show(app) {
    const a = area()
    clearTimeout(saving)
    recall = null
    shown = key(app)
    a.value = drafts.get(app, '')
    inputChanged()
    drawFiles(app)
    loadSlashCommands(app, { force: true })
}
// Before leaving a chat: what is typed is its draft.
export function leave(app) { closeAc(); clearTimeout(saving); if (shown === key(app)) drafts.set(app, area().value); shown = null }

// ── sending ──
const sending = new Set()
let pendingSeq = 0
function restoreFailedDraft(app, origin, originKey, text) {
    if (!text) return
    if (key(app) === originKey && shown === originKey) {
        clearTimeout(saving)
        const a = area()
        const restored = a.value ? `${text}\n${a.value}` : text
        setText(restored)
        drafts.set(origin, restored)
        return
    }
    const kept = drafts.get(origin, '')
    drafts.set(origin, kept ? `${text}\n${kept}` : text)
}

export async function send(app, given, opts = null) {
    closeAc()
    const a = area(), identity = app.identity.id, chat = app.chat
    const origin = { identity: { id: identity }, chat }
    const originKey = `${identity}/${chat}`
    const mine = of(origin)
    const text = (typeof given === 'string' ? given : a.value).trim()
    const explicitFiles = Boolean(opts && Array.isArray(opts.files))
    const skipSlash = Boolean(opts && opts.skipSlash)
    const explicitPlace = opts && Object.prototype.hasOwnProperty.call(opts, 'place')
    const files = explicitFiles ? opts.files.slice() : mine.files.slice()
    if (sending.has(originKey) || (!text && !files.length)) return
    const typed = typeof given !== 'string'
    if (typed && a.disabled) return
    if (typed && shown === null) shown = originKey
    if (!skipSlash && !files.length && text.startsWith('/')) {
        const handled = await tryRunTypedSlash(app, text)
        if (handled) {
            if (typed) {
                if (key(app) === originKey && shown === originKey) {
                    if (a.value.trim() === text) { clearTimeout(saving); a.value = ''; inputChanged(); drafts.set(origin, '') }
                } else if (drafts.get(origin, '').trim() === text) {
                    drafts.set(origin, '')
                }
            }
            return
        }
    }
    // Enter bypasses the submit button. Local actions like /settings still work without a model.
    if (typed && !ready(app)) return
    if (files.some((f) => f.state === 'failed')) return toast(tt('部分附件上传失败，请移除或重试后再发送。', 'An attachment failed to upload. Remove or retry it before sending.'), { error: true })
    if (files.some((f) => f.state === 'uploading')) return toast(tt('附件上传中，请稍候。', 'Attachments are still uploading.'))
    sending.add(originKey)
    const sentFiles = files.slice()
    const q = app.queue && app.queue[chat]
    const isIdle = !(app.busy && app.busy(chat)) && !(q && (q.held || (Array.isArray(q.queued) && q.queued.length > 0)))
    // the main conversation says where with each message; a chat opened on a place works there by itself
    const at = whereOf(app)
    const place = explicitPlace ? (opts.place || null) : (at && at.kind === 'main' && at.place ? at.place : null)
    const toPendingFiles = (list) => list.map((f) => ({
        id: f.id || null,
        name: f.name,
        mime: f.mime || f.type || '',
        type: f.type || f.mime || '',
        size: f.size,
        url: f.url || '',
        ...(f.previewUrl ? { previewUrl: f.previewUrl } : {}),
    }))
    const clientId = `p-${++pendingSeq}-${Date.now()}`
    let pendingAdded = false
    if (typed) {
        if (key(app) === originKey && shown === originKey) {
            clearTimeout(saving)
            a.value = ''
            inputChanged()
            drafts.set(origin, '')
        } else if (drafts.get(origin, '').trim() === text) {
            drafts.set(origin, '')
        }
    }
    if (!explicitFiles && sentFiles.length) {
        mine.files = mine.files.filter((f) => !sentFiles.includes(f))
        if (key(app) === originKey) drawFiles(app)
    }
    if (typeof app.addPending === 'function') {
        const pendingFiles = toPendingFiles(sentFiles)
        app.addPending(chat, {
            event: 'user',
            optimistic: true,
            unread: !isIdle,
            clientId,
            afterSeq: (app.last && app.last[chat]) || 0,
            text,
            serverText: place ? `${text}\n\n(Work in the place ${place}.)` : text,
            time: Date.now() / 1000,
            ...(pendingFiles.length ? { files: pendingFiles } : {}),
        })
        pendingAdded = true
    }
    const isDraftSend = !!(app.isDraft && app.isDraft(chat))
    const draftSpec = isDraftSend ? { ...(app.draft || {}) } : null
    let targetChat = chat
    let r
    try {
        let fileIds = sentFiles.map((f) => f.id).filter(Boolean)
        if (isDraftSend) {
            const created = await agent.newChat(identity, tt('新对话', 'New conversation'), {
                title_source: 'default',
                ...(draftSpec.mode ? { mode: draftSpec.mode } : {}),
                ...(draftSpec.model ? { model: draftSpec.model } : {}),
                ...(draftSpec.effort ? { effort: draftSpec.effort } : {}),
                ...(draftSpec.model_options ? { model_options: draftSpec.model_options } : {}),
                ...(draftSpec.place ? {
                    place: draftSpec.place,
                    ...(draftSpec.isolation ? { isolation: draftSpec.isolation } : {}),
                    ...(draftSpec.base_branch ? { base_branch: draftSpec.base_branch } : {}),
                    ...(draftSpec.worktree_path ? { worktree_path: draftSpec.worktree_path } : {}),
                } : {}),
            })
            if (!created.ok || !created.data || !created.data.chat) {
                if (pendingAdded && app.identity.id === identity && typeof app.dropPending === 'function') app.dropPending(chat, clientId)
                if (!explicitFiles && sentFiles.length) {
                    mine.files = [...sentFiles, ...mine.files]
                    if (key(app) === originKey) drawFiles(app)
                }
                if (typed) restoreFailedDraft(app, origin, originKey, text)
                return said(created, tt('发送失败', 'Failed to send'))
            }
            targetChat = created.data.chat
            if (sentFiles.length) {
                const uploadedIds = []
                const newlyUploaded = []
                for (const item of sentFiles) {
                    if (item.id) { uploadedIds.push(item.id); continue }
                    const up = await uploadFileToChat(identity, targetChat, item)
                    if (!up.ok) {
                        await agent.chatsAct(identity, 'delete', targetChat)
                        for (const u of newlyUploaded) { u.id = null; u.url = null; u.state = 'local' }
                        if (pendingAdded && app.identity.id === identity && typeof app.dropPending === 'function') app.dropPending(chat, clientId)
                        if (!explicitFiles) {
                            mine.files = [...sentFiles, ...mine.files]
                            if (key(app) === originKey) drawFiles(app)
                        }
                        if (typed) restoreFailedDraft(app, origin, originKey, text)
                        return said(up, tt('附件上传失败', 'Attachment upload failed'))
                    }
                    newlyUploaded.push(item)
                    uploadedIds.push(up.id)
                }
                fileIds = uploadedIds
            }
            if (app.identity.id === identity && typeof app.adoptDraft === 'function') {
                app.adoptDraft(targetChat, draftSpec, {
                    clientId: pendingAdded ? clientId : null,
                    ...(sentFiles.length ? { files: toPendingFiles(sentFiles) } : {}),
                })
            }
        }
        r = await agent.say(identity, targetChat, text, {
            ...(place ? { place } : {}),
            ...(fileIds.length ? { files: fileIds } : {}),
            ...(pendingAdded ? { client_id: clientId } : {}),
        })
    } finally {
        sending.delete(originKey)
        if (key(app) === originKey) drawSend(app)
    }
    if (!r.ok) {
        // not sent: remove optimistic bubble and restore words + attachments
        const failOrigin = { identity: { id: identity }, chat: targetChat }
        const failKey = `${identity}/${targetChat}`
        if (pendingAdded && app.identity.id === identity && typeof app.dropPending === 'function') app.dropPending(targetChat, clientId)
        if (!explicitFiles && sentFiles.length) {
            const targetMine = of(failOrigin)
            targetMine.files = [...sentFiles, ...targetMine.files]
            if (key(app) === failKey) drawFiles(app)
        }
        if (typed) restoreFailedDraft(app, failOrigin, failKey, text)
        return said(r, tt('发送失败', 'Failed to send'))
    }
    // When pending/handoff owns the previewUrl, app.js revokes it once the server image loads.
    if (!pendingAdded) {
        for (const f of sentFiles) if (f.previewUrl && typeof URL !== 'undefined' && typeof URL.revokeObjectURL === 'function') URL.revokeObjectURL(f.previewUrl)
    }
    if (clientId && r.data && r.data.queued && app.identity.id === identity && typeof app.markPendingJob === 'function') {
        app.markPendingJob(targetChat, clientId, r.data.queued)
    }
    if (key(app) === `${identity}/${targetChat}` && shown === `${identity}/${targetChat}`) recall = null
    if (isDraftSend && app.refreshList) app.refreshList()
    if (app.kick) app.kick()
    void recordPromptSent()
}

// Up and Down in an empty composer: the messages sent in this chat, the newest first.
function history(app, step) {
    const sent = []
    for (const r of app.records[app.chat] || []) if (r.event === 'user' && r.text && sent[sent.length - 1] !== r.text) sent.push(r.text)
    if (!recall) {
        if (step > 0 || !sent.length) return false
        recall = { at: sent.length, kept: area().value }
    }
    const at = recall.at + step
    if (at < 0) return true
    if (at >= sent.length) { const kept = recall.kept; recall = null; setText(kept); return true }
    const kept = recall.kept
    setText(sent[at])
    recall = { at, kept } // setText does not fire input, so the browsing goes on
    return true
}

// ── attachments ──
const size = (n) => (n < 1024 ? `${n} B` : n < 1048576 ? `${(n / 1024).toFixed(0)} KB` : `${(n / 1048576).toFixed(1)} MB`)
function readFileBase64(file) {
    return new Promise((done, fail) => {
        const reader = new FileReader()
        reader.onload = () => done(String(reader.result).split(',')[1] || '')
        reader.onerror = () => fail(reader.error)
        reader.readAsDataURL(file)
    })
}
async function uploadFileToChat(identity, chat, item) {
    let data
    try {
        data = await readFileBase64(item.file)
    } catch (error) {
        return { ok: false, error: tt('无法读取该文件。', 'Could not read this file.'), fix: String((error && error.message) || '') }
    }
    const r = await agent.attach(identity, chat, { name: item.name, type: item.type, data })
    if (r.ok && r.data && r.data.id) {
        item.state = 'done'
        item.id = r.data.id
        item.url = r.data.url || item.url
        item.mime = r.data.mime || item.mime
        return { ok: true, id: item.id }
    }
    return {
        ok: false,
        status: r.status,
        error: r.status === 404
            ? tt('当前后台版本不支持上传附件。', 'This host version does not support attachments.')
            : (r.error || tt('上传失败', 'Upload failed')),
        fix: r.status === 404
            ? tt('请更新 The Harness 后重试，文件未发送。', 'Update The Harness and try again; the file was not sent.')
            : (r.fix || ''),
    }
}
function attach(app, files) {
    const mine = of(app)
    const isDraft = !!(app.isDraft && app.isDraft())
    for (const file of files) {
        const mime = file.type || 'application/octet-stream'
        const name = file.name || tt('粘贴的图片', 'pasted image')
        const item = { file, name, size: file.size, type: mime, mime, state: isDraft ? 'local' : 'uploading', id: null, url: null,
            previewUrl: isImageAttachment({ name, mime }) && typeof URL !== 'undefined' && typeof URL.createObjectURL === 'function' ? URL.createObjectURL(file) : null }
        mine.files.push(item)
        if (!isDraft) upload(app, item)
    }
    drawFiles(app)
}
async function upload(app, item) {
    const identity = app.identity.id, chat = app.chat, where = key(app)
    item.state = 'uploading'; item.problem = null
    const res = await uploadFileToChat(identity, chat, item)
    if (!res.ok) {
        item.state = 'failed'
        item.problem = { error: res.error, fix: res.fix }
    }
    if (key(app) === where) drawFiles(app)
}
function drawFiles(app) {
    const box = $('.pg-atts'), files = of(app).files
    box.hidden = !files.length
    box.innerHTML = renderAttachments(files, 'composer', { identity: app.identity.id, chat: app.chat })
    drawSend(app)
}
export function attachRemove(app, index) {
    const files = of(app).files, [gone] = files.splice(index, 1)
    if (gone && gone.previewUrl) URL.revokeObjectURL(gone.previewUrl)
    drawFiles(app); focus()
}
export function attachRetry(app, index) { const item = of(app).files[index]; if (!item) return null; const going = upload(app, item); drawFiles(app); return going }
export function attachPreview(app, index) {
    const files = of(app).files
    if (!files.length) return
    const ctx = { identity: app.identity.id, chat: app.chat }
    const items = files.map((f) => ({
        name: f.name || tt('文件', 'file'),
        size: f.size,
        mime: f.mime || f.type || '',
        url: attachmentUrl(f, ctx),
        file: f.file || null,
    }))
    openAttachmentPreview(items, Number(index || 0))
}
export function attachPick() { $('.pg-compose input[type=file]').click() }

// ── inline unread messages (backed by the host queue SSOT; no separate drawer above composer) ──
const queueOf = (app) => app.queue[app.chat] || { held: false, running: null, queued: [] }
export function editingQueueId(app, chat = app && app.chat) {
    if (!app || !app.identity || !chat) return null
    const k = `${app.identity.id}/${chat}`
    const st = state.get(k)
    return (st && st.editing) || null
}
function drawQueue(app) {
    const box = $('.pg-queue'), q = queueOf(app), mine = of(app)
    if (mine.editing && !q.queued.some((m) => m.id === mine.editing)) mine.editing = null // it started, or was removed elsewhere
    if (box) { box.hidden = true; box.innerHTML = ''; box._html = '' }
}
// One change of the queue: the host answers with the queue after it.
async function queueDo(app, action, more) {
    const chat = app.chat
    const r = await agent.queueAct(app.identity.id, chat, action, more)
    if (!r.ok) { said(r); app.kick(); return false }
    if (r.data && Array.isArray(r.data.queued)) app.queue[chat] = r.data
    if (app.chat === chat) {
        drawQueue(app)
        if (typeof app.redrawChat === 'function') app.redrawChat()
    }
    app.kick()
    return true
}
export function queueToggle(app) { queueOpen = !(queueOpen || queueOf(app).held); drawQueue(app) }
export function queueEdit(app, id) {
    of(app).editing = id
    drawQueue(app)
    if (typeof app.redrawChat === 'function') app.redrawChat()
}
export function queueCancel(app) {
    const mine = of(app)
    if (!mine.editing) return false
    mine.editing = null
    drawQueue(app)
    if (typeof app.redrawChat === 'function') app.redrawChat()
    focus()
    return true
}
export async function queueSave(app) {
    const mine = of(app)
    const editor = $('.pg-feed .pe-unread-wrap.editing textarea.unread-edit') || $('.pg-queue textarea')
    if (!mine.editing || !editor) return
    const text = editor.value.trim(), id = mine.editing
    if (!text) return queueRemoveNow(app, id)
    mine.editing = null
    drawQueue(app)
    await queueDo(app, 'edit', { id, text })
    focus()
}
async function queueRemoveNow(app, id) { of(app).editing = null; drawQueue(app); await queueDo(app, 'remove', { id }); focus() }
export const queueRemove = (app, id) => queueDo(app, 'remove', { id })
export const queueNow = (app, id) => queueDo(app, 'send_now', { id })
export const queueResume = (app) => queueDo(app, 'resume')
export async function queueClear(app) {
    const n = queueOf(app).queued.length
    if (!(await confirm({ title: tt(`清空排队的 ${n} 条消息？`, `Clear ${n} queued messages?`), text: tt('这些消息将被移除且不会发送。', 'These messages will be discarded and not sent.'), yes: tt('清空全部', 'Clear all'), danger: true }))) return
    return queueDo(app, 'clear')
}

// Stop the turn at work in this chat (the button, or Esc). Immediately enters the local
// `stopping` state so feedback is instant, prevents duplicate clicks during the grace window,
// and escalates to a clickable Force Stop after FORCE_STOP_MS if teardown has not finished.
export const FORCE_STOP_MS = 3000
let stopEscalateTimer = null

export function stopButtonState(app, now = Date.now()) {
    const chat = app && app.chat
    if (!chat || !app.busy || !app.busy(chat)) return { phase: 'hidden' }
    const stopping = typeof app.isStopping === 'function'
        ? app.isStopping(chat)
        : Boolean((app.stopping && app.stopping[chat]) || ((app.life && app.life.stopping) || []).includes(chat))
    if (!stopping) return { phase: 'ready' }
    const rec = (app.stopping && app.stopping[chat]) || null
    const since = rec && typeof rec.since === 'number' ? rec.since : now
    const forced = Boolean(rec && rec.forced)
    if (!forced && (now - since) >= FORCE_STOP_MS) return { phase: 'force', since }
    return { phase: 'stopping', since, forced }
}

function scheduleStopEscalate(app) {
    clearTimeout(stopEscalateTimer)
    stopEscalateTimer = null
    const st = stopButtonState(app)
    if (st.phase !== 'stopping' || st.forced) return
    const wait = Math.max(50, FORCE_STOP_MS - (Date.now() - st.since) + 20)
    stopEscalateTimer = setTimeout(() => {
        stopEscalateTimer = null
        if (app && app.view === 'chat' && app.busy && app.busy(app.chat)) {
            if (typeof app.drawChat === 'function') app.drawChat(); else draw(app)
        }
    }, wait)
    stopEscalateTimer?.unref?.()
}

export async function stop(app) {
    if (!app.busy(app.chat)) return false
    const chat = app.chat
    const st = stopButtonState(app)
    if (st.phase === 'stopping') return true
    const force = st.phase === 'force'
    const held = queueOf(app).queued.length > 0
    if (typeof app.setStopping === 'function') app.setStopping(chat, true, { forced: force })
    else if (app.stopping) app.stopping[chat] = { since: (app.stopping[chat] && app.stopping[chat].since) || Date.now(), forced: force }
    scheduleStopEscalate(app)
    if (typeof app.drawChat === 'function') app.drawChat(); else draw(app)
    const r = await agent.stop(app.identity.id, chat, held, force)
    if (!r.ok) {
        if (!force) {
            if (typeof app.setStopping === 'function') app.setStopping(chat, false)
            else if (app.stopping) delete app.stopping[chat]
        }
        if (typeof app.drawChat === 'function') app.drawChat(); else draw(app)
        said(r, tt('停止失败', 'Failed to stop'))
        return true
    }
    if (r.data && r.data.held) queueOpen = true
    if (r.data && r.data.stopped === false) {
        if (typeof app.setStopping === 'function') app.setStopping(chat, false)
        else if (app.stopping) delete app.stopping[chat]
        if (typeof app.drawChat === 'function') app.drawChat(); else draw(app)
        toast(tt('当前没有运行中的任务。', 'No task is currently running.'))
    }
    app.kick()
    return true
}

// ── the model of this chat ──
// What can be the model: the model in use and the model list, and (found: true) what the host
// finds on this computer, which takes it a moment (it looks for agents signed in here).
export function hasSources() { return Boolean(sources.read) }
export async function loadSources({ found = false } = {}) {
    const [status, list, here] = await Promise.all([get('/api/app'), get('/api/app/models'), found || !sources.found ? get('/api/app/found') : null])
    sources = { status: status || sources.status, models: list ? list.models || [] : sources.models, found: here || sources.found, read: sources.read || !!list }
    return !!list
}
const chatRow = (app) => app.row()
const entry = (id) => sources.models.find((m) => m.id === id)
const identityModelId = (app) => (app && app.identity && app.identity.model) || ''
const defaultEntry = (app) => models.resolveDefaultEntry(sources.models, sources.status, identityModelId(app))
// A model by its own name; its source is said beside it, never in its place (models.js).
const shownName = (m) => models.modelLabel(m)
const ready = (app, model = current(app)) => {
    if (!sources.read) return true
    if (!model || model.enabled === false) return false
    const llm = (sources.status || {}).llm
    // The host reports readiness of its global model, not a different chat or identity override.
    return !llm || llm.ready !== false || !!(model.id && model.id !== llm.id)
}
const current = (app) => models.resolveChatModel(sources.models, sources.status, {
    chatModel: chatRow(app).model || '',
    identityModel: identityModelId(app),
})

const identityEffort = (app) => (app && app.identity && app.identity.effort) || ''
const identityModelOptions = (app) => (app && app.identity && app.identity.model_options) || null
const globalLlmStatus = () => (sources.status || {}).llm || {}

const effectiveEffortVal = (app, row, m) => {
    const def = defaultEntry(app)
    return models.resolveEffectiveEffort({
        modelEntry: m,
        chatModel: (row && row.model) || '',
        chatEffort: (row && row.effort) || '',
        defaultEntryId: (def && def.id) || '',
        identityEffort: identityEffort(app),
        globalEffort: globalLlmStatus().effort || '',
    })
}
const effortChoiceToSend = (app, row, m, lvl) => {
    if (lvl !== 'default') return lvl
    const def = defaultEntry(app)
    const chatSwitched = !!(row && row.model && def && def.id && row.model !== def.id)
    if (chatSwitched) return null
    const inherited = models.resolveEffectiveEffort({
        modelEntry: m,
        chatModel: (row && row.model) || '',
        chatEffort: '',
        defaultEntryId: (def && def.id) || '',
        identityEffort: identityEffort(app),
        globalEffort: globalLlmStatus().effort || '',
    })
    const efforts = Array.isArray(m && m.efforts) ? m.efforts : []
    const modelDefault = (m && m.effort_default && efforts.includes(m.effort_default)) ? m.effort_default : 'default'
    return inherited && inherited !== modelDefault ? 'default' : null
}

// Model picker aligned with Cursor / Zed ACP / OpenCode / T3 — delegates directly to
// the shared SSOT `models.openModelConfigPopover()` also used by Settings › Models & Profile.
export async function pickModel(app, anchor) {
    if (!sources.models.length && !ready(app)) return onboarding.modelDialog(app, { setDefault: true, after: () => app.refresh() })
    const btn = anchor && document.contains(anchor) ? anchor : $('.pick.model')
    if (sources.read) loadSources({ found: true })
    else if (!(await loadSources({ found: true }))) return said(failed.get('/api/app/models'), tt('无法加载模型列表', 'Failed to load models'))
    const getState = () => {
        const row = chatRow(app), m = current(app), base = defaultEntry(app)
        return {
            modelEntry: m,
            selectedId: (m && m.id) || '',
            defaultId: (base && base.id) || '',
            modelsList: sources.models,
            effort: m ? effectiveEffortVal(app, row, m) : '',
            modelOptions: m ? models.resolveEffectiveModelOptions({
                modelEntry: m,
                chatModel: (row && row.model) || '',
                defaultEntryId: (base && base.id) || '',
                chatOptions: (row && row.model_options) || null,
                identityModel: identityModelId(app),
                identityOptions: identityModelOptions(app),
                globalOptions: globalLlmStatus().model_options || null,
            }) : {},
        }
    }
    return models.openModelConfigPopover(btn, {
        getState,
        side: 'top',
        align: 'start',
        onCatalogModels: (allModels) => { sources.models = allModels },
        onAddProvider: () => { closeMenu(); onboarding.modelDialog(app, { after: () => app.refresh() }) },
        onManage: () => app.openSettings('model'),
        onSelectModel: async (m, allModels) => {
            if (Array.isArray(allModels)) sources.models = allModels
            if (!m) return
            const base = defaultEntry(app)
            await choose(app, base && m.id === base.id ? null : m.id)
        },
        onSelectEffort: async (lvl) => {
            const row = chatRow(app), m = current(app)
            await choose(app, row.model || null, effortChoiceToSend(app, row, m, lvl), row.model_options || null)
        },
        onSelectOption: async (optId, optVal) => {
            const row = chatRow(app)
            const nextOpts = { ...(row.model_options || {}), [optId]: optVal }
            await choose(app, row.model || null, row.effort || null, nextOpts)
        },
    })
}

async function choose(app, id, effort, modelOptions) {
    const row = chatRow(app), chat = app.chat
    const same = (row.model || null) === (id || null)
    if (same && effort === undefined && modelOptions === undefined) return
    // in the middle of a chat a switch costs: ask first (Hermes Desktop: "Switch anyway" / "Keep current model")
    if (!same && (app.records[chat] || []).some((r) => r.event === 'reply')) {
        const go = await confirm({ title: tt('切换当前对话的模型？', 'Switch model for this conversation?'),
            text: tt('下一条消息将由新模型重新读取完整上下文，并按全量输入计费。', 'The new model will re-read the full conversation on the next message at standard input pricing.'),
            yes: tt('仍然切换', 'Switch anyway'), no: tt('保持当前模型', 'Keep current model') })
        if (!go) return
    }
    // effort and model_options belong to the chosen model: switching models starts from the new model's defaults
    const next = entry(id) || defaultEntry(app) || {}
    const level = effort !== undefined ? effort : same ? row.effort : null
    const rawOpts = modelOptions !== undefined ? modelOptions : same ? (row.model_options || null) : null
    const cleanOpts = {}
    if (rawOpts && typeof rawOpts === 'object') {
        const declared = new Map(((next.options) || []).map((o) => [o.id, o]))
        for (const [k, v] of Object.entries(rawOpts)) {
            if (!v || v === 'default') continue
            const opt = declared.get(k)
            if (!declared.size || (opt && (opt.options || []).some((ch) => ch.value === v))) cleanOpts[k] = v
        }
    }
    const effVal = level === 'default' ? 'default' : (level && (next.efforts || []).includes(level) ? level : null)
    const optsVal = Object.keys(cleanOpts).length ? cleanOpts : null
    if (app.isDraft && app.isDraft(chat)) {
        app.updateDraft({ model: id || null, effort: effVal, model_options: optsVal })
        draw(app)
        if (!same) toast(tt(`这个对话现在用 ${shownName(next)}（${models.sourceLabel(next)}）`, `This chat now uses ${shownName(next)} (${models.sourceLabel(next)})`))
        return
    }
    const r = await agent.chatsAct(app.identity.id, 'model', chat, {
        model: id || null,
        effort: effVal,
        model_options: optsVal,
    })
    if (!r.ok) return said(r, tt('切换模型失败', 'Failed to switch model'))
    if (r.data && Array.isArray(r.data.chats)) app.chats = r.data.chats
    draw(app); app.kick()
    if (!same) toast(tt(`当前对话已切换至 ${shownName(next)}（${models.sourceLabel(next)}）`, `Switched to ${shownName(next)} (${models.sourceLabel(next)})`))
}
// How hard this chat's model thinks: the levels that model has, as its source names them.
export function pickEffort(app, anchor) {
    const row = chatRow(app), m = current(app) || {}
    const curEff = effectiveEffortVal(app, row, m) || 'default'
    menu(anchor, [{ head: tt(`思考强度 · ${shownName(m)}`, `Reasoning effort · ${shownName(m)}`) },
        ...['default', ...(m.efforts || [])].map((e) => ({ label: models.effortLabel(e, m), checked: curEff === e, run: () => choose(app, row.model || null, effortChoiceToSend(app, row, m, e), row.model_options || null) }))],
    { side: 'top', align: 'end' })
}
// A model kept before its source was asked what it has (missing efforts/options or legacy Cursor bracket ID):
// the source is asked once, behind the page, and the entry gets its full ACP configOptions.
const told = new Set()
async function describe(app, m) {
    if (!m || !m.id || told.has(m.id)) return
    const isLegacyBracket = /\[[^\[\]]*=[^\[\]]*\]$/.test(String(m.model || ''))
    const needsAgentRefresh = models.isAgent(m) && (!(m.options || []).length || !(m.efforts || []).length || isLegacyBracket)
    if (!needsAgentRefresh && (m.efforts || []).length) return
    told.add(m.id)
    const r = await post('/api/app/models', { action: 'describe', id: m.id })
    if (!r.ok || !r.data || !Array.isArray(r.data.models)) { told.delete(m.id); return }
    const changed = JSON.stringify(r.data.models) !== JSON.stringify(sources.models)
    if (changed) sources.models = r.data.models
    const mig = r.data.migrated
    if (mig && mig.from && mig.to) {
        const row = chatRow(app)
        if (row && row.model === mig.from) {
            if (app.isDraft && app.isDraft()) {
                app.updateDraft({ model: mig.to })
            } else {
                const up = await agent.chatsAct(app.identity.id, 'model', app.chat, {
                    model: mig.to, effort: row.effort || null, model_options: row.model_options || null,
                })
                if (up.ok && up.data && Array.isArray(up.data.chats)) app.chats = up.data.chats
            }
        }
    }
    if (changed || mig) {
        draw(app)
        models.refreshModelConfigPopover()
    }
}

// ── where this chat works ──
// As a session of Claude Code or Codex is opened on a project: a chat the owner started works in
// one place (a project folder, the browser, the desktop), kept with the chat by the host, and for
// a git project either in the folder itself or in an isolated copy of it (a worktree on the
// chat's own branch). The main conversation is not tied to one place: its choice is said with
// each message, and remembered by this window.
const mainWhere = perChat('where')
const placeOf = (app, id) => (app.life.places || []).find((p) => p.id === id) || null
export function isWorkspaceLocked(app) {
    const row = chatRow(app)
    if (!row || row.kind !== 'new') return false
    if (row.workspace_locked) return true
    return (app.records[app.chat] || []).some((r) => r.event === 'user' || r.event === 'reply' || r.event === 'turn_started')
}
export function whereOf(app) {
    const row = chatRow(app)
    if (row.kind === 'new') {
        return {
            kind: 'new',
            place: placeOf(app, row.place) ? row.place : null,
            isolation: row.isolation || null,
            branch: row.branch || '',
            base_branch: row.base_branch || '',
            folder: row.folder || '',
            managed: row.worktree_managed !== false,
            locked: isWorkspaceLocked(app),
        }
    }
    if (row.kind === 'main') { const kept = mainWhere.get(app, ''); return { kind: 'main', place: placeOf(app, kept) ? kept : null, isolation: null, locked: false } }
    return null
}
async function setWhere(app, place, isolation = null, extra = {}) {
    const row = chatRow(app)
    if (row.kind === 'main') { mainWhere.set(app, place || ''); return draw(app) }
    if (isWorkspaceLocked(app)) {
        if (place && app.newProjectChat) return app.newProjectChat(place, isolation, extra)
        return toast(tt('该对话已绑定当前工作空间，请新建对话切换项目', 'This conversation is bound to its workspace; start a new conversation to switch projects'))
    }
    if (app.isDraft && app.isDraft()) {
        const nextPlace = place || null
        const nextIso = nextPlace && isolation === 'worktree' ? 'worktree' : null
        app.updateDraft({
            place: nextPlace,
            isolation: nextIso,
            base_branch: nextIso ? (extra.base_branch || null) : null,
            worktree_path: nextIso ? (extra.worktree_path || null) : null,
        })
        draw(app)
        const p = placeOf(app, nextPlace)
        return toast(!p ? tt('无项目', 'No project')
            : nextIso === 'worktree' ? `${(p.title || p.id).replace(/^folder\s*·\s*/i, '')} · Worktree`
                : (p.title || p.id).replace(/^folder\s*·\s*/i, ''))
    }
    const r = await agent.chatsAct(app.identity.id, 'place', app.chat, {
        place: place || null,
        isolation,
        ...(extra.base_branch ? { base_branch: extra.base_branch } : {}),
        ...(extra.worktree_path ? { worktree_path: extra.worktree_path } : {}),
    })
    if (!r.ok) return said(r, tt('修改失败', 'Failed to update'))
    if (r.data && Array.isArray(r.data.chats)) app.chats = r.data.chats
    draw(app); app.kick()
    const p = placeOf(app, place)
    toast(!p ? tt('无项目', 'No project')
        : isolation === 'worktree' ? `${(p.title || p.id).replace(/^folder\s*·\s*/i, '')} · Worktree`
            : (p.title || p.id).replace(/^folder\s*·\s*/i, ''))
}
const MODES = [
    ['plan', '计划', 'Plan', 'plan', '只读分析与规划', 'Read-only planning'],
    ['ask', '询问', 'Ask', 'shield', '操作前逐项确认', 'Approve edits & commands'],
    ['auto', '自动', 'Auto', 'shield', '工作区自动执行，高风险询问', 'Auto in workspace, ask on high-risk'],
    ['full', '完整权限', 'Full Access', 'bolt', '免审批直接执行', 'Run all actions without prompts'],
]
export function pickMode(app, anchor) {
    const cur = chatRow(app).mode || ((app.values.approvals || {}).mode) || 'auto'
    menu(anchor && document.contains(anchor) ? anchor : $('.pick.mode'), [
        { head: tt('权限模式', 'Permission mode') },
        ...MODES.map(([id, zh, en, icName, subZh, subEn]) => ({
            label: tt(zh, en), sub: tt(subZh, subEn), icon: icName, danger: id === 'full', checked: cur === id,
            run: () => setMode(app, id),
        })),
        '-',
        { label: tt('权限设置…', 'Permissions…'), icon: 'settings', run: () => app.openSettings('permissions') },
    ], { side: 'top', align: 'start', label: tt('权限模式', 'Permission mode') })
}
export function pickWhere(app, anchor, { fromSlash = false } = {}) {
    const at = whereOf(app)
    if (!at) return
    const locked = !!at.locked
    // Started project conversations are immutably bound to their workspace (Codex / Claude Code / Antigravity).
    // Clicking the read-only badge does nothing; `/project` opens a new conversation on the chosen project.
    if (locked && !fromSlash) return
    const places = app.life.places || [], own = at.kind === 'new'
    const projects = places.filter((p) => p.kind === 'folder' || p.kind === 'ssh')
    const others = places.filter((p) => ['browser', 'desktop'].includes(p.kind))
    const clean = (p) => (p.title || p.id).replace(/^folder\s*·\s*/i, '')
    const pick = (placeId, iso = null) => (locked && app.newProjectChat ? app.newProjectChat(placeId, iso) : setWhere(app, placeId, iso))
    const homeWs = at.kind === 'main' ? (app.life && app.life.workspace) : null
    const items = [
        { head: locked ? tt('在新对话打开项目', 'New conversation in project') : tt('项目', 'Project') },
        ...(!locked ? [{ label: homeWs ? tt('个人空间', 'Personal space') : tt('无项目', 'No project'), sub: homeWs ? (homeWs.path || '') : '', checked: !at.place, run: () => setWhere(app, null) }] : []),
        ...projects.flatMap((p) => [
            {
                label: clean(p),
                sub: p.kind === 'ssh' ? `SSH · ${p.target || p.host}:${p.folder || '~'}` : (p.folder || ''),
                icon: p.kind === 'ssh' ? 'server' : 'folder',
                checked: !locked && at.place === p.id && at.isolation !== 'worktree',
                run: () => pick(p.id),
            },
            ...(own && p.kind === 'folder' && p.git ? [{ label: `${clean(p)} · Worktree`, sub: '', icon: 'branch', checked: !locked && at.place === p.id && at.isolation === 'worktree', run: () => pick(p.id, 'worktree') }] : []),
        ]),
        { label: tt('打开本地文件夹…', 'Open local folder…'), icon: 'folderPlus', run: () => openFolder(app) },
        { label: tt('连接 SSH 远程项目…', 'Connect SSH project…'), icon: 'server', run: () => openSshProject(app) },
        ...(!locked && others.length ? [{ head: tt('环境', 'Places') }] : []),
        ...(!locked ? others.map((p) => ({ label: p.title || p.id, icon: p.kind === 'browser' ? 'browser' : 'terminal', checked: at.place === p.id, run: () => setWhere(app, p.id) })) : []),
    ]
    menu(anchor && document.contains(anchor) ? anchor : $('.pick.where'), items, { side: 'top', align: 'start', label: tt('项目', 'Project'), filter: projects.length > 8 ? tt('搜索项目', 'Find project') : '' })
}

export async function pickWorktree(app, anchor) {
    const at = whereOf(app)
    if (!at || !at.place || at.kind !== 'new') return
    const p = placeOf(app, at.place)
    if (!p || p.kind !== 'folder' || !p.git) return
    const trigger = anchor && document.contains(anchor) ? anchor : ($('.pick.wt:not([hidden])') || $('.sb-branch') || $('.pick.where'))
    const wtChat = app.isDraft && app.isDraft() ? 'main' : app.chat
    const info = (await agent.worktree(app.identity.id, wtChat, { action: 'list', place: at.place })) || {}
    const locked = !!(info.workspace_locked || at.locked)
    const branches = Array.isArray(info.branches) ? info.branches : []
    const worktrees = Array.isArray(info.worktrees) ? info.worktrees : []
    const secondaryWts = worktrees.filter((w) => !w.main)
    const curPath = (info.root || at.folder || '').toLowerCase()
    const items = []

    if (!locked) {
        const isManagedWt = at.isolation === 'worktree' && at.managed !== false
        items.push({ head: tt('工作空间', 'Workspace') })
        items.push({
            label: tt('本地目录', 'Local'),
            sub: info.current_branch ? `${info.current_branch}` : (p.folder || ''),
            icon: 'folder',
            checked: at.isolation !== 'worktree',
            run: () => setWhere(app, at.place, null),
        })
        items.push({
            label: tt('新建隔离 Worktree', 'New worktree'),
            sub: info.current_branch ? `${tt('基于', 'from')} ${info.current_branch}` : '',
            icon: 'branch',
            checked: isManagedWt && !at.base_branch,
            run: () => setWhere(app, at.place, 'worktree'),
        })
        const otherBranches = branches.filter((b) => b && b !== info.current_branch && !b.startsWith('harness/'))
        if (otherBranches.length) {
            items.push({ head: tt('基于其他分支新建 Worktree', 'New worktree from branch') })
            for (const b of otherBranches) {
                items.push({
                    label: b,
                    icon: 'branch',
                    checked: isManagedWt && at.base_branch === b,
                    run: () => setWhere(app, at.place, 'worktree', { base_branch: b }),
                })
            }
        }
        if (secondaryWts.length) {
            items.push({ head: tt('已有 Worktree', 'Existing worktrees') })
            for (const wt of secondaryWts) {
                const isThis = at.isolation === 'worktree' && curPath && String(wt.path || '').toLowerCase() === curPath
                items.push({
                    label: wt.name || wt.branch || wt.path,
                    sub: wt.branch || wt.path,
                    icon: 'branch',
                    checked: isThis,
                    run: () => setWhere(app, at.place, 'worktree', { worktree_path: wt.path }),
                })
            }
        }
    } else if (at.isolation === 'worktree') {
        const metaLine = [info.ahead ? `+${info.ahead}` : '', info.dirty ? tt(`${info.dirty} 项未提交`, `${info.dirty} uncommitted`) : ''].filter(Boolean).join(' · ')
        items.push({ head: `Worktree · ${info.branch || at.branch || ''}${metaLine ? ` (${metaLine})` : ''}` })
        if (info.base_branch) {
            items.push({
                label: tt(`合并到 ${info.base_branch}`, `Merge into ${info.base_branch}`),
                icon: 'branch',
                run: async () => {
                    const r = await agent.worktreeAct(app.identity.id, app.chat, 'merge')
                    if (!r.ok) return said(r, tt('合并失败', 'Merge failed'))
                    toast(tt(`已合并到 ${info.base_branch}`, `Merged into ${info.base_branch}`))
                    app.kick()
                },
            })
        }
        if (info.root || at.folder) {
            items.push({
                label: tt('打开 Worktree 目录', 'Open worktree folder'),
                icon: 'folder',
                run: async () => {
                    const r = await post('/api/app/open_path', { path: info.root || at.folder })
                    if (!r.ok) said(r)
                },
            })
        }
        if (info.managed !== false && at.managed !== false) {
            items.push({
                label: tt('丢弃 Worktree', 'Discard worktree'),
                icon: 'trash',
                danger: true,
                run: async () => {
                    if (!(await confirm({
                        title: tt('丢弃该 Worktree？', 'Discard this worktree?'),
                        text: tt('隔离工作目录与分支将被删除，无法恢复。', 'The isolated directory and its branch will be permanently deleted.'),
                        yes: tt('丢弃', 'Discard'),
                        danger: true,
                    }))) return
                    const r = await agent.worktreeAct(app.identity.id, app.chat, 'discard')
                    if (!r.ok) return said(r, tt('丢弃失败', 'Discard failed'))
                    await app.refreshList()
                    draw(app)
                    toast(tt('已丢弃 Worktree', 'Worktree discarded'))
                },
            })
        }
        items.push('-')
        items.push({
            label: tt('新建 Worktree 对话', 'New worktree conversation'),
            icon: 'plus',
            run: () => app.newProjectChat && app.newProjectChat(at.place, 'worktree'),
        })
    } else {
        items.push({ head: `${info.current_branch || tt('本地目录', 'Local')}` })
        items.push({
            label: tt('新建 Worktree 对话', 'New worktree conversation'),
            icon: 'branch',
            run: () => app.newProjectChat && app.newProjectChat(at.place, 'worktree'),
        })
        if (secondaryWts.length) {
            items.push({ head: tt('在已有 Worktree 新建对话', 'New conversation in worktree') })
            for (const wt of secondaryWts) {
                items.push({
                    label: wt.name || wt.branch || wt.path,
                    sub: wt.branch || wt.path,
                    icon: 'branch',
                    run: () => app.newProjectChat && app.newProjectChat(at.place, 'worktree', { worktree_path: wt.path }),
                })
            }
        }
    }

    menu(trigger, items, { side: 'top', align: 'start', label: tt('工作空间与 Worktree', 'Workspace & Worktree'), filter: items.length > 10 ? tt('搜索分支或 Worktree…', 'Filter branches or worktrees…') : '' })
}

export async function openSshProject(app, { then, initialHost = '', initialPort = null, initialPath = '', skipHostStep = false } = {}) {
    const got = (await get('/api/app/ssh_hosts')) || {}
    const hosts = Array.isArray(got.hosts) ? got.hosts : []
    const targetOf = (h) => {
        const base = [h.user ? `${h.user}@` : '', h.hostname || h.host, h.port ? `:${h.port}` : ''].join('')
        return h.proxy_jump ? `${base} via ${h.proxy_jump}` : base
    }
    const d = dialog(`<div class="ssh-dlg-head"><h5>${tt('连接 SSH 主机', 'Connect to Host')}</h5>${ic('close', tt('关闭', 'Close'), { act: 'ssh-close', cls: 'ssh-x' })}</div><div data-ssh-body></div>`)
    const bodyEl = d.querySelector('[data-ssh-body]')
    const closeBtn = d.querySelector('.ssh-x')
    if (closeBtn) closeBtn.onclick = closeDialog

    const parseHostInput = (raw, explicitPort) => {
        let host = String(raw || '').trim()
        let port = explicitPort || null
        const v6 = host.match(/^\[([^\]]+)\]:(\d{1,5})$/)
        if (v6) { host = v6[1]; port = Number(v6[2]) }
        else if (host.includes(':') && host.indexOf(':') === host.lastIndexOf(':')) {
            const [h, p] = host.split(':')
            if (/^\d{1,5}$/.test(p)) { host = h.trim(); port = Number(p) }
        }
        return { host, port }
    }

    const finishOpenFolder = async (spec, remoteDir, resEl, btnEl) => {
        if (btnEl) btnEl.disabled = true
        if (resEl) resEl.innerHTML = `<span class="spin"></span>${tt('正在打开远程目录…', 'Opening remote folder…')}`
        const r = await agent.places(app.identity.id, {
            action: 'ssh',
            host: spec.target || spec.host,
            folder: remoteDir || '~',
            ...(spec.port ? { port: spec.port } : {}),
        })
        if (!r.ok) {
            if (btnEl) btnEl.disabled = false
            if (resEl) resEl.innerHTML = `<span class="c-failed">✕ ${esc(r.error)}</span>${r.fix ? `<small class="fix">${esc(r.fix)}</small>` : ''}`
            return
        }
        closeDialog()
        await app.refresh()
        if (then) return then(r.data.place)
        const cur = chatRow(app)
        if (cur && cur.kind === 'new' && !(app.records[app.chat] || []).length) return setWhere(app, r.data.place)
        return app.newProjectChat ? app.newProjectChat(r.data.place) : setWhere(app, r.data.place)
    }

    // Step 2 (Cursor Remote-SSH "Open Folder"): browse arbitrary remote paths (/pfs/..., ~, /, symlinks)
    const renderFolderStep = (probeData) => {
        const spec = probeData.spec || {}
        const target = spec.target || spec.host || ''
        const port = spec.port || null
        const home = probeData.home || '~'
        const recent = Array.isArray(probeData.recent_folders) ? probeData.recent_folders : []
        const sysMeta = [probeData.os, probeData.arch].filter(Boolean).join(' · ')
        const titleEl = d.querySelector('.ssh-dlg-head h5')
        if (titleEl) titleEl.textContent = `${tt('打开远程目录', 'Open Remote Folder')} · ${target}`

        bodyEl.innerHTML = `<div class="ssh-sub-row">
  <span class="ssh-meta">${esc(sysMeta || target)}</span>
  <button type="button" class="btn quiet" data-ssh-change>${tt('切换主机', 'Change host')}</button>
</div>
<div class="ssh-nav">
  <input class="field ssh-dir-input" data-ssh-dir spellcheck="false" value="${esc(initialPath || home)}" placeholder="/path/to/project">
  <button type="button" class="btn quiet" data-ssh-go>${tt('前往', 'Go')}</button>
  <button type="button" class="btn quiet" data-ssh-hidden aria-pressed="false" title="${tt('显示隐藏目录', 'Show hidden folders')}">.*</button>
</div>
<div class="ssh-crumbs" data-ssh-crumbs></div>
${recent.length ? `<div class="ssh-recent" data-ssh-recent>${recent.map((p) => `<button type="button" class="ssh-crumb" data-jump="${esc(p)}" title="${esc(p)}">${esc(p.split('/').filter(Boolean).pop() || p)}</button>`).join('')}</div>` : ''}
<div class="ssh-list" role="listbox" aria-label="${tt('远程目录', 'Remote folders')}" data-ssh-dirs></div>
<div class="row ssh-foot">
  <span class="res" role="status"></span>
  <button type="button" class="btn quiet" data-ssh-cancel>${tt('取消', 'Cancel')}</button>
  <button type="button" class="btn" data-ssh-open data-default>${tt('打开此目录', 'Open Folder')}</button>
</div>`

        const dirInput = bodyEl.querySelector('[data-ssh-dir]')
        const crumbsEl = bodyEl.querySelector('[data-ssh-crumbs]')
        const dirsEl = bodyEl.querySelector('[data-ssh-dirs]')
        const resEl = bodyEl.querySelector('.res')
        const openBtn = bodyEl.querySelector('[data-ssh-open]')
        const hiddenBtn = bodyEl.querySelector('[data-ssh-hidden]')
        let currentPath = initialPath || home
        let selectedPath = ''
        let showHidden = false
        let reqSeq = 0

        const renderCrumbs = (absPath) => {
            const posix = String(absPath || '/').replace(/\\/g, '/')
            const norm = posix.replace(/\/+$/, '') || '/'
            const isWin = /^[A-Za-z]:/.test(norm)
            const segs = norm === '/' ? [] : norm.split('/').filter(Boolean)
            const homeNorm = String(home || '~').replace(/\\/g, '/').replace(/\/+$/, '')
            const parts = [
                `<button type="button" class="ssh-crumb${norm === homeNorm ? ' on' : ''}" data-crumb="${esc(home)}">~</button>`,
                ...(isWin ? [] : [`<button type="button" class="ssh-crumb${norm === '/' ? ' on' : ''}" data-crumb="/">/</button>`]),
            ]
            let acc = ''
            for (let i = 0; i < segs.length; i++) {
                const s = segs[i]
                acc = isWin ? (i === 0 ? `${s}/` : `${acc.replace(/\/$/, '')}/${s}`) : `${acc}/${s}`
                const cmp = acc.replace(/\/+$/, '')
                parts.push(`<button type="button" class="ssh-crumb${cmp === norm ? ' on' : ''}" data-crumb="${esc(acc)}">${esc(s)}</button>`)
            }
            crumbsEl.innerHTML = parts.join('')
            crumbsEl.querySelectorAll('[data-crumb]').forEach((b) => {
                b.onclick = () => loadDir(b.dataset.crumb)
            })
        }

        const loadDir = async (targetPath) => {
            const mySeq = ++reqSeq
            selectedPath = ''
            resEl.innerHTML = ''
            dirsEl.innerHTML = `<div class="ssh-empty"><span class="spin"></span>${tt('正在读取远程目录…', 'Loading…')}</div>`
            const r = await post('/api/app/ssh_browse', {
                host: target,
                ...(port ? { port } : {}),
                path: targetPath || '~',
                hidden: showHidden,
            })
            if (mySeq !== reqSeq) return
            if (!r.ok || !r.data) {
                dirsEl.innerHTML = `<div class="ssh-empty c-failed">✕ ${esc(r.error || tt('无法读取目录', 'Cannot read folder'))}</div>`
                return
            }
            currentPath = r.data.path || targetPath
            dirInput.value = currentPath
            renderCrumbs(currentPath)
            const folders = Array.isArray(r.data.folders) ? r.data.folders : []
            const rows = []
            if (r.data.parent) {
                rows.push(`<button type="button" class="ssh-row" data-up="${esc(r.data.parent)}">${icon('left', 14)}<span class="ssh-alias">..</span></button>`)
            }
            for (const f of folders) {
                const badges = [
                    f.symlink ? `<span class="ssh-badge link">→</span>` : '',
                    f.git ? `<span class="ssh-badge git">git</span>` : '',
                ].join('')
                rows.push(`<button type="button" class="ssh-row" role="option" aria-selected="false" data-dir="${esc(f.path)}">${icon('folder', 14)}<span class="ssh-alias">${esc(f.name)}</span>${badges}</button>`)
            }
            dirsEl.innerHTML = rows.length ? rows.join('') : `<div class="ssh-empty">${tt('此目录下没有子文件夹', 'No subfolders')}</div>`
            const upBtn = dirsEl.querySelector('[data-up]')
            if (upBtn) upBtn.onclick = () => loadDir(upBtn.dataset.up)
            dirsEl.querySelectorAll('[data-dir]').forEach((b) => {
                b.onclick = () => {
                    selectedPath = b.dataset.dir
                    dirInput.value = selectedPath
                    dirsEl.querySelectorAll('[data-dir]').forEach((x) => {
                        const on = x === b
                        x.classList.toggle('on', on)
                        x.setAttribute('aria-selected', String(on))
                    })
                }
                b.ondblclick = () => loadDir(b.dataset.dir)
            })
        }

        bodyEl.querySelector('[data-ssh-change]').onclick = () => renderHostStep(target)
        bodyEl.querySelector('[data-ssh-cancel]').onclick = closeDialog
        bodyEl.querySelector('[data-ssh-go]').onclick = () => loadDir(dirInput.value.trim() || '~')
        dirInput.onkeydown = (e) => {
            if (e.key === 'Enter') { e.preventDefault(); loadDir(dirInput.value.trim() || '~') }
        }
        hiddenBtn.onclick = () => {
            showHidden = !showHidden
            hiddenBtn.setAttribute('aria-pressed', String(showHidden))
            hiddenBtn.classList.toggle('on', showHidden)
            loadDir(currentPath)
        }
        bodyEl.querySelectorAll('[data-jump]').forEach((b) => { b.onclick = () => loadDir(b.dataset.jump) })
        openBtn.onclick = () => finishOpenFolder(spec, dirInput.value.trim() || selectedPath || currentPath, resEl, openBtn)
        loadDir(currentPath)
        dirInput.focus()
    }

    // Step 1 (Cursor Remote-SSH "Connect to Host"): pick ~/.ssh/config host or enter user@host[:port], probe connectivity first
    const renderHostStep = (prefill = '') => {
        const titleEl = d.querySelector('.ssh-dlg-head h5')
        if (titleEl) titleEl.textContent = tt('连接 SSH 主机', 'Connect to Host')
        bodyEl.innerHTML = `<div class="ssh-top-row">
  <input class="field ssh-input" data-ssh-host autofocus spellcheck="false" value="${esc(prefill)}" placeholder="user@host[:port]">
  <button type="button" class="btn ssh-connect" data-default>${tt('连接', 'Connect')}</button>
</div>
${hosts.length ? `<div class="ssh-list-head"><span>SSH Config</span><small data-ssh-count>${hosts.length}</small></div>
<div class="ssh-list" role="listbox" aria-label="SSH Config" data-ssh-list></div>` : `<div class="ssh-empty">${tt('~/.ssh/config 中无主机', 'No hosts in ~/.ssh/config')}</div>`}
<div class="row ssh-foot"><span class="res" role="status"></span></div>`

        const hostEl = bodyEl.querySelector('[data-ssh-host]')
        const listEl = bodyEl.querySelector('[data-ssh-list]')
        const countEl = bodyEl.querySelector('[data-ssh-count]')
        const res = bodyEl.querySelector('.res')
        const ok = bodyEl.querySelector('[data-default]')
        let activeIdx = -1
        let filtered = hosts.slice()

        const renderList = () => {
            if (!listEl) return
            const q = hostEl.value.trim().toLowerCase()
            filtered = q ? hosts.filter((h) => `${h.host} ${h.hostname || ''} ${h.user || ''} ${h.proxy_jump || ''}`.toLowerCase().includes(q)) : hosts.slice()
            if (countEl) countEl.textContent = String(filtered.length)
            if (!filtered.length) {
                listEl.innerHTML = `<div class="ssh-empty">${esc(tt('无匹配主机', 'No matching host'))}</div>`
                activeIdx = -1
                return
            }
            if (activeIdx >= filtered.length) activeIdx = 0
            listEl.innerHTML = filtered.map((h, i) => {
                const tgt = targetOf(h)
                const sub = tgt && tgt !== h.host ? `<span class="ssh-target">${esc(tgt)}</span>` : ''
                return `<button type="button" class="ssh-row${i === activeIdx ? ' on' : ''}" role="option" aria-selected="${i === activeIdx}" data-ssh-i="${i}">${icon('terminal', 15)}<span class="ssh-alias">${esc(h.host)}</span>${sub}</button>`
            }).join('')
            listEl.querySelectorAll('[data-ssh-i]').forEach((b) => {
                b.onclick = () => {
                    const idx = +b.dataset.sshI
                    const h = filtered[idx]
                    if (!h) return
                    activeIdx = idx
                    hostEl.value = h.host
                    listEl.querySelectorAll('[data-ssh-i]').forEach((x) => x.classList.toggle('on', x === b))
                    hostEl.focus()
                }
                b.ondblclick = () => {
                    const h = filtered[+b.dataset.sshI]
                    if (!h) return
                    hostEl.value = h.host
                    probeAndAdvance()
                }
            })
        }

        const probeAndAdvance = async (fresh = false) => {
            const parsed = parseHostInput(hostEl.value, initialHost && hostEl.value.trim() === initialHost ? initialPort : null)
            if (!parsed.host) {
                res.innerHTML = `<span class="c-failed">✕ ${tt('请输入 SSH 主机地址或别名', 'Enter an SSH host or alias')}</span>`
                hostEl.focus()
                return
            }
            ok.disabled = true
            res.innerHTML = `<span class="spin"></span>${tt('正在连接主机…', 'Connecting…')}`
            const r = await post('/api/app/ssh_probe', {
                host: parsed.host,
                ...(parsed.port ? { port: parsed.port } : {}),
                ...(fresh ? { fresh: true } : {}),
                identity: app.identity.id,
            })
            ok.disabled = false
            if (r.ok && r.data && r.data.ok) {
                renderFolderStep(r.data)
                return
            }
            const needsTermAuth = r.code === 'host_key_unknown' || r.code === 'auth_required'
            res.innerHTML = `<span class="c-failed">✕ ${esc(r.error || tt('连接失败', 'Connection failed'))}</span>`
                + (r.fix ? `<small class="fix">${esc(r.fix)}</small>` : '')
                + (needsTermAuth ? `<div class="ssh-auth-acts"><button type="button" class="btn quiet" data-ssh-auth>${tt('在终端中认证', 'Authenticate in Terminal')}</button><button type="button" class="btn quiet" data-ssh-retry>${tt('重试', 'Retry')}</button></div>` : '')
            const authBtn = res.querySelector('[data-ssh-auth]')
            if (authBtn) authBtn.onclick = () => {
                if (app.openSshAuthTerminal) app.openSshAuthTerminal({ host: parsed.host, target: parsed.host, port: parsed.port })
            }
            const retryBtn = res.querySelector('[data-ssh-retry]')
            if (retryBtn) retryBtn.onclick = () => probeAndAdvance(true)
        }

        hostEl.oninput = () => { activeIdx = -1; renderList() }
        hostEl.onkeydown = (e) => {
            if (e.key === 'ArrowDown' && filtered.length) {
                e.preventDefault()
                activeIdx = (activeIdx + 1) % filtered.length
                hostEl.value = filtered[activeIdx].host
                renderList()
                const el = listEl && listEl.querySelector(`[data-ssh-i="${activeIdx}"]`)
                if (el) el.scrollIntoView({ block: 'nearest' })
            } else if (e.key === 'ArrowUp' && filtered.length) {
                e.preventDefault()
                activeIdx = (activeIdx - 1 + filtered.length) % filtered.length
                hostEl.value = filtered[activeIdx].host
                renderList()
                const el = listEl && listEl.querySelector(`[data-ssh-i="${activeIdx}"]`)
                if (el) el.scrollIntoView({ block: 'nearest' })
            } else if (e.key === 'Enter') {
                e.preventDefault(); probeAndAdvance()
            }
        }
        ok.onclick = () => probeAndAdvance()
        renderList()
        hostEl.focus()
        if (skipHostStep && prefill) probeAndAdvance()
    }

    renderHostStep(initialHost)
}
// "Open folder": tries the native OS folder dialog first when available; falls back to the
// built-in folder browser (for remote browsers, headless sessions, or Linux without zenity).
export async function openFolder(app, { then } = {}) {
    const now = placeOf(app, (whereOf(app) || {}).place)
    const initial = now && now.folder ? now.folder.replace(/[\\/][^\\/]+[\\/]?$/, '') : ''
    const onOpened = (place) => {
        if (then) return then(place)
        const cur = chatRow(app)
        if (cur && cur.kind === 'new' && !(app.records[app.chat] || []).length) return setWhere(app, place)
        return app.newProjectChat ? app.newProjectChat(place) : setWhere(app, place)
    }
    if (!window.__HARNESS_NO_NATIVE_DIALOG && !navigator.webdriver) {
        const picked = await post('/api/app/pick_folder', initial ? { initial } : {})
        if (picked.ok && picked.data && picked.data.supported) {
            if (picked.data.cancelled || !picked.data.path) return
            const r = await agent.places(app.identity.id, { action: 'project', folder: picked.data.path })
            if (!r.ok) return said(r)
            await app.refresh()
            return onOpened(r.data.place)
        }
    }
    const d = dialog(`<h5>${tt('打开文件夹', 'Open folder')}</h5>
<label><span>${tt('路径', 'Path')}</span><input class="field" data-path spellcheck="false" autocomplete="off" aria-label="${tt('文件夹路径', 'Folder path')}"></label>
<div class="picks folders" data-list role="listbox" aria-label="${tt('子文件夹', 'Subfolders')}"></div>

<div class="row"><span class="res" role="status"></span><button type="button" class="btn quiet" data-no>${tt('取消', 'Cancel')}</button><button type="button" class="btn" data-default>${tt('打开此文件夹', 'Open folder')}</button></div>`)
    const path = d.querySelector('[data-path]'), list = d.querySelector('[data-list]'), res = d.querySelector('.res'), ok = d.querySelector('[data-default]')
    d.querySelector('[data-no]').onclick = closeDialog
    let showSeq = 0
    const show = async (where) => {
        const mine = ++showSeq
        const got = await get('/api/app/folders', where ? { path: where } : {})
        if (!d.isConnected || mine !== showSeq) return
        if (!got) { const why = failed.get('/api/app/folders') || {}; res.innerHTML = `<span class="c-failed">✕ ${esc(why.error || tt('无法读取该文件夹', 'Could not read folder'))}</span>${why.fix ? `<small class="fix">${esc(why.fix)}</small>` : ''}`; return }
        res.innerHTML = ''
        path.value = got.path
        const rows = [...(got.parent ? [{ name: '..', path: got.parent, up: true }] : (got.roots || []).filter((r) => r !== got.path).map((r) => ({ name: r, path: r, up: true }))), ...got.folders]
        list.innerHTML = rows.map((f) => `<button type="button" class="opt" role="option" data-go="${esc(f.path)}">${icon(f.up ? 'up' : 'folder', 14)}<b>${esc(f.up && f.name === '..' ? tt('上一级', 'Up one level') : f.name)}</b>${f.git ? `<em>git</em>` : ''}</button>`).join('') || `<p class="note">${tt('暂无子文件夹', 'No subfolders')}</p>`
        list.scrollTop = 0
        ok.textContent = got.git ? tt('打开此文件夹（Git 项目）', 'Open folder (Git repository)') : tt('打开此文件夹', 'Open folder')
    }
    list.onclick = (e) => { const b = e.target.closest('[data-go]'); if (b) show(b.dataset.go) }
    list.onkeydown = (e) => {
        const all = [...list.querySelectorAll('[data-go]')], i = all.indexOf(document.activeElement)
        if (e.key === 'ArrowDown' && all[i + 1]) { e.preventDefault(); all[i + 1].focus() }
        else if (e.key === 'ArrowUp') { e.preventDefault(); (all[i - 1] || path).focus() }
    }
    path.onkeydown = (e) => {
        if (e.key === 'Enter') { e.preventDefault(); e.stopPropagation(); show(path.value.trim()) }
        else if (e.key === 'ArrowDown' && list.querySelector('[data-go]')) { e.preventDefault(); list.querySelector('[data-go]').focus() }
    }
    ok.onclick = async () => {
        ok.disabled = true
        res.innerHTML = `<span class="spin"></span>${tt('正在连接项目…', 'Connecting project…')}`
        const r = await agent.places(app.identity.id, { action: 'project', folder: path.value.trim() })
        if (!r.ok) { ok.disabled = false; res.innerHTML = `<span class="c-failed">✕ ${esc(r.error)}</span>${r.fix ? `<small class="fix">${esc(r.fix)}</small>` : ''}`; return }
        closeDialog()
        await app.refresh()
        return onOpened(r.data.place)
    }
    // it opens beside the project this chat is on, else in the home folder
    await show(initial)
    path.focus(); path.select()
}

// ── what the composer shows of the chat's state ──
function drawSend(app, usable = ready(app)) {
    const a = area(), button = $('.pg-compose .send'), files = of(app).files
    button.disabled = a.disabled || sending.has(key(app)) || !usable || (!a.value.trim() && !files.length)
        || files.some((f) => f.state === 'uploading' || f.state === 'failed')
}

export function draw(app) {
    const row = chatRow(app), a = area()
    if (!a) return
    const busy = app.busy(app.chat)
    const modeBtn = $('.pick.mode')
    if (modeBtn) {
        const curMode = row.mode || ((app.values.approvals || {}).mode) || 'auto'
        const mInfo = MODES.find((x) => x[0] === curMode) || MODES[2]
        const mHtml = `${icon(mInfo[3], 13)}<span>${esc(tt(mInfo[1], mInfo[2]))}</span>`
        if (modeBtn._html !== mHtml) { modeBtn.innerHTML = mHtml; modeBtn._html = mHtml }
        modeBtn.classList.toggle('mode-plan', curMode === 'plan')
        modeBtn.classList.toggle('mode-ask', curMode === 'ask')
        modeBtn.classList.toggle('mode-full', curMode === 'full')
        modeBtn.classList.toggle('own', curMode !== 'auto')
    }
    const where = $('.pick.where'), wtBtn = $('.pick.wt'), at = whereOf(app)
    where.hidden = !at
    if (wtBtn) wtBtn.hidden = true
    if (at) {
        const p = placeOf(app, at.place)
        const homeWs = (at.kind === 'main' && !p) ? (app.life && app.life.workspace) : null
        const locked = !!at.locked
        const name = p ? (p.title || p.id).replace(/^folder\s*·\s*/i, '') : ''
        const showWtPicker = !!(at.kind === 'new' && !locked && p && p.kind === 'folder' && p.git)
        const label = !p ? (homeWs ? tt('个人空间', 'Personal space') : tt('无项目', 'No project'))
            : (!showWtPicker && at.isolation === 'worktree') ? `${name} · Worktree` : name
        const html = `${icon(p ? (!showWtPicker && at.isolation === 'worktree' ? 'branch' : ({ folder: 'folder', ssh: 'server', browser: 'browser', desktop: 'terminal' })[p.kind] || 'folder') : 'folder', 13)}<span>${esc(label)}</span>`
        if (where._html !== html) { where.innerHTML = html; where._html = html }
        where.classList.toggle('own', !!p)
        where.classList.toggle('is-locked', locked)
        where.disabled = locked
        where.dataset.tip = !p
            ? (homeWs ? `${homeWs.path} (${homeWs.used_mb} / ${homeWs.quota_mb > 0 ? `${homeWs.quota_mb} MB` : '∞'})` : tt('项目', 'Project'))
            : p.kind === 'ssh' ? `SSH · ${p.target || p.host}:${p.folder || '~'}`
                : at.isolation === 'worktree' ? `Worktree · ${at.folder || at.branch || ''}`
                    : p.folder || name
        if (wtBtn && showWtPicker) {
            wtBtn.hidden = false
            const wtLabel = at.isolation === 'worktree' ? 'Worktree' : tt('本地', 'Local')
            const wtHtml = `${icon(at.isolation === 'worktree' ? 'branch' : 'terminal', 12)}<span>${esc(wtLabel)}</span>`
            if (wtBtn._html !== wtHtml) { wtBtn.innerHTML = wtHtml; wtBtn._html = wtHtml }
            wtBtn.classList.toggle('own', at.isolation === 'worktree')
            wtBtn.dataset.tip = at.isolation === 'worktree' ? (at.folder || at.branch || 'Worktree') : tt('本地目录 / Worktree', 'Local / Worktree')
        }
    }
    a.disabled = row.kind === 'earlier'
    a.placeholder = row.kind === 'earlier' ? tt('只读对话', 'Read-only') : busy ? tt('继续补充…', 'Add a follow-up…') : tt('输入消息，@ 引用上下文，/ 调起命令…', 'Ask anything, @ to mention, / for actions…')
    const stopBtn = $('.pg-compose .stop')
    const stopSt = stopButtonState(app)
    stopBtn.hidden = stopSt.phase === 'hidden'
    stopBtn.classList.toggle('is-stopping', stopSt.phase === 'stopping')
    stopBtn.classList.toggle('is-force', stopSt.phase === 'force')
    stopBtn.disabled = stopSt.phase === 'stopping'
    if (stopBtn._phase !== stopSt.phase) {
        stopBtn._phase = stopSt.phase
        stopBtn.innerHTML = stopSt.phase === 'stopping'
            ? '<span class="spin" aria-hidden="true"></span>'
            : icon('stop')
    }
    const stopTip = stopSt.phase === 'stopping'
        ? tt('正在停止…', 'Stopping…')
        : stopSt.phase === 'force'
            ? tt('强制停止', 'Force stop')
            : tt('停止', 'Stop')
    stopBtn.dataset.tip = stopTip
    stopBtn.setAttribute('aria-label', stopTip)
    stopBtn.dataset.keys = stopSt.phase === 'stopping' ? '' : 'Esc'
    if (stopSt.phase === 'stopping' && !stopSt.forced) scheduleStopEscalate(app)
    else if (stopSt.phase === 'hidden' || stopSt.phase === 'ready') { clearTimeout(stopEscalateTimer); stopEscalateTimer = null }
    const sendButton = $('.pg-compose .send')
    sendButton.dataset.tip = busy ? tt('排队发送', 'Queue message') : tt('发送', 'Send')
    sendButton.setAttribute('aria-label', sendButton.dataset.tip)
    // until the models were read once, nothing is said about them (a host that does not answer is not "no model")
    const model = $('.pick.model'), m = current(app), usable = ready(app, m)
    drawSend(app, usable)
    if (!sources.read) {
        model._html = ''
        model.textContent = tt('模型', 'Model')
        model.dataset.tip = tt('模型', 'Model')
    } else if (!usable) {
        model._html = ''
        model.textContent = tt('选择模型', 'Select model')
        model.dataset.tip = tt('模型', 'Model')
    } else {
        const opts = Array.isArray(m.options) ? m.options : []
        const def = defaultEntry(app)
        const resolvedOpts = models.resolveEffectiveModelOptions({
            modelEntry: m,
            chatModel: (row && row.model) || '',
            defaultEntryId: (def && def.id) || '',
            chatOptions: (row && row.model_options) || null,
            identityModel: identityModelId(app),
            identityOptions: identityModelOptions(app),
            globalOptions: globalLlmStatus().model_options || null,
        })
        const effVal = (m.efforts || []).length ? effectiveEffortVal(app, row, m) : ''
        const pillHtml = models.modelSummaryHtml(m, { effort: effVal, modelOptions: resolvedOpts })
        if (model._html !== pillHtml) { model.innerHTML = pillHtml; model._html = pillHtml }
        const tipParts = [shownName(m), models.sourceLabel(m)]
        if (effVal && effVal !== 'default') tipParts.push(`${tt('思考强度', 'Effort')} ${models.effortLabel(effVal, m)}`)
        for (const opt of opts) tipParts.push(`${models.optionName(opt)} ${models.optionValueLabel(opt, resolvedOpts[opt.id] || '')}`)
        model.dataset.tip = tipParts.filter(Boolean).join(' · ')
    }
    if (usable && m) describe(app, m)
    model.classList.toggle('warn', !usable)
    model.classList.toggle('own', !!(row.model || row.effort || (row.model_options && Object.keys(row.model_options).length)))
    const effort = $('.pick.effort')
    // Unified Cursor-style model menu hosts Effort / Context / Fast inside `.pick.model`
    effort.hidden = true
    const abar = $('.pg-approval-bar')
    if (abar) {
        const pendingHere = (app.approvals || []).filter((x) => (x.chat || 'main') === app.chat)
        abar.hidden = !pendingHere.length
        if (pendingHere.length) {
            const first = pendingHere[0]
            const countText = pendingHere.length > 1
                ? tt(`${pendingHere.length} 项待批准`, `${pendingHere.length} approvals waiting`)
                : tt('待批准', 'Approval waiting')
            const firstTitle = first.title && typeof first.title === 'object'
                ? tt(first.title.zh || first.title.en || '', first.title.en || first.title.zh || '')
                : String(first.title || '').trim()
            const firstTarget = String(first.target || '').trim()
            const summary = (firstTitle && firstTarget && firstTarget.toLowerCase() !== firstTitle.toLowerCase())
                ? `${firstTitle} · ${firstTarget}`
                : (firstTitle || firstTarget || String(first.what || first.verb || '').trim())
            const jumpId = first.id || first.code || ''
            const aHtml = `<span class="ab-dot" aria-hidden="true"></span>`
                + `<span class="ab-lbl">${esc(countText)}</span>`
                + (summary ? `<span class="ab-what">${esc(summary)}</span>` : '')
                + `<button type="button" class="b" data-act="approval-jump" data-arg="${esc(jumpId)}">${esc(tt('查看', 'Review'))}</button>`
            if (abar._html !== aHtml) { abar.innerHTML = aHtml; abar._html = aHtml }
        } else if (abar._html) {
            abar.innerHTML = ''; abar._html = ''
        }
    }
    drawQueue(app)
}
export const modelOf = (app) => { const m = current(app); return m ? { name: shownName(m), id: m.model || '', source: models.sourceLabel(m), usable: ready(app) } : { name: sources.read ? tt('选择模型', 'Select model') : '', id: '', usable: !sources.read } }
