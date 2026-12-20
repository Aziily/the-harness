// Settings › Tools & Access (Identity): per-bot access control matrix consuming
// mode & capability labels directly from the backend SSOT (`catalog` on /api/agent/access).
import { esc, tt, language } from '../i18n.js'
import { post, failed } from '../api.js'
import { row, mark, toggle, empty, problem, toast, said, selectTriggerHtml, wireSelect } from '../ui.js'
import { allowsAccessItem, allowsAccessCapability } from '../bot_access.js'

export const identity = true
let lastSnap = null

function localized(obj, fallback = '') {
    if (!obj || typeof obj !== 'object') return String(fallback || '')
    const lang = language()
    return String(obj[lang] || obj.en || obj.zh || fallback || '')
}

function modeOptionsOf(snap) {
    const raw = snap && snap.catalog && Array.isArray(snap.catalog.modes) ? snap.catalog.modes : []
    if (raw.length) {
        return raw.map((m) => ({ value: m.value, label: localized(m, m.value) }))
    }
    return [
        { value: 'all', label: tt('默认继承全局', 'Inherit global') },
        { value: 'selected', label: tt('仅允许勾选', 'Selected only') },
    ]
}

export async function draw(ctx) {
    const snap = await ctx.get('/api/agent/access', { identity: ctx.id })
    if (!snap) {
        lastSnap = null
        return problem(failed.get('/api/agent/access'), { title: tt('无法加载访问权限', 'Failed to load access policy'), retry: 'settings' })
    }
    lastSnap = snap
    const identRow = ((ctx.app && ctx.app.identities) || []).find((i) => i.id === ctx.id)
    const retired = !!(identRow && identRow.moved)
    const pol = snap.access || { mode: 'all', mcp: { allow: [], deny: [] }, skills: { allow: [], deny: [] }, capabilities: {} }
    const mode = pol.mode === 'selected' ? 'selected' : 'all'
    const modeOpts = modeOptionsOf(snap)
    const modeLabel = (modeOpts.find((o) => o.value === mode) || modeOpts[0]).label
    const modeSpec = ctx.spec ? ctx.spec('access.mode') : null
    const modeTitle = localized(modeSpec && modeSpec.title, tt('新增全局工具与技能', 'New global tools & skills'))

    const mcps = (snap.mcp_servers || []).filter((s) => s && s.name)
    const mcpGranted = mcps.filter((s) => s.enabled !== false && allowsAccessItem(pol, 'mcp', s.name)).length

    const gSkills = (snap.global_skills || []).filter((s) => s && s.name && !s.locked)
    const globalSkillNames = new Set(gSkills.map((s) => s.name))
    const skillGranted = gSkills.filter((s) => s.on !== false && allowsAccessItem(pol, 'skills', s.name)).length
    const learned = (snap.learned_skills || []).filter((s) => s && s.name && !s.archived)

    const caps = snap.capabilities || {}
    const capSpecs = (snap.catalog && Array.isArray(snap.catalog.capabilities) ? snap.catalog.capabilities : [])

    const defaultRow = `<div class="lg">${tt('默认策略', 'Default access')}</div>`
        + `<div class="sr" data-acc-mode-row><div><b id="sr-acc-mode">${esc(modeTitle)}</b></div>`
        + `<div class="ctl">${selectTriggerHtml({ cls: 'field', value: mode, label: modeLabel, attrs: `aria-labelledby="sr-acc-mode" data-acc-mode${retired ? ' disabled' : ''}` })}</div></div>`

    const mcpRows = mcps.length
        ? mcps.map((s) => {
            const globalOff = s.enabled === false
            const allowed = !globalOff && allowsAccessItem(pol, 'mcp', s.name)
            const toolsMeta = s.tools_all != null ? tt(`${s.tools_on ?? s.tools_all} 个工具`, `${s.tools_on ?? s.tools_all} tool${(s.tools_on ?? s.tools_all) === 1 ? '' : 's'}`) : ''
            const sub = [toolsMeta, globalOff ? tt('全局已关闭', 'off globally') : s.state || ''].filter(Boolean).join(' · ')
            return row({
                title: esc(s.title || s.name),
                sub: esc(sub),
                marks: globalOff ? mark(tt('全局关闭', 'global off'), 'off') : '',
                actions: toggle(allowed, s.title || s.name, `data-acc-item="mcp" data-name="${esc(s.name)}"${globalOff || retired ? ' disabled' : ''}`),
            })
        }).join('')
        : empty(tt('暂无 MCP 服务', 'No MCP servers'), '')

    const skillRows = gSkills.length
        ? gSkills.map((s) => {
            const globalOff = s.on === false || !!s.problem
            const allowed = !globalOff && allowsAccessItem(pol, 'skills', s.name)
            const sub = [s.package || (s.origin && s.origin.from) || (s.source === 'built-in' ? tt('内置', 'built-in') : s.path || ''), globalOff ? tt('全局已关闭', 'off globally') : ''].filter(Boolean).join(' · ')
            return row({
                title: esc(s.name),
                sub: esc(sub),
                marks: globalOff ? mark(tt('全局关闭', 'global off'), 'off') : '',
                actions: toggle(allowed, s.name, `data-acc-item="skills" data-name="${esc(s.name)}"${globalOff || retired ? ' disabled' : ''}`),
            })
        }).join('')
        : empty(tt('暂无全局技能', 'No global skills'), '')

    const learnedRows = learned.length
        ? learned.map((s) => {
            const promoted = globalSkillNames.has(s.name)
            const sub = [s.evidence || '', s.uses ? tt(`使用 ${s.uses} 次`, `${s.uses} use${s.uses === 1 ? '' : 's'}`) : ''].filter(Boolean).join(' · ')
            return row({
                title: esc(s.name),
                sub: esc(sub),
                marks: promoted ? mark(tt('已全局共享', 'shared globally'), 'eff') : '',
                actions: retired
                    ? ''
                    : `<button type="button" class="lb" data-acc-promote="${esc(s.name)}">${promoted ? tt('更新全局副本', 'Update global') : tt('共享到全局', 'Share to Global')}</button>`,
            })
        }).join('')
        : empty(tt('暂无习得技能', 'No learned skills'), '')

    const capRows = capSpecs.map((spec) => {
        const key = spec.id
        const globalOff = caps[key] && caps[key].global_on === false
        const on = !globalOff && allowsAccessCapability(pol, key)
        const title = localized(spec.title, key)
        const sub = globalOff ? localized(spec.global_off_note, tt('全局已关闭', 'off globally')) : String(spec.tag || key)
        return row({
            title: esc(title),
            sub: esc(sub),
            marks: globalOff ? mark(tt('全局关闭', 'global off'), 'off') : '',
            actions: toggle(on, title, `data-acc-cap="${esc(key)}"${globalOff || retired ? ' disabled' : ''}`),
        })
    }).join('')

    return `<div data-access-page>`
        + defaultRow
        + `<div class="lg"><span>${tt('MCP 服务', 'MCP servers')} (${mcpGranted}/${mcps.length})</span><button type="button" class="lb" data-act="settings-jump" data-arg="connectors">${tt('管理 MCP…', 'Manage MCP…')}</button></div>`
        + mcpRows
        + `<div class="lg"><span>${tt('全局技能', 'Global skills')} (${skillGranted}/${gSkills.length})</span></div>`
        + skillRows
        + `<div class="lg"><span>${esc(tt(`${ctx.name || ctx.id} 习得技能`, `Learned by ${ctx.name || ctx.id}`))} (${learned.length})</span></div>`
        + learnedRows
        + `<div class="lg"><span>${tt('系统能力', 'System capabilities')}</span></div>`
        + capRows
        + `</div>`
}

