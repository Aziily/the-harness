// A model, the source it comes from, and its effort levels: three things the page never mixes
// up, as Claude Code's /model and Zed's model selector keep them apart. The source is whose
// account pays (an agent signed in on this computer, a provider's key, this computer); the
// model is one of those the source offers; the effort is one of the levels that model has.
// A source is never shown as a model.
//
// The host says each entry's `source` and `model_name` (/api/app/models), what a source
// offers (/api/app/models/catalog: an agent declares its models through ACP, a provider
// lists its catalog), and keeps a model of a source when it is picked (action "use").
import { esc, tt, language, modelName } from './i18n.js'
import { get, post, failed } from './api.js'
import { $$, el, overlayHost, dialog, closeDialog, radios, empty, problem, loading, menu, closeMenu, toast } from './ui.js'
import { icon } from './icons.js'
import { modelVariantTags } from './settings_logic.js'

export const isAgent = (m) => String((typeof m === 'string' ? m : (m && m.provider)) || '').startsWith('acp:')

// Canonical provider taxonomy: uniform Vendor + Connection method (OpenCode / T3 / Hermes standard).
const PROVIDER_META = {
    'acp:claude-acp': { vendor: 'Anthropic', via: 'Claude Code', kind: 'plan' },
    'acp:codex-acp': { vendor: 'OpenAI', via: 'Codex CLI', kind: 'plan' },
    'acp:cursor': { vendor: 'Cursor', via: 'Cursor', kind: 'plan' },
    'acp:antigravity': { vendor: 'Google', via: 'Antigravity CLI', kind: 'plan' },
    'acp:custom/antigravity': { vendor: 'Google', via: 'Antigravity CLI', kind: 'plan' },
    'acp:gemini': { vendor: 'Google', via: 'Gemini CLI', kind: 'plan' },
    'acp:grok-build': { vendor: 'xAI', via: 'Grok CLI', kind: 'plan' },
    anthropic: { vendor: 'Anthropic', via: 'API Key', kind: 'key' },
    openai: { vendor: 'OpenAI', via: 'API Key', kind: 'key' },
    gemini: { vendor: 'Google', via: 'API Key', kind: 'key' },
    xai: { vendor: 'xAI', via: 'API Key', kind: 'key' },
    openrouter: { vendor: 'OpenRouter', via: 'API Key', kind: 'key' },
    deepseek: { vendor: 'DeepSeek', via: 'API Key', kind: 'key' },
    dashscope: { vendor: 'Qwen', via: 'API Key', kind: 'key' },
    zhipu: { vendor: 'Zhipu', via: 'API Key', kind: 'key' },
    moonshot: { vendor: 'Moonshot', via: 'API Key', kind: 'key' },
    ollama: { vendor: 'Ollama', via: null, kind: 'local' },
    custom: { vendor: 'Custom', via: null, kind: 'custom' },
}

export function providerDisplay(provider, fallbackSource = '') {
    const id = String(provider || '')
    const hit = PROVIDER_META[id]
    if (hit) {
        const via = hit.via || (hit.kind === 'local' ? tt('本地', 'Local') : hit.kind === 'custom' ? tt('自定义接口', 'Custom API') : 'API Key')
        const same = hit.vendor.toLowerCase() === String(via).toLowerCase()
        return { id, vendor: hit.vendor, via, badge: same ? '' : via, kind: hit.kind, title: same ? hit.vendor : `${hit.vendor} · ${via}` }
    }
    if (isAgent(id)) {
        const raw = fallbackSource || id.slice(4)
        return { id, vendor: raw, via: 'ACP', badge: 'ACP', kind: 'plan', title: raw }
    }
    const vendor = fallbackSource || id
    return { id, vendor, via: 'API Key', badge: 'API Key', kind: 'key', title: vendor }
}

const isUnresolvedDefault = (m) => {
    const name = String((m && (m.model_name || m.name)) || '').trim()
    return isAgent(m) && (!m.model || m.model === 'default')
        && (!name || ['its own default', 'Default', 'default', m.source, providerDisplay(m.provider, m.source).via].includes(name))
}

// The model by its own clean name (never "默认 · 默认 (Claude Code)").
// `inGroup`: inside a provider group whose header already shows Vendor + via.
export function modelLabel(m, { inGroup = false } = {}) {
    if (!m) return ''
    if (isUnresolvedDefault(m)) {
        if (inGroup) return tt('默认模型', 'Default model')
        const meta = providerDisplay(m.provider, m.source)
        return meta.via || meta.vendor
    }
    const name = m.model_name || m.name || ''
    const base = name && name !== m.model ? name : modelName(String(m.model || '').replace(/\[[^\]]*\]/g, '')) || name
    const variant = modelVariantTags(m.model, language())
    return variant && !base.includes(variant) ? `${base} · ${variant}` : base
}
export const sourceLabel = (m) => {
    if (!m) return ''
    const meta = providerDisplay(m.provider, m.source)
    return meta.kind === 'plan' ? meta.title : meta.vendor
}
// What a source is, in a few words, for the heading over its models.
export function sourceKind(m, found) {
    if (isAgent(m)) return tt('订阅', 'plan')
    if (m && m.provider === 'ollama') return tt('本地', 'local')
    if (((found || {}).local || []).some((l) => l.provider === m.provider)) return tt('本地', 'local')
    return 'API Key'
}
export const EFFORT_ZH = { minimal: '最少', low: '低', medium: '中', high: '高', xhigh: '很高', max: '最高', ultra: '极高', none: '关闭', default: '自动' }
export const EFFORT_EN = { minimal: 'Minimal', low: 'Low', medium: 'Medium', high: 'High', xhigh: 'Extra high', max: 'Max', ultra: 'Ultra', none: 'None', default: 'Auto' }
export const effortLabel = (level, modelEntry = null) => {
    const custom = modelEntry && modelEntry.effort_labels && modelEntry.effort_labels[level]
    if (custom) return tt(EFFORT_ZH[level] || custom, custom)
    return tt(EFFORT_ZH[level] || level, EFFORT_EN[level] || level)
}

export const STANDARD_EFFORTS = ['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra']
const STANDARD_EFFORT_SET = new Set(STANDARD_EFFORTS)
const EFFORT_ID_RE = /^[A-Za-z0-9_-]{1,64}$/

export function splitCustomEfforts(efforts = []) {
    const presets = []
    const custom = []
    const seen = new Set()
    for (const raw of Array.isArray(efforts) ? efforts : []) {
        const id = String(raw || '').trim()
        if (!id || seen.has(id)) continue
        seen.add(id)
        if (STANDARD_EFFORT_SET.has(id)) presets.push(id)
        else custom.push(id)
    }
    return { presets, custom }
}

export function parseEffortsInput(selectedPresets = [], rawCustomText = '') {
    const customTokens = String(rawCustomText || '')
        .split(/[\s,，、;；]+/)
        .map((s) => s.trim())
        .filter(Boolean)
    const invalid = []
    for (const tok of customTokens) {
        if (!EFFORT_ID_RE.test(tok) || tok.toLowerCase() === 'default') invalid.push(tok)
    }
    if (invalid.length) return { ok: false, invalid, efforts: [] }
    const merged = []
    const seen = new Set()
    for (const raw of Array.isArray(selectedPresets) ? selectedPresets : []) {
        const id = String(raw || '').trim()
        if (!id || !EFFORT_ID_RE.test(id) || id.toLowerCase() === 'default' || seen.has(id)) continue
        seen.add(id)
        merged.push(id)
    }
    for (const tok of customTokens) {
        if (seen.has(tok)) continue
        seen.add(tok)
        merged.push(tok)
    }
    return { ok: true, invalid: [], efforts: merged }
}

export function buildEffortSavePayload(entry, efforts = []) {
    const nextEfforts = Array.isArray(efforts) ? [...efforts] : []
    const payload = { ...(entry || {}), action: 'save', efforts: nextEfforts }
    if (payload.effort_default && !nextEfforts.includes(payload.effort_default)) {
        delete payload.effort_default
    }
    return payload
}

