// The page's fixed text follows its language: general.language, or the browser's ("system").
// Conversation content is shown as it was written.
//
// English and Chinese are written into the page's own calls: `tt(zh, en)` picks one of the two
// strings the caller already has. A community language needs no such call site changed: its
// catalog (ui/static/locales/<code>.json) is keyed by the English string, and a string it does
// not have falls back to that English one.

let lang = detect()
let catalog = {}
let wanted = null
const listeners = new Set()

function detect() {
    return (navigator.language || 'en').toLowerCase().startsWith('zh') ? 'zh' : 'en'
}

// A language the page writes itself: the two it holds in its calls, and the community catalogs
// it loads. A code without a catalog file simply reads English.
const written = (code) => code === 'zh' || code === 'en'
export const localeUrl = (code) => `/static/locales/${encodeURIComponent(code)}.json`
export const htmlLang = (code) => (code === 'zh' ? 'zh-CN' : code)

// Called when a community catalog arrives (the page redraws its fixed text once).
export function onLanguageChange(listener) {
    listeners.add(listener)
    return () => listeners.delete(listener)
}

async function load(code) {
    try {
        const answer = await fetch(localeUrl(code), { headers: { accept: 'application/json' } })
        if (!answer.ok) return {}
        const entries = await answer.json()
        return entries && typeof entries === 'object' && !Array.isArray(entries) ? entries : {}
    } catch {
        return {}
    }
}

// The entries of a community language, for a caller that already has them (tests, a page that
// fetched them itself). `null` forgets them.
export function useCatalog(code, entries) {
    if (code !== lang) return
    catalog = entries && typeof entries === 'object' ? entries : {}
    for (const listener of [...listeners]) listener(code)
}

export function setLanguage(choice) {
    const next = choice === 'zh' || choice === 'en' || (typeof choice === 'string' && /^[a-z]{2,3}(-[A-Za-z0-9]{2,8})*$/.test(choice))
        ? choice : detect()
    lang = next
    catalog = {}
    document.documentElement.lang = htmlLang(next)
    if (written(next)) return
    wanted = next
    load(next).then((entries) => {
        if (wanted !== next || lang !== next) return
        catalog = entries
        for (const listener of [...listeners]) listener(next)
    })
}
export const language = () => lang
// The English string is the key of a community catalog; what it lacks is read in English.
export const tt = (zh, en) => (lang === 'zh' ? zh : lang === 'en' ? en : (catalog[en] ?? en))

export const pauseOwnLabel = () => tt('暂停自主运行', 'Pause autonomous work')

export const GLOBAL_SECTIONS = [
    ['general', '通用', 'General'],
    ['model', '模型与代理', 'Models & Agents'],
    ['safety', '权限与安全', 'Safety & Defaults'],
    ['rules', '规则', 'Rules'],
    ['skills', '技能', 'Skills'],
    ['mcp', 'MCP 服务', 'MCP'],
    ['packages', '扩展包', 'Packages'],
    ['about', '数据与关于', 'Data & About'],
]
export const IDENTITY_SECTIONS = [
    ['profile', '概览与人设', 'Profile & Persona'],
    ['access', '工具与权限', 'Tools & Access'],
    ['learned', '记忆与学习', 'Memory & Learning'],
    ['channels', '渠道', 'Channels'],
    ['budget', '额度与自主', 'Budget & Autonomy'],
    ['usage', '用量', 'Usage'],
]
export const SECTIONS = [...GLOBAL_SECTIONS, ...IDENTITY_SECTIONS]
const ALL_SECTIONS = [
    ...SECTIONS,
    ['models', '模型与代理', 'Models & Agents'],
    ['permissions', '权限与安全', 'Safety & Defaults'],
    ['computer', '权限与安全', 'Safety & Defaults'],
    ['instructions', '规则', 'Rules'],
    ['connectors', 'MCP 服务', 'MCP'],
    ['integrations', 'MCP 服务', 'MCP'],
    ['personalization', '概览与人设', 'Profile & Persona'],
    ['data', '概览与人设', 'Profile & Persona'],
    ['memory', '记忆与学习', 'Memory & Learning'],
    ['capabilities', '工具与权限', 'Tools & Access'],
    ['tools', '工具与权限', 'Tools & Access'],
]
export const sectionName = (id) => { const s = ALL_SECTIONS.find((x) => x[0] === id); return s ? tt(s[1], s[2]) : id }

