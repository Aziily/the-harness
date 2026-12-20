// Pure settings helpers shared by Settings UI and tests (zero DOM dependencies).
// Mirrors canonical page structure from src/harness/settings.py (CATALOG_PAGES).

export const PAGE_ALIASES = {
    models: 'model',
    permissions: 'safety',
    computer: 'safety',
    instructions: 'rules',
    connectors: 'mcp',
    integrations: 'mcp',
    personalization: 'profile',
    data: 'profile',
    memory: 'learned',
    capabilities: 'access',
    tools: 'access',
}

export const GLOBAL_PAGES = ['general', 'model', 'safety', 'rules', 'skills', 'mcp', 'packages', 'about']
export const IDENTITY_PAGES = ['profile', 'access', 'learned', 'channels', 'budget', 'usage']
export const ALL_PAGE_IDS = [...GLOBAL_PAGES, ...IDENTITY_PAGES]

export function resolveSection(id) {
    const raw = String(id || '').trim().toLowerCase()
    const mapped = PAGE_ALIASES[raw] || raw
    return ALL_PAGE_IDS.includes(mapped) ? mapped : 'general'
}

export function isIdentityPage(id) {
    return IDENTITY_PAGES.includes(resolveSection(id))
}

// Sort identities: active/current first, then non-retired before retired, then most recently active, then display name / id.
export function sortIdentities(identities, currentId = '') {
    const list = Array.isArray(identities) ? [...identities] : []
    return list.sort((a, b) => {
        const aCur = (a.id === currentId || !!a.current) ? 1 : 0
        const bCur = (b.id === currentId || !!b.current) ? 1 : 0
        if (aCur !== bCur) return bCur - aCur
        const aMoved = a.moved ? 1 : 0
        const bMoved = b.moved ? 1 : 0
        if (aMoved !== bMoved) return aMoved - bMoved
        const aTime = Number(a.last_active) || 0
        const bTime = Number(b.last_active) || 0
        if (aTime !== bTime) return bTime - aTime
        const aName = String(a.name || a.id || '').toLowerCase()
        const bName = String(b.name || b.id || '').toLowerCase()
        return aName.localeCompare(bName)
    })
}

export function filterIdentities(identities, query = '', currentId = '') {
    const sorted = sortIdentities(identities, currentId)
    const q = String(query || '').trim().toLowerCase()
    if (!q) return sorted
    return sorted.filter((i) => {
        const hay = [i.name, i.id, i.model_name, i.model].filter(Boolean).join(' ').toLowerCase()
        return hay.includes(q)
    })
}

function formatUsd(v) {
    const n = Number(v) || 0
    return n > 0 && n < 0.01 ? `$${n.toFixed(4)}` : `$${n.toFixed(2)}`
}

// Unified second line for Ghost Bot switcher rows (sidebar & settings):
// "<id> · <N> 个环境 · $<cost> 今天" / "<id> · <N> places · $<cost> today".
// Omits today's cost segment when budget/cost tracking is unavailable (e.g. ACP agents).
export function identitySubtitle(identity, { lang = 'en', placesCount, todayCostUsd } = {}) {
    const row = identity || {}
    const id = String(row.id || '')
    if (row.moved) {
        return [id, lang === 'zh' ? '已停用' : 'Retired'].filter(Boolean).join(' · ')
    }
    const places = placesCount != null ? Number(placesCount) || 0 : Number(row.places_count) || 0
    const placesText = lang === 'zh' ? `${places} 个环境` : `${places} place${places === 1 ? '' : 's'}`
    const budgetOk = row.budget_available !== false && !(todayCostUsd == null && row.today_cost_usd === null)
    if (!budgetOk) return [id, placesText].filter(Boolean).join(' · ')
    const cost = todayCostUsd != null ? Number(todayCostUsd) || 0 : Number(row.today_cost_usd) || 0
    const costText = `${formatUsd(cost)} ${lang === 'zh' ? '今天' : 'today'}`
    return [id, placesText, costText].filter(Boolean).join(' · ')
}

// Clean slug for identity id from display name.
export function slugifyIdentityId(name) {
    return String(name || '')
        .toLowerCase()
        .replace(/[^a-z0-9_-]+/g, '-')
        .replace(/^-+|-+$/g, '')
        .slice(0, 64)
}

// Extract compact human tags from bracketed model variants, e.g.:
// "grok-4.7[context=256k,reasoning effort=high,fast=true]" -> "256k · Fast"
export function modelVariantTags(modelId, lang = 'en') {
    const raw = String(modelId || '')
    const match = raw.match(/\[([^\]]+)\]/)
    if (!match) return ''
    const tags = []
    for (const part of match[1].split(',')) {
        const idx = part.indexOf('=')
        if (idx < 0) continue
        const k = part.slice(0, idx).trim().toLowerCase()
        const v = part.slice(idx + 1).trim()
        if (!v || v === 'false' || v === 'off' || v === 'default' || v === 'none') continue
        if (k === 'fast' && (v === 'true' || v === '1' || v === 'on')) {
            tags.push(lang === 'zh' ? '快速' : 'Fast')
        } else if (k === 'context') {
            tags.push(v)
        } else if (k === 'thinking' && (v === 'true' || v === '1' || v === 'on')) {
            tags.push(lang === 'zh' ? '思考' : 'Thinking')
        } else if (k.includes('effort')) {
            const zh = { minimal: '最少', low: '低', medium: '中', high: '高', xhigh: '很高', max: '最高', ultra: '极高' }
            tags.push(lang === 'zh' ? `${zh[v.toLowerCase()] || v}思考` : `${v} effort`)
        } else {
            tags.push(`${k}=${v}`)
        }
    }
    return tags.join(' · ')
}