const OFF_VALUES = new Set(['false', 'off', '0', 'disabled', 'none'])
export function toggleSpec(opt) {
    const list = (opt && Array.isArray(opt.options)) ? opt.options : []
    if (list.length !== 2) return null
    const off = list.find((o) => OFF_VALUES.has(String(o.value || '').toLowerCase()))
    const on = list.find((o) => o !== off)
    return off && on ? { off, on } : null
}
export function optionName(opt) {
    if (!opt) return ''
    const id = String(opt.id || '').toLowerCase()
    if (id === 'fast') return tt('快速模式', 'Fast')
    if (id === 'context') return tt('上下文窗口', 'Context')
    if (id === 'thinking') return tt('深度思考', 'Thinking')
    return String(opt.name || opt.id || '').replace(/[\u200B-\u200D\uFEFF]/g, '').trim()
}
export function optionValueLabel(opt, value) {
    const list = (opt && Array.isArray(opt.options)) ? opt.options : []
    const hit = list.find((o) => o.value === value)
    const raw = String((hit && hit.name) || value || '').replace(/[\u200B-\u200D\uFEFF]/g, '').trim()
    return raw || String(value || '')
}

// The entries of the list by source, in the order the sources first appear.
// Redundant unresolved `default` entries are omitted whenever the same provider already has
// explicit named models (unless actively selected or the global default).
export function bySource(models, { activeId = '', defaultId = '', keepAllDefaults = false } = {}) {
    const groups = []
    for (const m of models) {
        let g = groups.find((x) => x.provider === m.provider)
        if (!g) {
            const meta = providerDisplay(m.provider, m.source)
            groups.push(g = { provider: m.provider, source: meta.vendor, via: meta.via, badge: meta.badge, kind: meta.kind, label: meta.title, models: [] })
        }
        g.models.push(m)
    }
    for (const g of groups) {
        if (!keepAllDefaults) {
            const hasNamed = g.models.some((m) => !isUnresolvedDefault(m))
            if (hasNamed) {
                g.models = g.models.filter((m) => !isUnresolvedDefault(m) || (activeId && m.id === activeId) || (defaultId && m.id === defaultId))
            }
        }
        g.models.sort((a, b) => {
            const aDef = isUnresolvedDefault(a) ? 1 : 0
            const bDef = isUnresolvedDefault(b) ? 1 : 0
            if (aDef !== bDef) return aDef - bDef
            return modelLabel(a, { inGroup: true }).localeCompare(modelLabel(b, { inGroup: true }))
        })
    }
    return groups.filter((g) => g.models.length > 0)
}

// Unified trigger button HTML for every model picker across settings, dialogs, and pages.
export function modelTriggerHtml({ label = '', html = '', attrs = '', cls = '', placeholder = '' } = {}) {
    const inner = html || esc(label || placeholder || tt('选择模型…', 'Select model…'))
    return `<button type="button" class="model-pick-btn${cls ? ' ' + cls : ''}" aria-haspopup="menu" aria-expanded="false" ${attrs}><span class="mp-label">${inner}</span>${icon('down', 12)}</button>`
}

// Compact model + active effort/context/fast trigger summary HTML shared by Composer,
// Settings › Models & Providers, and Settings › Profile & Persona (SSOT).
export function modelSummaryHtml(modelEntry, {
    effort = '',
    modelOptions = null,
    followDefault = false,
    emptyLabel = '',
} = {}) {
    if (!modelEntry) return esc(emptyLabel || tt('选择模型…', 'Select model…'))
    const opts = Array.isArray(modelEntry.options) ? modelEntry.options : []
    const resolved = modelOptions && typeof modelOptions === 'object' ? modelOptions : {}
    const fastOpt = opts.find((o) => String(o.id || '').toLowerCase() === 'fast' && toggleSpec(o))
    const fastOn = !!(fastOpt && resolved[fastOpt.id] === toggleSpec(fastOpt).on.value)
    const ctxOpt = opts.find((o) => String(o.id || '').toLowerCase() === 'context')
    const ctxVal = ctxOpt ? (resolved[ctxOpt.id] || '') : ''
    const suffix = []
    if (effort && effort !== 'default') suffix.push(effortLabel(effort, modelEntry))
    if (ctxOpt && ctxVal && ctxVal !== ctxOpt.default) suffix.push(optionValueLabel(ctxOpt, ctxVal))
    const baseName = modelLabel(modelEntry)
    const displayName = followDefault
        ? tt(`跟随全局默认（${baseName}）`, `Follow global default (${baseName})`)
        : baseName
    return `${fastOn ? `<span class="mo-fast-ic">${icon('bolt', 12)}</span>` : ''}`
        + `<span>${esc(displayName)}</span>`
        + `${suffix.length ? `<span class="mo-pill-meta">${esc(suffix.join(' · '))}</span>` : ''}`
}

// Unified searchable model picker (SSOT shared by Settings › Models, New Identity, Profile,
// Learning review model, and chat composer). Reuses ui.js menu() + overlayHost() so it renders
// identically everywhere, supports live search, async catalog expansion, "Browse more models…",
// and "Add provider…".
export function openModelPicker(anchor, {
    modelsList = [],
    selectedId = '',
    defaultId = '',
    defaultLabel = '',
    allowDefault = false,
    side = 'bottom',
    align = 'start',
    onSelect,
    onAddProvider = null,
    onManage = null,
    onCatalogModels = null,
    onBrowseMore = null,
    defaultOptionLabel = '',
} = {}) {
    let list = (modelsList || []).filter((m) => m.enabled !== false)
    const extraCatalog = new Map()
    const apiLoaded = new Set()
    let currentQuery = ''
    let picking = false

    const pickFromCatalog = async (provider, modelId, label = '') => {
        if (picking) return
        const existing = list.find((m) => m.provider === provider && m.model === modelId)
        if (existing) {
            if (onSelect) await onSelect(existing, list)
            return
        }
        picking = true
        try {
            const kept = await use(provider, modelId, { name: label, fast: isAgent(provider) })
            if (!kept || !kept.entry) {
                toast((kept && kept.error) || tt('未能选择模型', 'Could not select model'), { error: true, fix: (kept && kept.fix) || '' })
                return
            }
            if (Array.isArray(kept.models)) {
                list = kept.models.filter((m) => m.enabled !== false)
                if (onCatalogModels) onCatalogModels(kept.models)
            }
            if (onSelect) await onSelect(kept.entry, kept.models || list)
        } finally {
            picking = false
        }
    }

    const buildItems = () => {
        const items = []
        if (allowDefault) {
            items.push({
                label: defaultOptionLabel || tt('跟随全局默认', 'Follow global default'),
                sub: defaultLabel || '',
                checked: !selectedId,
                run: () => onSelect && onSelect(null, list),
            })
            items.push('-')
        }
        const groups = bySource(list, { activeId: selectedId, defaultId })
        if (!groups.length) {
            items.push({ note: tt('还没有已配置的模型', 'No configured models yet') })
            return items
        }
        const q = currentQuery.trim()
        for (const g of groups) {
            const cat = extraCatalog.get(g.provider) || []
            const savedIds = new Set(g.models.map((m) => m.model))
            const unsaved = cat.filter((x) => !savedIds.has(x.id))
            const inlineCat = isAgent(g.provider)
                ? unsaved
                : (q ? filterCatalogModels(unsaved, q, { limit: 15 }).items : [])
            items.push({ head: g.source, badge: g.badge })
            for (const m of g.models) {
                const lbl = modelLabel(m, { inGroup: true })
                const isBase = !!(defaultId && m.id === defaultId)
                items.push({
                    label: lbl,
                    right: isBase && lbl !== tt('默认模型', 'Default model') ? tt('默认', 'Default') : '',
                    checked: !!(selectedId && m.id === selectedId),
                    run: () => onSelect && onSelect(m, list),
                })
            }
            for (const x of inlineCat) {
                const name = x.name || modelName(x.id)
                items.push({
                    label: name,
                    sub: name !== x.id ? x.id : '',
                    checked: false,
                    run: () => pickFromCatalog(g.provider, x.id, name),
                })
            }
            items.push({
                label: tt('浏览更多模型…', 'Browse more models…'),
                icon: 'plus',
                run: () => {
                    const currentModel = (list.find((m) => m.id === selectedId && m.provider === g.provider) || {}).model || ''
                    if (onBrowseMore) return onBrowseMore(g.provider, g.label, currentModel)
                    return more(g.provider, g.label, {
                        current: currentModel,
                        then: async (kept, allModels) => {
                            if (Array.isArray(allModels)) {
                                list = allModels.filter((m) => m.enabled !== false)
                                if (onCatalogModels) onCatalogModels(allModels)
                            }
                            if (onSelect && kept) await onSelect(kept, allModels || list)
                        },
                    })
                },
            })
        }
        return items
    }

    const footer = [
        onAddProvider ? { label: tt('添加提供方…', 'Add provider…'), icon: 'plus', run: onAddProvider } : null,
        onManage ? { label: tt('管理模型…', 'Manage models…'), icon: 'settings', run: onManage } : null,
    ].filter(Boolean)

    const apiProviders = [...new Set(list.filter((m) => !isAgent(m)).map((m) => m.provider))]
    const ensureApiCatalogs = () => {
        for (const provider of apiProviders) {
            if (apiLoaded.has(provider)) continue
            apiLoaded.add(provider)
            offered(provider).then((got) => {
                if (!node || !node.isConnected) return
                extraCatalog.set(provider, (got && Array.isArray(got.models)) ? got.models : [])
                if (currentQuery.trim()) node.updateItems(buildItems())
            })
        }
    }

    const node = menu(anchor, buildItems(), {
        side,
        align,
        cls: 'model-menu',
        label: tt('选择模型', 'Select model'),
        filter: tt('搜索模型或提供方…', 'Search models or providers…'),
        footer: footer.length ? footer : null,
        onFilter: (q) => {
            const wasEmpty = !currentQuery.trim()
            currentQuery = String(q || '')
            const isEmpty = !currentQuery.trim()
            if (!isEmpty) ensureApiCatalogs()
            if (!isEmpty || !wasEmpty) node.updateItems(buildItems())
        },
    })
    if (!node) return null

    const agentProviders = [...new Set(list.filter((m) => isAgent(m)).map((m) => m.provider))]
    for (const provider of agentProviders) {
        offered(provider).then((got) => {
            if (!node.isConnected) return
            extraCatalog.set(provider, (got && Array.isArray(got.models)) ? got.models : [])
            node.updateItems(buildItems())
        })
    }
    return node
}