// the five outcomes, the evidence levels and the scopes, as every frontend names them
export const OUTCOME = { done: ['完成', 'done'], refused: ['拒绝', 'refused'], failed: ['失败', 'failed'], cancelled: ['取消', 'cancelled'],
    unknown: ['不确定', 'unknown'], pending: ['进行中', 'in progress'], missed: ['错过', 'missed'] }
export const outcome = (end) => { const o = OUTCOME[end] || OUTCOME.unknown; return tt(o[0], o[1]) }
export const EVIDENCE = { proposed: ['提议', 'proposed', 'prop'], own_test: ['自测通过', 'own test', 'own'], replayed: ['重放通过', 'replayed', 'rep'],
    effective: ['实际有效', 'effective', 'eff'], owner: ['手动添加', 'added by user', 'owner'], builtin: ['内置', 'built-in', 'builtin'],
    private: ['私人', 'private', 'private'], chat: ['本对话', 'this chat', 'chat'] }
export const evidence = (e) => { const v = EVIDENCE[e]; return v ? { text: tt(v[0], v[1]), cls: v[2] } : { text: e || '—', cls: 'none' } }

export function when(seconds, { day = true } = {}) {
    if (!seconds) return ''
    const d = new Date(seconds * 1000), now = new Date()
    const hm = `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`
    if (d.toDateString() === now.toDateString()) return now - d >= 0 && now - d < 60000 ? tt('刚刚', 'now') : hm
    const y = new Date(now); y.setDate(now.getDate() - 1)
    if (d.toDateString() === y.toDateString()) return tt('昨天', 'yesterday')
    return day ? `${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}` : hm
}
export const usd = (v) => {
    const n = Number(v) || 0
    return n > 0 && n < 0.01 ? `$${n.toFixed(4)}` : `$${n.toFixed(2)}`
}
export function formatDuration(seconds, { calls = 0 } = {}) {
    const s = Number(seconds) || 0
    if (s <= 0) return calls > 0 ? '—' : tt('0 秒', '0 s')
    if (s < 1) return `${Math.round(s * 1000)}ms`
    if (s < 60) return tt(`${s.toFixed(1)} 秒`, `${s.toFixed(1)}s`)
    const m = Math.floor(s / 60), r = Math.round(s % 60)
    if (m < 60) return tt(`${m} 分 ${r} 秒`, `${m}m ${r}s`)
    return tt(`${Math.floor(m / 60)} 小时 ${m % 60} 分`, `${Math.floor(m / 60)}h ${m % 60}m`)
}
export const esc = (s) => String(s ?? '').replace(/[&<>"]/g, (m) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' })[m])

// a model id as people read it: deepseek/deepseek-v4.1-flash → DeepSeek V4.1 Flash
const BRANDS = { deepseek: 'DeepSeek', openai: 'OpenAI', gpt: 'GPT', glm: 'GLM', qwen: 'Qwen', claude: 'Claude', gemini: 'Gemini', grok: 'Grok', kimi: 'Kimi' }
export function modelName(id) {
    if (!id) return ''
    return String(id).split('/').pop().split(/[-_:]/).map((w) => BRANDS[w.toLowerCase()] || (/^v?\d/.test(w) ? w.toUpperCase() : w.charAt(0).toUpperCase() + w.slice(1))).join(' ')
}

export function treeNodeLabel(node) {
    if (!node) return ''
    const lbl = node.label
    if (lbl && typeof lbl === 'object') {
        const picked = lbl[lang] || lbl.en || lbl.zh
        if (picked) return picked
    }
    return node.about || node.name || ''
}