// Search all shown settings across schema (returns grouped matches with canonical page id).
export function searchSettings(schema, ownSchema, query, lang = 'en') {
    const q = String(query || '').trim().toLowerCase()
    if (!q) return []
    const seen = new Set()
    const out = []
    const inspect = (name, spec) => {
        if (!spec || spec.shown === false || seen.has(name)) return
        if (Array.isArray(spec.surfaces) && spec.surfaces.length && !spec.surfaces.includes('app')) return
        seen.add(name)
        const titleObj = spec.title || {}
        const title = (lang === 'zh' ? titleObj.zh || titleObj.en : titleObj.en || titleObj.zh) || name
        const details = [spec.hint, spec.placeholder, spec.about || spec.description]
            .map((text) => typeof text === 'string' ? text : text?.[lang] || text?.en || text?.zh || '').join(' ')
        const optionsText = Array.isArray(spec.options)
            ? spec.options.map((o) => `${o.value} ${o.en || ''} ${o.zh || ''}`).join(' ')
            : ''
        const hay = `${name} ${titleObj.en || ''} ${titleObj.zh || ''} ${details} ${optionsText}`.toLowerCase()
        if (!hay.includes(q)) return
        const score = title.toLowerCase().includes(q) ? 3 : name.toLowerCase().includes(q) ? 2 : 1
        out.push({
            name,
            title,
            page: resolveSection(spec.page || (spec.scope === 'identity' ? 'profile' : 'general')),
            scope: spec.scope === 'identity' ? 'identity' : 'global',
            advanced: !!spec.advanced,
            score,
        })
    }
    for (const [sec, keys] of Object.entries(schema || {})) {
        if (!keys || typeof keys !== 'object') continue
        for (const [k, spec] of Object.entries(keys)) inspect(`${sec}.${k}`, spec)
    }
    for (const [name, spec] of Object.entries(ownSchema || {})) inspect(name, spec)
    return out.sort((a, b) => b.score - a.score || a.name.localeCompare(b.name))
}

// Filter, sort and paginate usage breakdown rows.
export function filterUsageRows(rows, { query = '', sortBy = 'calls', hideDeleted = false, limit = 10, labelOf = null } = {}) {
    const q = String(query || '').trim().toLowerCase()
    const filtered = (Array.isArray(rows) ? rows : []).filter((r) => {
        if (hideDeleted && r.there === false) return false
        if (!q) return true
        const label = labelOf ? String(labelOf(r) || '') : String(r.title || r.model || r.id || r.chat || '')
        return label.toLowerCase().includes(q)
    })
    const num = (v) => Number(v) || 0
    filtered.sort((a, b) => {
        if (sortBy === 'cost_usd') return (num(b.cost_usd) + num(b.plan_usd) * 1e-6) - (num(a.cost_usd) + num(a.plan_usd) * 1e-6) || num(b.calls) - num(a.calls)
        if (sortBy === 'seconds') return num(b.seconds) - num(a.seconds) || num(b.calls) - num(a.calls)
        if (sortBy === 'last') return num(b.last) - num(a.last) || num(b.calls) - num(a.calls)
        return num(b.calls) - num(a.calls) || num(b.cost_usd) - num(a.cost_usd)
    })
    const total = filtered.length
    const shown = limit > 0 ? filtered.slice(0, limit) : filtered
    return { rows: shown, total, more: Math.max(0, total - shown.length) }
}

// ── Ghost Bot Optimize Modal State Helpers (pure, zero DOM) ──
// Recommendation rules live in Python SSOT: packages/agent/harness_agent/identity/optimize.py
// served via GET /api/agent/optimize.

function settingTitle(schema, key, lang, fallback) {
    const spec = (schema && schema[key]) || {}
    const t = spec.title || {}
    return (lang === 'zh' ? t.zh || t.en : t.en || t.zh) || fallback || key
}

function valuesEqual(a, b) {
    if (a === b) return true
    if (a == null || b == null) return false
    if (typeof a === 'number' || typeof b === 'number') {
        const na = Number(a), nb = Number(b)
        if (Number.isFinite(na) && Number.isFinite(nb)) return Math.abs(na - nb) < 1e-9
    }
    return String(a) === String(b)
}