// Multi-token keyword filter & ranking for provider model catalogs (shared by comboboxes and
// searchable model pickers). Pure function for direct unit testing.
export function filterCatalogModels(rows, query = '', { limit = 60 } = {}) {
    const list = Array.isArray(rows) ? rows : []
    const raw = String(query || '').trim()
    const q = raw.toLowerCase()
    if (!q) return { items: list.slice(0, limit), total: list.length, exact: false }
    const tokens = q.split(/\s+/).filter(Boolean)
    const buckets = [[], [], [], []]
    let exact = false
    for (const item of list) {
        if (!item || !item.id) continue
        const id = String(item.id).toLowerCase()
        const name = String(item.name || '').toLowerCase()
        const desc = String(item.description || '').toLowerCase()
        const primary = `${id} ${name}`
        const hay = desc ? `${primary} ${desc}` : primary
        if (!tokens.every((t) => hay.includes(t))) continue
        if (id === q) exact = true
        if (id === q || name === q) buckets[0].push(item)
        else if (id.startsWith(q) || name.startsWith(q)) buckets[1].push(item)
        else if (tokens.every((t) => primary.includes(t))) buckets[2].push(item)
        else buckets[3].push(item)
    }
    const merged = [...buckets[0], ...buckets[1], ...buckets[2], ...buckets[3]]
    return { items: merged.slice(0, limit), total: merged.length, exact }
}

// Fetch a provider's model catalog, optionally using transient unsaved `base_url` / `key`
// (sent in POST JSON body, never cached or persisted).
export async function fetchCatalog({ provider, model = '', base_url = null, key = null } = {}) {
    const prov = String(provider || '').trim()
    if (!prov) return { ok: false, models: [], error: tt('请先选择提供方', 'Select a provider first'), fix: '' }
    const transientBase = String(base_url || '').trim() || null
    const transientKey = String(key || '').trim() || null
    if (transientBase || transientKey) {
        const r = await post('/api/app/models/catalog', {
            provider: prov,
            ...(model ? { model } : {}),
            ...(transientBase ? { base_url: transientBase } : {}),
            ...(transientKey ? { key: transientKey } : {}),
        })
        if (r.ok && r.data && Array.isArray(r.data.models)) {
            return { ok: true, models: r.data.models, current: r.data.current || null, efforts: r.data.efforts || [] }
        }
        return { ok: false, models: [], error: r.error || tt('无法获取模型列表', 'Failed to fetch model list'), fix: r.fix || '' }
    }
    const got = await offered(prov, model)
    if (got && Array.isArray(got.models)) {
        return { ok: true, models: got.models, current: got.current || null, efforts: got.efforts || [] }
    }
    const err = failed.get('/api/app/models/catalog') || {}
    return { ok: false, models: [], error: err.error || tt('无法获取模型列表', 'Failed to fetch model list'), fix: err.fix || '' }
}