export function wire(ctx, pane) {
    if (!lastSnap) return
    const modeBtn = pane.querySelector('[data-acc-mode]')
    if (modeBtn && !modeBtn.disabled) {
        const modeOpts = modeOptionsOf(lastSnap)
        wireSelect(modeBtn, {
            options: modeOpts,
            value: (lastSnap.access && lastSnap.access.mode) || 'all',
            align: 'end',
            onChange: async (nextMode) => {
                const r = await post('/api/agent/access', { identity: ctx.id, action: 'set_mode', mode: nextMode })
                if (!r.ok) return said(r)
                toast(tt('已保存', 'Saved'))
                return ctx.reload()
            },
        })
    }

    const root = pane.querySelector('[data-access-page]')
    if (!root) return
    root.onclick = async (e) => {
        const itemBtn = e.target.closest('[data-acc-item]')
        if (itemBtn && !itemBtn.disabled) {
            const domain = itemBtn.dataset.accItem
            const name = itemBtn.dataset.name
            const nextAllowed = itemBtn.getAttribute('aria-checked') !== 'true'
            itemBtn.disabled = true
            const r = await post('/api/agent/access', { identity: ctx.id, action: 'set_item', domain, name, allowed: nextAllowed })
            itemBtn.disabled = false
            if (!r.ok) return said(r)
            toast(tt('已更新权限', 'Access updated'))
            return ctx.reload()
        }
        const capBtn = e.target.closest('[data-acc-cap]')
        if (capBtn && !capBtn.disabled) {
            const capability = capBtn.dataset.accCap
            const nextAllowed = capBtn.getAttribute('aria-checked') !== 'true'
            capBtn.disabled = true
            const r = await post('/api/agent/access', { identity: ctx.id, action: 'set_capability', capability, allowed: nextAllowed })
            capBtn.disabled = false
            if (!r.ok) return said(r)
            toast(tt('已更新权限', 'Access updated'))
            return ctx.reload()
        }
        const promBtn = e.target.closest('[data-acc-promote]')
        if (promBtn && !promBtn.disabled) {
            const name = promBtn.dataset.accPromote
            promBtn.disabled = true
            const r = await post('/api/agent/access', { identity: ctx.id, action: 'promote_skill', name })
            promBtn.disabled = false
            if (!r.ok) return said(r)
            toast(tt(`已共享到全局：${name}`, `Shared to Global: ${name}`))
            return ctx.reload()
        }
    }
}

export function actions() {}