export function shortenHomePath(fullPath, homeDir = '') {
    const raw = String(fullPath || '').trim()
    const home = String(homeDir || '').trim().replace(/[\\/]+$/, '')
    if (!raw || !home) return raw
    if (raw === home) return '~'
    if (raw.startsWith(`${home}/`) || raw.startsWith(`${home}\\`)) {
        return `~${raw.slice(home.length)}`
    }
    return raw
}

export function normalizeOptimizeRecommendation(rec) {
    if (!rec || !rec.key) return null
    return {
        key: rec.key,
        actionKind: rec.action_kind ?? rec.actionKind ?? 'accept',
        icon: rec.icon || 'sliders',
        title: rec.title || rec.key,
        currentValue: rec.current_value !== undefined ? rec.current_value : rec.currentValue,
        recommendedValue: rec.recommended_value !== undefined ? rec.recommended_value : rec.recommendedValue,
        fromLabel: rec.from_label !== undefined ? rec.from_label : (rec.fromLabel || ''),
        toLabel: rec.to_label !== undefined ? rec.to_label : (rec.toLabel || ''),
    }
}

export function mergeOptimizeModalItems({
    recommendations = [],
    dismissed = {},
    applied = {},
    values = {},
    schema = {},
    lang = 'en',
} = {}) {
    const dismissedMap = dismissed && typeof dismissed === 'object' ? dismissed : {}
    const appliedMap = applied && typeof applied === 'object' ? applied : {}
    const cleanedApplied = {}
    for (const [key, entry] of Object.entries(appliedMap)) {
        if (!entry || typeof entry !== 'object') continue
        if (valuesEqual(values[key], entry.appliedValue)) {
            cleanedApplied[key] = entry
        }
    }

    const items = []
    const seen = new Set()
    let pendingCount = 0
    let dismissedCount = 0

    for (const rawRec of (Array.isArray(recommendations) ? recommendations : [])) {
        const rec = normalizeOptimizeRecommendation(rawRec)
        if (!rec) continue
        if (Object.prototype.hasOwnProperty.call(cleanedApplied, rec.key)) {
            const entry = cleanedApplied[rec.key]
            if (rec.actionKind === 'pick_project' || valuesEqual(rec.recommendedValue, entry.appliedValue)) {
                seen.add(rec.key)
                items.push({
                    ...rec,
                    actionKind: rec.actionKind || entry.actionKind || 'accept',
                    title: settingTitle(schema, rec.key, lang, rec.title || entry.title || rec.key),
                    fromLabel: entry.fromLabel || rec.fromLabel,
                    toLabel: entry.toLabel || rec.toLabel,
                    recommendedValue: entry.appliedValue,
                    hadOwn: !!entry.hadOwn,
                    prevOwn: entry.prevOwn ?? null,
                    state: 'accepted',
                })
                continue
            }
        }
        if (Object.prototype.hasOwnProperty.call(dismissedMap, rec.key)
            && valuesEqual(dismissedMap[rec.key], rec.recommendedValue)) {
            dismissedCount += 1
            seen.add(rec.key)
            continue
        }
        seen.add(rec.key)
        pendingCount += 1
        items.push({ ...rec, state: 'pending' })
    }

    for (const [key, entry] of Object.entries(cleanedApplied)) {
        if (seen.has(key)) continue
        seen.add(key)
        items.push({
            key,
            actionKind: entry.actionKind || 'accept',
            icon: entry.icon || 'sliders',
            title: settingTitle(schema, key, lang, entry.title || key),
            currentValue: entry.prevOwn ?? null,
            recommendedValue: entry.appliedValue,
            fromLabel: entry.fromLabel || '',
            toLabel: entry.toLabel || String(entry.appliedValue ?? ''),
            hadOwn: !!entry.hadOwn,
            prevOwn: entry.prevOwn ?? null,
            state: 'accepted',
        })
    }

    return { items, pendingCount, dismissedCount, cleanedApplied }
}

export function reconcileOptimizeSessionItems(sessionItems, freshItems) {
    const freshByKey = new Map((Array.isArray(freshItems) ? freshItems : []).filter((it) => it && it.key).map((it) => [it.key, it]))
    const out = []
    for (const item of (Array.isArray(sessionItems) ? sessionItems : [])) {
        if (!item || !item.key) continue
        const fresh = freshByKey.get(item.key)
        if (item.state === 'accepted') {
            out.push(fresh && fresh.state === 'accepted'
                ? {
                    ...item,
                    actionKind: fresh.actionKind || item.actionKind || 'accept',
                    hadOwn: !!fresh.hadOwn,
                    prevOwn: fresh.prevOwn ?? null,
                    fromLabel: fresh.fromLabel || item.fromLabel,
                    toLabel: fresh.toLabel || item.toLabel,
                }
                : item)
            continue
        }
        if (fresh && fresh.state === 'pending') {
            out.push({
                ...item,
                actionKind: fresh.actionKind || item.actionKind || 'accept',
                recommendedValue: fresh.recommendedValue,
                fromLabel: fresh.fromLabel,
                toLabel: fresh.toLabel,
            })
        }
    }
    return out
}