// Shared searchable model combobox: editable input + auto-fetched live dropdown mounted via
// overlayHost(), supporting multi-keyword search, keyboard navigation, and manual custom IDs.
export function mountModelCombobox(host, {
    value = '',
    placeholder = '',
    ariaLabel = '',
    onChange = null,
    onSelect = null,
    onRefresh = null,
} = {}) {
    host.innerHTML = `<div class="mcb" data-mcb>`
        + `<input class="field mcb-in" type="text" autocomplete="off" spellcheck="false" role="combobox" aria-autocomplete="list" aria-expanded="false" aria-label="${esc(ariaLabel || tt('模型', 'Model'))}" placeholder="${esc(placeholder || tt('搜索或输入模型 ID…', 'Search or enter model ID…'))}" value="${esc(value)}">`
        + `<span class="mcb-acts">`
        + `<span class="spin mcb-spin" hidden aria-hidden="true"></span>`
        + (onRefresh ? `<button type="button" class="mcb-ic" data-mcb-refresh title="${esc(tt('刷新模型列表', 'Refresh models'))}" aria-label="${esc(tt('刷新模型列表', 'Refresh models'))}">${icon('retry', 13)}</button>` : '')
        + `<button type="button" class="mcb-ic" data-mcb-toggle tabindex="-1" aria-label="${esc(tt('展开模型列表', 'Toggle model list'))}">${icon('down', 12)}</button>`
        + `</span></div>`
    const wrap = host.querySelector('[data-mcb]')
    const input = host.querySelector('.mcb-in')
    const spin = host.querySelector('.mcb-spin')
    const refreshBtn = host.querySelector('[data-mcb-refresh]')
    const toggleBtn = host.querySelector('[data-mcb-toggle]')

    let items = []
    let loadingState = false
    let errorMsg = ''
    let hintMsg = ''
    let popup = null
    let hiIdx = -1
    let reqId = 0

    const shownRows = () => (popup ? $$('.mi:not([disabled])', popup) : [])
    const highlight = (idx) => {
        const rows = shownRows()
        if (!rows.length) { hiIdx = -1; return }
        hiIdx = ((idx % rows.length) + rows.length) % rows.length
        rows.forEach((b, i) => b.classList.toggle('is-hi', i === hiIdx))
        if (typeof rows[hiIdx].scrollIntoView === 'function') rows[hiIdx].scrollIntoView({ block: 'nearest' })
    }
    const position = () => {
        if (!popup || !wrap.isConnected) return
        const r = wrap.getBoundingClientRect()
        popup.style.minWidth = `${Math.max(Math.round(r.width), 280)}px`
        popup.style.width = `${Math.max(Math.round(r.width), 280)}px`
        const w = popup.offsetWidth || Math.max(r.width, 280)
        const h = popup.offsetHeight || 220
        const left = Math.max(6, Math.min(innerWidth - w - 6, r.left))
        const below = r.bottom + 4 + h <= innerHeight || r.top < innerHeight / 2
        popup.style.left = `${left}px`
        if (below) {
            popup.style.top = `${r.bottom + 4}px`
            popup.style.bottom = ''
            popup.style.maxHeight = `${Math.max(140, Math.min(320, innerHeight - r.bottom - 12))}px`
        } else {
            popup.style.bottom = `${innerHeight - r.top + 4}px`
            popup.style.top = ''
            popup.style.maxHeight = `${Math.max(140, Math.min(320, r.top - 12))}px`
        }
    }
    const renderList = () => {
        if (!popup) return
        const q = input.value.trim()
        const { items: matched, total, exact } = filterCatalogModels(items, q, { limit: 60 })
        const parts = []
        if (loadingState && !items.length) {
            parts.push(`<div class="mn"><span class="spin"></span> ${esc(tt('正在获取模型列表…', 'Fetching models…'))}</div>`)
        } else if (errorMsg && !items.length) {
            parts.push(`<div class="mn mcb-err">${esc(errorMsg)}</div>`)
        } else if (hintMsg && !items.length) {
            parts.push(`<div class="mn">${esc(hintMsg)}</div>`)
        } else if (!matched.length && !q) {
            parts.push(`<div class="mn">${esc(tt('暂无可用模型，可直接输入模型 ID', 'No models listed; enter a model ID'))}</div>`)
        }
        const curVal = input.value.trim()
        for (const m of matched) {
            const label = m.name && m.name !== m.id ? m.name : modelName(m.id)
            const checked = m.id === curVal
            const tag = (m.efforts && m.efforts.length) ? tt('可调思考', 'reasoning') : ''
            parts.push(`<button type="button" role="option" aria-selected="${checked ? 'true' : 'false'}" class="mi${checked ? ' on' : ''}" data-mcb-id="${esc(m.id)}">`
                + `<span class="mk">${checked ? icon('check', 14) : ''}</span>`
                + `<span class="ml"><b>${esc(label)}</b>${label !== m.id ? `<small>${esc(m.id)}</small>` : ''}</span>`
                + (tag ? `<span class="mr">${esc(tag)}</span>` : '')
                + `</button>`)
        }
        if (total > matched.length) {
            parts.push(`<div class="mn">${esc(tt(`已显示前 ${matched.length} / ${total} 项，输入关键词缩小范围`, `Showing ${matched.length} of ${total}; type to filter`))}</div>`)
        }
        if (q && !exact) {
            parts.push(`<button type="button" role="option" aria-selected="false" class="mi mcb-custom" data-mcb-custom="${esc(q)}">`
                + `<span class="mk">${icon('plus', 14)}</span>`
                + `<span class="ml"><b>${esc(tt(`使用自定义模型 "${q}"`, `Use custom model "${q}"`))}</b></span>`
                + `</button>`)
        }
        popup.querySelector('.ms').innerHTML = parts.join('')
        hiIdx = -1
        const rows = shownRows()
        if (rows.length) {
            const selIdx = rows.findIndex((b) => b.classList.contains('on'))
            highlight(selIdx >= 0 ? selIdx : 0)
        }
        position()
    }
    const onOutside = (e) => {
        if (!popup) return
        if (!popup.contains(e.target) && !wrap.contains(e.target)) close()
    }
    const onWinResize = () => position()
    const close = () => {
        if (!popup) return
        popup.remove()
        popup = null
        hiIdx = -1
        input.setAttribute('aria-expanded', 'false')
        document.removeEventListener('mousedown', onOutside, true)
        removeEventListener('resize', onWinResize)
    }
    const open = () => {
        if (popup) { renderList(); return }
        popup = el('div', 'menu mcb-menu', '<div class="ms"></div>')
        popup.setAttribute('role', 'listbox')
        ;(overlayHost() || document.body).append(popup)
        input.setAttribute('aria-expanded', 'true')
        popup.addEventListener('mousedown', (e) => e.preventDefault())
        popup.addEventListener('click', (e) => {
            const b = e.target.closest('.mi')
            if (!b) return
            chooseRow(b)
        })
        popup.addEventListener('mousemove', (e) => {
            const b = e.target.closest('.mi')
            if (!b) return
            const idx = shownRows().indexOf(b)
            if (idx >= 0 && idx !== hiIdx) {
                hiIdx = idx
                shownRows().forEach((x, i) => x.classList.toggle('is-hi', i === hiIdx))
            }
        })
        document.addEventListener('mousedown', onOutside, true)
        addEventListener('resize', onWinResize)
        renderList()
    }
    const chooseRow = (b) => {
        const id = b.dataset.mcbId || b.dataset.mcbCustom || ''
        if (!id) return
        input.value = id
        const hit = items.find((m) => m.id === id) || { id, name: modelName(id) }
        close()
        if (onChange) onChange(id, hit)
        if (onSelect) onSelect(hit)
    }

    input.addEventListener('focus', open)
    input.addEventListener('click', open)
    input.addEventListener('input', () => {
        open()
        renderList()
        if (onChange) onChange(input.value.trim(), items.find((m) => m.id === input.value.trim()) || null)
    })
    input.addEventListener('keydown', (e) => {
        if (e.isComposing) return
        if (e.key === 'ArrowDown') {
            e.preventDefault()
            if (!popup) open()
            else highlight(hiIdx + 1)
        } else if (e.key === 'ArrowUp') {
            e.preventDefault()
            if (!popup) open()
            else highlight(hiIdx - 1)
        } else if (e.key === 'Enter' && popup) {
            const rows = shownRows()
            if (rows.length && hiIdx >= 0 && rows[hiIdx]) {
                e.preventDefault()
                e.stopPropagation()
                chooseRow(rows[hiIdx])
            } else {
                close()
            }
        } else if (e.key === 'Escape' && popup) {
            e.preventDefault()
            e.stopPropagation()
            close()
        } else if (e.key === 'Tab') {
            close()
        }
    })
    toggleBtn.addEventListener('mousedown', (e) => e.preventDefault())
    toggleBtn.onclick = () => {
        if (popup) close()
        else { input.focus(); open() }
    }
    if (refreshBtn) {
        refreshBtn.addEventListener('mousedown', (e) => e.preventDefault())
        refreshBtn.onclick = () => { if (onRefresh) onRefresh() }
    }

    const syncSpin = () => {
        spin.hidden = !loadingState
        if (refreshBtn) refreshBtn.hidden = loadingState
    }

    return {
        input,
        get value() { return input.value.trim() },
        get items() { return items },
        setValue(v, { silent = false } = {}) {
            const next = String(v || '')
            input.value = next
            if (popup) renderList()
            if (!silent && onChange) onChange(next.trim(), items.find((m) => m.id === next.trim()) || null)
        },
        setState({ loading: l, error, items: nextItems, hint } = {}) {
            if (l !== undefined) loadingState = !!l
            if (error !== undefined) errorMsg = String(error || '')
            if (hint !== undefined) hintMsg = String(hint || '')
            if (nextItems !== undefined) items = Array.isArray(nextItems) ? nextItems : []
            syncSpin()
            if (popup) renderList()
        },
        async load(loader) {
            const myId = ++reqId
            loadingState = true
            errorMsg = ''
            hintMsg = ''
            syncSpin()
            if (popup) renderList()
            try {
                const res = await loader()
                if (myId !== reqId || !host.isConnected) return null
                loadingState = false
                if (res && res.ok) {
                    items = Array.isArray(res.models) ? res.models : []
                    errorMsg = ''
                } else {
                    items = []
                    errorMsg = (res && res.error) || tt('无法获取模型列表', 'Failed to fetch model list')
                }
                syncSpin()
                if (popup) renderList()
                return res
            } catch (err) {
                if (myId !== reqId || !host.isConnected) return null
                loadingState = false
                items = []
                errorMsg = String((err && err.message) || err || tt('无法获取模型列表', 'Failed to fetch model list'))
                syncSpin()
                if (popup) renderList()
                return null
            }
        },
        invalidate() { reqId++ },
        open,
        close,
        focus() { input.focus() },
        destroy() { reqId++; close() },
    }
}

