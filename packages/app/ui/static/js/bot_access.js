// Shared bidirectional per-bot capability access helpers & Bot Access dropdown menu
// consumed by Global › MCP, Global › Skills, and Ghost Bot › Tools & Access.
// Mirrors src/harness/access.py semantics (locked by cross-language parity tests).
import { esc, tt } from './i18n.js'
import { post } from './api.js'
import { menu, said, toast } from './ui.js'
import { icon } from './icons.js'
import { renderAvatarHtml } from './avatars.js'
import { sortIdentities } from './settings_logic.js'

function cleanNames(raw) {
    if (!Array.isArray(raw)) return []
    const out = []
    for (const item of raw) {
        const name = String(item ?? '').trim()
        if (name) out.push(name)
    }
    return out
}

export function allowsAccessItem(access, domain, name) {
    const clean = String(name ?? '').trim()
    if (!clean) return false
    const pol = access && typeof access === 'object' ? access : {}
    const mode = String(pol.mode ?? '').trim().toLowerCase() === 'selected' ? 'selected' : 'all'
    const bucket = pol[domain] && typeof pol[domain] === 'object' ? pol[domain] : {}
    const allow = cleanNames(bucket.allow)
    const deny = cleanNames(bucket.deny)
    return mode === 'selected' ? allow.includes(clean) : !deny.includes(clean)
}

export function allowsAccessCapability(access, cap) {
    const pol = access && typeof access === 'object' ? access : {}
    const caps = pol.capabilities && typeof pol.capabilities === 'object' ? pol.capabilities : {}
    return Object.prototype.hasOwnProperty.call(caps, cap) ? Boolean(caps[cap]) : true
}

export function botAccessSummary(identities, domain, name) {
    const activeBots = (Array.isArray(identities) ? identities : []).filter((i) => i && !i.moved)
    const grantedIds = activeBots
        .filter((i) => allowsAccessItem(i.access, domain, name))
        .map((i) => i.id)
    const total = activeBots.length
    const count = grantedIds.length
    const allGranted = total > 0 && count === total
    let label
    if (!total) {
        label = tt('无', 'None')
    } else if (allGranted) {
        label = tt(`全部 (${total})`, `All bots (${total})`)
    } else if (count === 0) {
        label = tt('无', 'None')
    } else if (count === 1) {
        const hit = activeBots.find((b) => b.id === grantedIds[0])
        label = hit ? (hit.name || hit.id) : `${count}/${total}`
    } else {
        label = tt(`${count}/${total} 个`, `${count}/${total} bots`)
    }
    return { grantedIds, activeBots, allGranted, count, total, label }
}

export function botAccessPillHtml(identities, domain, name, { extraCls = '', disabled = false } = {}) {
    const summary = botAccessSummary(identities, domain, name)
    const cls = ['ba-pill', summary.count === 0 ? 'is-none' : '', extraCls].filter(Boolean).join(' ')
    return `<button type="button" class="${cls}" data-bot-access="${esc(domain)}" data-item="${esc(name)}"${disabled ? ' disabled' : ''} aria-haspopup="menu">`
        + `<span class="ba-lbl">${esc(summary.label)}</span>${icon('down', 11)}</button>`
}

export function openBotAccessMenu(anchor, { identities = [], currentId = '', domain, name, onUpdated } = {}) {
    const sorted = sortIdentities((Array.isArray(identities) ? identities : []).filter((i) => i && !i.moved), currentId)
    const summary = botAccessSummary(sorted, domain, name)
    const allIds = sorted.map((b) => b.id)

    const applyBulk = async (bots) => {
        const r = await post('/api/agent/access', { action: 'set_item_bots', domain, name, bots })
        if (!r.ok) return said(r)
        toast(tt('已更新权限', 'Access updated'))
        if (onUpdated) await onUpdated(r.data)
    }
    const applyOne = async (botId, nextAllowed) => {
        const r = await post('/api/agent/access', { identity: botId, action: 'set_item', domain, name, allowed: nextAllowed })
        if (!r.ok) return said(r)
        toast(tt('已更新权限', 'Access updated'))
        if (onUpdated) await onUpdated(r.data)
    }

    menu(anchor, [
        { head: tt('Bot 访问权限', 'Bot access') },
        {
            label: tt('全部允许', 'All bots'),
            checked: summary.allGranted,
            run: () => applyBulk(allIds),
        },
        {
            label: tt('全部关闭', 'None'),
            checked: summary.count === 0,
            run: () => applyBulk([]),
        },
        '-',
        ...sorted.map((bot) => {
            const on = allowsAccessItem(bot.access, domain, name)
            const modeTag = bot.access && bot.access.mode === 'selected' ? tt('白名单', 'selected') : ''
            return {
                label: bot.name || bot.id,
                avatarHtml: renderAvatarHtml(bot, { size: 20 }),
                right: modeTag,
                checked: on,
                run: () => applyOne(bot.id, !on),
            }
        }),
    ], {
        side: 'bottom',
        align: 'end',
        label: tt(`管理 ${name} 的访问权限`, `Manage access for ${name}`),
    })
}