// What a source offers, asked once a session for each source (an agent is started for it).
const asked = new Map()
export function clearOfferedCache(provider = '') {
    if (!provider) { asked.clear(); return }
    const prefix = `${provider}\n`
    for (const key of Array.from(asked.keys())) {
        if (key.startsWith(prefix)) asked.delete(key)
    }
}
export function offered(provider, model = '', { refresh = false } = {}) {
    const key = `${provider}\n${model}`
    if (refresh) clearOfferedCache(provider)
    if (!asked.has(key)) {
        const params = { provider, ...(model ? { model } : {}), ...(refresh ? { refresh: '1' } : {}) }
        asked.set(key, get('/api/app/models/catalog', params).then((got) => { if (!got) asked.delete(key); return got }))
    }
    return asked.get(key)
}
// Keep a model of a source in the list (as its source describes it) and give its entry.
export async function use(provider, model, { name = '', fast = false } = {}) {
    const r = await post('/api/app/models', { action: 'use', provider, model, ...(name ? { name } : {}), ...(fast ? { fast: true } : {}) })
    return r.ok && r.data ? r.data : { error: r.error, fix: r.fix }
}

// Every model a source offers, to pick one: the dialog behind "More models of ...". `then(entry,
// models)` gets the entry the pick was kept as.
export async function more(provider, source, { current = '', then, onCancel = null, title } = {}) {
    let accepted = false
    const d = dialog(`<h5>${esc(title || tt(`${source} 的模型`, `Models of ${source}`))}</h5>
<div data-list>${loading(tt(`正在获取 ${source} 模型列表…`, `Fetching models from ${source}…`))}</div>
<div class="row"><span class="res" role="status"></span><button type="button" class="btn quiet" data-refresh>${tt('刷新', 'Refresh')}</button><button type="button" class="btn quiet" data-no>${tt('取消', 'Cancel')}</button><button type="button" class="btn" data-default disabled>${tt('使用此模型', 'Use model')}</button></div>`, {
        onClose: () => { if (!accepted && onCancel) setTimeout(onCancel, 0) },
    })
    d.querySelector('[data-no]').onclick = closeDialog
    const box = d.querySelector('[data-list]'), ok = d.querySelector('[data-default]'), res = d.querySelector('.res'), refreshBtn = d.querySelector('[data-refresh]')
    let chosen = null
    const render = async (refresh = false) => {
        chosen = null
        ok.disabled = true
        if (refreshBtn) refreshBtn.disabled = true
        res.textContent = ''
        box.innerHTML = loading(tt(`正在获取 ${source} 模型列表…`, `Fetching models from ${source}…`))
        const got = await offered(provider, '', { refresh })
        if (!d.isConnected) return
        if (refreshBtn) refreshBtn.disabled = false
        const rows = (got && got.models) || []
        if (!got) { box.innerHTML = problem(failed.get('/api/app/models/catalog'), { title: tt(`无法获取 ${source} 模型列表`, `Failed to fetch models from ${source}`) }); return }
        if (!rows.length) { box.innerHTML = empty(tt(`${source} 未返回可用模型`, `${source} returned no available models`)); return }
        const at = current || got.current || ''
        chosen = rows.some((m) => m.id === at) ? at : null
        box.innerHTML = (rows.length > 8 ? `<input class="field" data-find placeholder="${tt('搜索模型', 'Search models')}" aria-label="${tt('搜索模型', 'Search models')}">` : '')
            + `<div class="picks" role="radiogroup" aria-label="${esc(source)}">${rows.map((m) => `<button type="button" class="opt${m.id === chosen ? ' on' : ''}" role="radio" aria-checked="${m.id === chosen}" data-id="${esc(m.id)}"><b>${esc(m.name || modelName(m.id))}${m.id === got.current ? ` <em>${tt('当前', 'current')}</em>` : ''}</b><small>${esc(m.description || m.id)}</small></button>`).join('')}</div>`
        ok.disabled = !chosen
        const group = radios(box.querySelector('.picks'), (b) => { chosen = b.dataset.id; ok.disabled = false }, { enter: true })
        const find = box.querySelector('[data-find]')
        if (find) {
            find.oninput = () => { const q = find.value.toLowerCase(); $$('[data-id]', box).forEach((b) => { b.hidden = !!q && !b.textContent.toLowerCase().includes(q) }); group.stops() }
            find.onkeydown = (e) => { if (e.key === 'ArrowDown' && group.first()) { e.preventDefault(); group.first().click(); group.first().focus() } }
            find.focus()
        } else (box.querySelector('.opt.on') || box.querySelector('.opt')).focus()
    }
    if (refreshBtn) refreshBtn.onclick = () => render(true)
    await render(false)
    ok.onclick = async () => {
        if (!chosen) return
        ok.disabled = true
        res.innerHTML = `<span class="spin"></span>${tt('正在保存模型配置…', 'Saving model configuration…')}`
        const kept = await use(provider, chosen)
        if (!kept.entry) { ok.disabled = false; res.innerHTML = `<span class="c-failed">✕ ${esc(kept.error || tt('保存失败', 'Failed to save'))}</span>${kept.fix ? `<small class="fix">${esc(kept.fix)}</small>` : ''}`; return }
        accepted = true
        closeDialog()
        if (then) then(kept.entry, kept.models || [])
    }
}

// Single source of truth for resolving a chat's effective default & active model entry,
// matching backend Life resolution: chat override -> current identity default -> global default.
export function resolveDefaultEntry(modelsList, status, identityModel = '') {
    const list = Array.isArray(modelsList) ? modelsList : []
    const find = (id) => (id ? list.find((m) => m.id === id) || null : null)
    const idMod = String(identityModel || '').trim()
    if (idMod) {
        const hit = find(idMod) || list.find((m) => m.model === idMod) || null
        if (hit) return hit
    }
    const llm = (status || {}).llm || {}
    if (llm.ready === false) return null
    return find(llm.id) || (llm.model ? llm : null)
}

export function resolveChatModel(modelsList, status, { chatModel = '', identityModel = '' } = {}) {
    const list = Array.isArray(modelsList) ? modelsList : []
    const cMod = String(chatModel || '').trim()
    if (cMod) {
        const hit = list.find((m) => m.id === cMod) || null
        if (hit) return hit
    }
    return resolveDefaultEntry(list, status, identityModel)
}

// Single source of truth for resolving effective reasoning effort across 3 tiers:
// Chat override -> Identity default -> Global default -> Model default.
// Matches backend `resolve_chat_model_settings` in `harness_agent/runtime/life.py`.
export function resolveEffectiveEffort({
    modelEntry = null,
    chatModel = '',
    chatEffort = '',
    defaultEntryId = '',
    identityEffort = '',
    globalEffort = '',
} = {}) {
    const m = modelEntry || {}
    const efforts = Array.isArray(m.efforts) ? m.efforts : []
    if (!efforts.length) return ''
    const modelDefault = (m.effort_default && efforts.includes(m.effort_default)) ? m.effort_default : 'default'
    const cMod = String(chatModel || '').trim()
    const defId = String(defaultEntryId || '').trim()
    const chatSwitched = !!(cMod && defId && cMod !== defId)
    const cEff = String(chatEffort || '').trim()
    if (cEff) {
        if (cEff === 'default') return modelDefault
        if (efforts.includes(cEff)) return cEff
    }
    if (chatSwitched) return modelDefault
    const iEff = String(identityEffort || '').trim()
    if (iEff) {
        if (iEff === 'default') return modelDefault
        if (efforts.includes(iEff)) return iEff
    }
    const gEff = String(globalEffort || '').trim()
    if (gEff && gEff !== 'default' && efforts.includes(gEff)) return gEff
    return modelDefault
}

// Single source of truth for resolving effective model_options across 3 tiers:
// Chat override -> Identity default -> Global default (only when identity follows global model) -> Model option defaults.
// Matches backend `resolve_chat_model_settings` in `harness_agent/runtime/life.py`.
export function resolveEffectiveModelOptions({
    modelEntry = null,
    chatModel = '',
    defaultEntryId = '',
    chatOptions = null,
    identityModel = '',
    identityOptions = null,
    globalOptions = null,
} = {}) {
    const m = modelEntry || {}
    const declared = Array.isArray(m.options) ? m.options : []
    if (!declared.length) return {}
    const cMod = String(chatModel || '').trim()
    const defId = String(defaultEntryId || '').trim()
    const chatSwitched = !!(cMod && defId && cMod !== defId)
    const cOpts = (chatOptions && typeof chatOptions === 'object' && !Array.isArray(chatOptions)) ? chatOptions : {}
    const iOpts = (identityOptions && typeof identityOptions === 'object' && !Array.isArray(identityOptions)) ? identityOptions : {}
    const gOpts = (globalOptions && typeof globalOptions === 'object' && !Array.isArray(globalOptions)) ? globalOptions : {}
    const hasOwnModel = !!String(identityModel || '').trim()
    const merged = chatSwitched
        ? { ...cOpts }
        : { ...(hasOwnModel ? iOpts : { ...gOpts, ...iOpts }), ...cOpts }
    const out = {}
    for (const opt of declared) {
        const choices = Array.isArray(opt.options) ? opt.options : []
        const raw = merged[opt.id]
        if (raw && raw !== 'default' && choices.some((ch) => ch.value === raw)) {
            out[opt.id] = raw
        } else if (opt.default && choices.some((ch) => ch.value === opt.default)) {
            out[opt.id] = opt.default
        } else if (choices[0] && choices[0].value) {
            out[opt.id] = choices[0].value
        }
    }
    return out
}

// Unified Cursor-style model & parameter popover (SSOT shared by Chat Composer,
// Settings › Models & Providers, and Settings › Profile & Persona).
//   - When the active model exposes config options (Fast, Context, Thinking, etc.) or reasoning
//     effort levels, opens ONE compact `.model-opts-menu` popover with inline toggle switches,
//     side enum submenus, Effort submenu, divider, and searchable Model submenu.
//   - When the active model has no configurable parameters, opens the searchable model picker directly.
let openConfigPop = null

export function closeModelConfigPopover(refocus = false) {
    if (!openConfigPop) return false
    const { root, sub, anchor, off } = openConfigPop
    openConfigPop = null
    off()
    if (sub) sub.remove()
    root.remove()
    if (anchor) anchor.setAttribute('aria-expanded', 'false')
    if (refocus && anchor && document.contains(anchor)) anchor.focus()
    return true
}

export function refreshModelConfigPopover() {
    if (openConfigPop && openConfigPop.refresh) openConfigPop.refresh()
}

function positionConfigPopover(elNode, anchorRect, { side = 'top', align = 'start', gap = 6 } = {}) {
    const w = elNode.offsetWidth || 240, h = elNode.offsetHeight || 200
    let left = align === 'end' ? anchorRect.right - w : anchorRect.left
    left = Math.max(6, Math.min(innerWidth - w - 6, left))
    const below = side === 'bottom'
        ? anchorRect.bottom + gap + h <= innerHeight || anchorRect.top < innerHeight / 2
        : anchorRect.top - gap - h < 0
    elNode.style.left = `${left}px`
    if (below) {
        elNode.style.top = `${anchorRect.bottom + gap}px`
        elNode.style.bottom = ''
        elNode.style.maxHeight = `${Math.max(140, innerHeight - anchorRect.bottom - 12)}px`
    } else {
        elNode.style.bottom = `${innerHeight - anchorRect.top + gap}px`
        elNode.style.top = ''
        elNode.style.maxHeight = `${Math.max(140, anchorRect.top - 12)}px`
    }
}

function positionConfigSideSub(subEl, rowRect, rootRect, { anchorBottom = false } = {}) {
    const pad = 12
    const maxCap = anchorBottom ? 390 : 300
    const availH = Math.max(160, Math.min(maxCap, innerHeight - pad * 2))
    subEl.style.maxHeight = `${availH}px`
    const w = subEl.offsetWidth || (anchorBottom ? 300 : 172)
    const h = Math.min(subEl.offsetHeight || 160, availH)
    const rightSpace = innerWidth - rootRect.right - pad
    const leftSpace = rootRect.left - pad
    let left
    if (rightSpace >= w + 4) left = rootRect.right + 4
    else if (leftSpace >= w + 4) left = rootRect.left - w - 4
    else left = Math.max(pad, Math.min(innerWidth - w - pad, rootRect.left))
    subEl.style.left = `${left}px`
    if (anchorBottom && rootRect.bottom > innerHeight / 2) {
        const bottom = Math.max(pad, Math.min(innerHeight - h - pad, innerHeight - rootRect.bottom))
        subEl.style.top = ''
        subEl.style.bottom = `${bottom}px`
        return
    }
    let top = rowRect.top - 4
    if (top + h > innerHeight - pad) top = innerHeight - h - pad
    top = Math.max(pad, top)
    subEl.style.bottom = ''
    subEl.style.top = `${top}px`
}

export function openModelConfigPopover(anchor, {
    getState,
    allowDefault = false,
    defaultOptionLabel = '',
    side = 'bottom',
    align = 'end',
    onSelectModel,
    onSelectEffort,
    onSelectOption,
    onAddProvider = null,
    onManage = null,
    onCatalogModels = null,
    onBrowseMore = null,
} = {}) {
    if (openConfigPop && openConfigPop.anchor === anchor) { closeModelConfigPopover(true); return null }
    closeModelConfigPopover()
    closeMenu()

    const initial = getState()
    const initModel = initial && initial.modelEntry
    const hasParams = !!(initModel && ((initModel.options || []).length > 0 || (initModel.efforts || []).length > 0))
    if (!hasParams) {
        return openModelPicker(anchor, {
            modelsList: (initial && initial.modelsList) || [],
            selectedId: (initial && initial.selectedId) || '',
            defaultId: (initial && initial.defaultId) || '',
            defaultLabel: (initial && initial.defaultLabel) || '',
            allowDefault,
            defaultOptionLabel,
            side,
            align,
            onSelect: onSelectModel,
            onAddProvider,
            onManage,
            onCatalogModels,
            onBrowseMore,
        })
    }

    const root = document.createElement('div')
    root.className = 'menu model-opts-menu'
    root.setAttribute('role', 'menu')
    root.setAttribute('aria-label', tt('模型与选项', 'Model and options'))
    ;(overlayHost() || document.body).append(root)

    const extraCatalog = new Map()
    const apiLoaded = new Set()
    let subEl = null
    let activeSubKey = null
    let hoverTimer = null
    let pickingCatalog = false

    const cancelHover = () => { if (hoverTimer) { clearTimeout(hoverTimer); hoverTimer = null } }
    const clearSub = () => {
        cancelHover()
        if (subEl) { subEl.remove(); subEl = null }
        if (openConfigPop) openConfigPop.sub = null
        activeSubKey = null
        root.querySelectorAll('.mo-row.is-open').forEach((n) => n.classList.remove('is-open'))
    }

    const buildCatalogData = () => {
        const st = getState() || {}
        const listed = (st.modelsList || []).filter((m) => m.enabled !== false)
        const activeId = st.selectedId || ''
        const defaultId = st.defaultId || ''
        const defaultLabel = st.defaultLabel || ''

        const pickFromCatalog = async (provider, modelId, label = '') => {
            if (pickingCatalog) return
            const existing = listed.find((m) => m.provider === provider && m.model === modelId)
            if (existing) {
                closeModelConfigPopover(true)
                if (onSelectModel) await onSelectModel(existing, st.modelsList || listed)
                return
            }
            pickingCatalog = true
            closeModelConfigPopover(true)
            try {
                const kept = await use(provider, modelId, { name: label, fast: isAgent(provider) })
                if (!kept || !kept.entry) {
                    toast((kept && kept.error) || tt('未能切换模型', 'Could not switch model'), { error: true, fix: (kept && kept.fix) || '' })
                    return
                }
                if (Array.isArray(kept.models) && onCatalogModels) onCatalogModels(kept.models)
                if (onSelectModel) await onSelectModel(kept.entry, kept.models || listed)
            } finally {
                pickingCatalog = false
            }
        }

        const buildItems = (query = '') => {
            const items = []
            if (allowDefault) {
                items.push({
                    label: defaultOptionLabel || tt('跟随全局默认', 'Follow global default'),
                    sub: defaultLabel || '',
                    checked: !activeId,
                    run: async () => { closeModelConfigPopover(true); if (onSelectModel) await onSelectModel(null, st.modelsList || listed) },
                })
            }
            const groups = bySource(listed, { activeId: activeId || (st.modelEntry && st.modelEntry.id) || '', defaultId })
            if (!groups.length) {
                items.push({ note: tt('还没有已配置的模型', 'No configured models yet') })
                return items
            }
            const q = String(query || '').trim()
            for (const g of groups) {
                const cat = extraCatalog.get(g.provider) || []
                const savedIds = new Set(g.models.map((m) => m.model))
                const unsaved = cat.filter((x) => !savedIds.has(x.id))
                const inlineCat = isAgent(g.provider)
                    ? unsaved
                    : (q ? filterCatalogModels(unsaved, q, { limit: 15 }).items : [])
                items.push({ head: g.source, badge: g.badge })
                for (const m of g.models) {
                    const lbl = modelLabel(m, { inGroup: true })
                    const isBase = !!(defaultId && m.id === defaultId)
                    const isChecked = allowDefault ? !!(activeId && m.id === activeId) : !!(st.modelEntry && m.id === st.modelEntry.id)
                    items.push({
                        label: lbl,
                        right: isBase && lbl !== tt('默认模型', 'Default model') ? tt('默认', 'Default') : '',
                        checked: isChecked,
                        run: async () => { closeModelConfigPopover(true); if (onSelectModel) await onSelectModel(m, st.modelsList || listed) },
                    })
                }
                for (const x of inlineCat) {
                    const lbl = x.name || modelName(x.id)
                    items.push({
                        label: lbl,
                        sub: lbl !== x.id ? x.id : '',
                        checked: false,
                        run: () => pickFromCatalog(g.provider, x.id, lbl),
                    })
                }
                const hasConcrete = g.models.some((m) => m.model && m.model !== 'default') || inlineCat.length > 0
                const needMore = !isAgent(g.provider) || (!hasConcrete && !extraCatalog.has(g.provider))
                if (needMore) {
                    items.push({
                        label: tt('浏览更多模型…', 'Browse more models…'),
                        icon: 'plus',
                        run: () => {
                            closeModelConfigPopover()
                            const curMod = (st.modelEntry && st.modelEntry.provider === g.provider) ? st.modelEntry.model : ''
                            if (onBrowseMore) return onBrowseMore(g.provider, g.label, curMod)
                            return more(g.provider, g.label, {
                                current: curMod,
                                then: async (kept, allModels) => {
                                    if (Array.isArray(allModels) && onCatalogModels) onCatalogModels(allModels)
                                    if (onSelectModel && kept) await onSelectModel(kept, allModels || listed)
                                },
                            })
                        },
                    })
                }
            }
            return items
        }

        const footer = [
            onAddProvider ? { label: tt('添加提供方…', 'Add provider…'), icon: 'plus', run: () => { closeModelConfigPopover(); onAddProvider() } } : null,
            onManage ? { label: tt('管理模型…', 'Manage models…'), icon: 'settings', run: () => { closeModelConfigPopover(); onManage() } } : null,
        ].filter(Boolean)
        const agentProviders = [...new Set(listed.filter((m) => isAgent(m)).map((m) => m.provider))]
        const apiProviders = [...new Set(listed.filter((m) => !isAgent(m)).map((m) => m.provider))]
        return { buildItems, footer, agentProviders, apiProviders }
    }

    const renderRoot = () => {
        const st = getState() || {}
        const m = st.modelEntry
        if (!m) { closeModelConfigPopover(); return }
        const opts = Array.isArray(m.options) ? m.options : []
        const resolvedOpts = (st.modelOptions && typeof st.modelOptions === 'object') ? st.modelOptions : {}
        const toggles = opts.filter((o) => !!toggleSpec(o))
        const selects = opts.filter((o) => !toggleSpec(o))
        const efforts = Array.isArray(m.efforts) ? m.efforts : []
        const parts = []
        for (const opt of toggles) {
            const spec = toggleSpec(opt)
            const cur = resolvedOpts[opt.id] || ''
            const isOn = cur === spec.on.value
            parts.push(`<button type="button" class="mo-row mo-tog-row" role="menuitemcheckbox" aria-checked="${isOn}" data-mo-tog="${esc(opt.id)}">`
                + `<span class="mo-label">${esc(optionName(opt))}</span>`
                + `<span class="mo-switch${isOn ? ' on' : ''}" aria-hidden="true"></span></button>`)
        }
        for (const opt of selects) {
            const cur = resolvedOpts[opt.id] || ''
            const valLabel = optionValueLabel(opt, cur)
            parts.push(`<button type="button" class="mo-row mo-sub-row${activeSubKey === `opt:${opt.id}` ? ' is-open' : ''}" role="menuitem" aria-haspopup="menu" data-mo-sub="opt:${esc(opt.id)}">`
                + `<span class="mo-label">${esc(optionName(opt))}</span>`
                + `<span class="mo-val">${esc(valLabel)}</span><span class="mo-chev">${icon('right', 12)}</span></button>`)
        }
        if (efforts.length) {
            const effDisplay = st.effortDisplay || effortLabel(st.effort || 'default', m)
            parts.push(`<button type="button" class="mo-row mo-sub-row${activeSubKey === 'effort' ? ' is-open' : ''}" role="menuitem" aria-haspopup="menu" data-mo-sub="effort">`
                + `<span class="mo-label">${esc(tt('思考强度', 'Effort'))}</span>`
                + `<span class="mo-val">${esc(effDisplay)}</span><span class="mo-chev">${icon('right', 12)}</span></button>`)
        }
        if (parts.length) parts.push('<hr>')
        const modelValLabel = (allowDefault && !st.selectedId)
            ? tt('全局默认', 'Global default')
            : modelLabel(m)
        parts.push(`<button type="button" class="mo-row mo-sub-row${activeSubKey === 'model' ? ' is-open' : ''}" role="menuitem" aria-haspopup="menu" data-mo-sub="model">`
            + `<span class="mo-label">${esc(tt('模型', 'Model'))}</span>`
            + `<span class="mo-val">${esc(modelValLabel)}</span><span class="mo-chev">${icon('right', 12)}</span></button>`)
        root.innerHTML = parts.join('')
        positionConfigPopover(root, anchor.getBoundingClientRect(), { side, align, gap: 6 })
    }

    const openSubmenu = (subKey, triggerBtn, { force = false } = {}) => {
        if (!force && activeSubKey === subKey && subEl && subEl.isConnected) return
        clearSub()
        const st = getState() || {}
        const m = st.modelEntry
        if (!m) return
        activeSubKey = subKey
        triggerBtn.classList.add('is-open')
        const sub = document.createElement('div')
        sub.className = 'menu mo-sub' + (subKey === 'model' ? ' model-menu' : '')
        sub.setAttribute('role', 'menu')

        if (subKey === 'model') {
            const { buildItems, footer, agentProviders, apiProviders } = buildCatalogData()
            const renderList = (items, q = '') => {
                const ql = q.trim().toLowerCase()
                let curGrp = ''
                const visible = []
                for (let i = 0; i < items.length; i++) {
                    const it = items[i]
                    if (!it) continue
                    if (it.head !== undefined) { curGrp = `${it.head} ${it.badge || ''}`.trim(); visible.push({ it, i, grp: curGrp }); continue }
                    if (it.note !== undefined) { visible.push({ it, i, grp: '' }); continue }
                    const hay = `${it.label || ''} ${it.sub || ''} ${curGrp}`.toLowerCase()
                    if (!ql || hay.includes(ql)) visible.push({ it, i, grp: curGrp })
                }
                const out = []
                for (let idx = 0; idx < visible.length; idx++) {
                    const { it, i } = visible[idx]
                    if (it.head !== undefined) {
                        const next = visible[idx + 1]
                        if (!next || next.it.head !== undefined) continue
                        out.push(`<div class="mh"><span>${esc(it.head)}</span>${it.badge ? `<em>${esc(it.badge)}</em>` : ''}</div>`)
                    } else if (it.note !== undefined) {
                        out.push(`<div class="mn">${esc(it.note)}</div>`)
                    } else {
                        out.push(`<button type="button" role="menuitemradio" aria-checked="${it.checked ? 'true' : 'false'}" class="mi${it.checked ? ' on' : ''}" data-cat-i="${i}">`
                            + `<span class="mk">${it.checked ? icon('check', 14) : it.icon ? icon(it.icon, 14) : ''}</span>`
                            + `<span class="ml"><b>${esc(it.label)}</b>${it.sub ? `<small>${esc(it.sub)}</small>` : ''}</span>`
                            + `${it.right ? `<span class="mr">${esc(it.right)}</span>` : ''}</button>`)
                    }
                }
                return out.join('') || `<div class="mempty">${esc(tt('没有匹配项', 'No matches'))}</div>`
            }
            let currentItems = buildItems()
            sub.innerHTML = `<div class="mf-wrap">${icon('search', 13)}<input class="mf" type="text" placeholder="${esc(tt('搜索模型或提供方…', 'Search models or providers…'))}"></div>`
                + `<div class="ms">${renderList(currentItems)}</div>`
                + (footer.length ? `<div class="mfoot">${footer.map((it, i) => `<button type="button" role="menuitem" class="mi" data-foot-i="${i}"><span class="mk">${it.icon ? icon(it.icon, 14) : ''}</span><span class="ml"><b>${esc(it.label)}</b></span></button>`).join('')}</div>` : '')
            const body = sub.querySelector('.ms'), input = sub.querySelector('.mf')
            const reposition = () => {
                if (sub.isConnected && root.isConnected) {
                    positionConfigSideSub(sub, triggerBtn.getBoundingClientRect(), root.getBoundingClientRect(), { anchorBottom: true })
                }
            }
            const refreshList = () => { currentItems = buildItems(input.value); body.innerHTML = renderList(currentItems, input.value); reposition() }
            const ensureApiCatalogs = () => {
                for (const provider of apiProviders) {
                    if (apiLoaded.has(provider)) continue
                    apiLoaded.add(provider)
                    offered(provider).then((got) => {
                        if (!sub.isConnected) return
                        extraCatalog.set(provider, (got && Array.isArray(got.models)) ? got.models : [])
                        if (input.value.trim()) refreshList()
                    })
                }
            }
            input.oninput = () => {
                if (input.value.trim()) ensureApiCatalogs()
                refreshList()
            }
            sub.onclick = (e) => {
                const f = e.target.closest('[data-foot-i]')
                if (f) { const it = footer[+f.dataset.footI]; if (it && it.run) it.run(); return }
                const b = e.target.closest('[data-cat-i]')
                if (b) { const it = currentItems[+b.dataset.catI]; if (it && it.run) it.run() }
            }
            for (const provider of agentProviders) {
                offered(provider).then((got) => {
                    if (!sub.isConnected) return
                    extraCatalog.set(provider, (got && Array.isArray(got.models)) ? got.models : [])
                    refreshList()
                })
            }
        } else if (subKey === 'effort') {
            const efforts = Array.isArray(m.efforts) ? m.efforts : []
            const choiceRows = Array.isArray(st.effortChoices) && st.effortChoices.length
                ? st.effortChoices
                : (m.effort_default ? efforts : ['default', ...efforts]).map((lvl) => ({ value: lvl, label: effortLabel(lvl, m) }))
            const cur = st.effortSelected !== undefined ? String(st.effortSelected) : String(st.effort || 'default')
            sub.innerHTML = `<div class="ms">${choiceRows.map((ch) => `<button type="button" role="menuitemradio" aria-checked="${cur === ch.value}" class="mi mo-choice${cur === ch.value ? ' on' : ''}" data-eff="${esc(ch.value)}">`
                + `<span class="ml"><b>${esc(ch.label)}</b></span>`
                + `<span class="mk">${cur === ch.value ? icon('check', 14) : ''}</span></button>`).join('')}</div>`
            sub.onclick = async (e) => {
                const b = e.target.closest('[data-eff]')
                if (!b) return
                const lvl = b.dataset.eff
                if (onSelectEffort) await onSelectEffort(lvl)
                if (root.isConnected) {
                    renderRoot()
                    const t = root.querySelector('[data-mo-sub="effort"]')
                    if (t) openSubmenu('effort', t, { force: true })
                }
            }
        } else if (subKey.startsWith('opt:')) {
            const optId = subKey.slice(4)
            const opt = (m.options || []).find((o) => o.id === optId)
            if (!opt) return
            const resolvedOpts = (st.modelOptions && typeof st.modelOptions === 'object') ? st.modelOptions : {}
            const cur = resolvedOpts[optId] || ''
            sub.innerHTML = `<div class="ms">${(opt.options || []).map((ch) => `<button type="button" role="menuitemradio" aria-checked="${cur === ch.value}" class="mi mo-choice${cur === ch.value ? ' on' : ''}" data-opt-val="${esc(ch.value)}">`
                + `<span class="ml"><b>${esc(optionValueLabel(opt, ch.value))}</b></span>`
                + `<span class="mk">${cur === ch.value ? icon('check', 14) : ''}</span></button>`).join('')}</div>`
            sub.onclick = async (e) => {
                const b = e.target.closest('[data-opt-val]')
                if (!b) return
                if (onSelectOption) await onSelectOption(optId, b.dataset.optVal)
                if (root.isConnected) {
                    renderRoot()
                    const t = root.querySelector(`[data-mo-sub="opt:${optId}"]`)
                    if (t) openSubmenu(subKey, t, { force: true })
                }
            }
        }

        ;(overlayHost() || document.body).append(sub)
        sub.addEventListener('mouseenter', cancelHover)
        if (force) sub.style.animation = 'none'
        subEl = sub
        if (openConfigPop) openConfigPop.sub = sub
        positionConfigSideSub(sub, triggerBtn.getBoundingClientRect(), root.getBoundingClientRect(), { anchorBottom: subKey === 'model' })
        if (subKey === 'model') {
            const inp = sub.querySelector('.mf')
            if (inp) inp.focus()
        }
    }

    root.onclick = async (e) => {
        cancelHover()
        const tog = e.target.closest('[data-mo-tog]')
        if (tog) {
            const st = getState() || {}
            const m = st.modelEntry
            const opt = ((m && m.options) || []).find((o) => o.id === tog.dataset.moTog)
            const spec = opt && toggleSpec(opt)
            if (!spec) return
            const resolvedOpts = (st.modelOptions && typeof st.modelOptions === 'object') ? st.modelOptions : {}
            const cur = resolvedOpts[opt.id] || ''
            const nextVal = cur === spec.on.value ? spec.off.value : spec.on.value
            if (onSelectOption) await onSelectOption(opt.id, nextVal)
            if (root.isConnected) renderRoot()
            return
        }
        const subBtn = e.target.closest('[data-mo-sub]')
        if (subBtn) openSubmenu(subBtn.dataset.moSub, subBtn)
    }
    root.onmousemove = (e) => {
        const subBtn = e.target.closest('[data-mo-sub]')
        if (subBtn) {
            const nextKey = subBtn.dataset.moSub
            if (nextKey === activeSubKey) { cancelHover(); return }
            cancelHover()
            const delay = activeSubKey ? 130 : 0
            if (!delay) { openSubmenu(nextKey, subBtn); return }
            hoverTimer = setTimeout(() => {
                hoverTimer = null
                if (root.isConnected && subBtn.isConnected) openSubmenu(nextKey, subBtn)
            }, delay)
            return
        }
        if (e.target.closest('[data-mo-tog]') && activeSubKey) {
            cancelHover()
            hoverTimer = setTimeout(() => { hoverTimer = null; if (root.isConnected) clearSub() }, 130)
        }
    }

    const onOutside = (e) => {
        if (!root.contains(e.target) && !(subEl && subEl.contains(e.target)) && !(anchor && anchor.contains(e.target))) closeModelConfigPopover()
    }
    const onKey = (e) => { if (e.key === 'Escape') { e.preventDefault(); closeModelConfigPopover(true) } }
    const onGone = () => closeModelConfigPopover()
    document.addEventListener('mousedown', onOutside, true)
    document.addEventListener('keydown', onKey, true)
    addEventListener('resize', onGone)
    addEventListener('blur', onGone)
    if (anchor) { anchor.setAttribute('aria-haspopup', 'menu'); anchor.setAttribute('aria-expanded', 'true') }
    openConfigPop = {
        root, sub: null, anchor, refresh: renderRoot,
        off: () => {
            document.removeEventListener('mousedown', onOutside, true)
            document.removeEventListener('keydown', onKey, true)
            removeEventListener('resize', onGone)
            removeEventListener('blur', onGone)
        },
    }
    renderRoot()
    return openConfigPop
}
