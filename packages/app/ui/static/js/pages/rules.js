// Settings › Rules (Global): global ~/.harness/AGENTS.md, registered project AGENTS.md / CLAUDE.md,
// active identity persona files (with Personality editor shortcut on SOUL.md), and instruction-file
// discovery policy (instructions.*).
import { esc, tt } from '../i18n.js'
import { post, failed } from '../api.js'
import { empty, problem, toast, said } from '../ui.js'
import { icon } from '../icons.js'
import { sashHtml } from '../sash.js'
import { ruleKey, collectRuleGroups } from '../rules_logic.js'
import { openPersonalityEditor } from '../bot_wizard.js'

export const identity = false
export const split = true

let selectedRule = null // "global:AGENTS.md", "project:<place>:<name>", or "persona:<name>"
let lastData = null

const chatScope = (app) => (
    app && app.chatScope ? app.chatScope()
        : (app && app.isDraft && app.isDraft()
            ? (app.draft && app.draft.place ? { place: app.draft.place } : {})
            : (app && app.chat ? { chat: app.chat } : {}))
)

export function onOpen(opts) {
    if (opts && opts.rule) selectedRule = opts.rule
}

function groupedRules(got) {
    return collectRuleGroups(got, {
        includePersona: true,
        labels: {
            global: tt('本机', 'Global'),
            project: tt('项目', 'Project'),
            persona: tt('身份人设', 'Persona'),
        },
    })
}

function findRule(flat, key) {
    if (!key) return null
    return flat.find((f) => ruleKey(f) === key || `${f.scope}:${f.name}` === key) || null
}

function renderDetail(cur) {
    if (!cur) return empty(tt('暂无规则文件', 'No rule files'), '')
    const personalityBtn = cur.scope === 'persona' && cur.name === 'SOUL.md'
        ? `<button type="button" class="b" data-rl-personality>${tt('性格设置…', 'Personality…')}</button>`
        : ''
    return `<div class="cu-ins-head">`
        + `<div><h3>${esc(cur.title || cur.name)}</h3><p class="cu-sub">${esc(cur.path || '')}</p></div>`
        + `<div class="cu-ins-acts"><span class="cu-dirty" data-dirty hidden>${tt('未保存', 'Unsaved')}</span>${personalityBtn}<button type="button" class="b" data-rl-save>${tt('保存', 'Save')}</button></div>`
        + `</div>`
        + `<textarea class="cu-editor" data-rl-text spellcheck="false" placeholder="# ${esc(cur.name)}">${esc(cur.text || '')}</textarea>`
}

export async function draw(ctx) {
    const app = ctx.app || {}
    const identId = (app.identity && app.identity.id) || ctx.id
    const got = await ctx.get('/api/app/rules', { identity: identId, ...chatScope(app) })
    if (!got) {
        lastData = null
        return problem(failed.get('/api/app/rules'), { title: tt('无法加载规则文件', 'Failed to load rules'), retry: 'settings' })
    }
    lastData = { got, identId, scopeParams: chatScope(app) }
    const { groups, flat } = groupedRules(got)
    const cur = findRule(flat, selectedRule) || flat[0] || null
    selectedRule = cur ? ruleKey(cur) : null
    if (ctx.setDirty) ctx.setDirty(false)

    const policyHtml = `<div class="st-policy-strip">`
        + ctx.setting('instructions.load')
        + ctx.setting('instructions.files')
        + ctx.setting('instructions.root_markers')
        + ctx.setting('instructions.max_bytes')
        + ctx.setting('instructions.exclude')
        + `<div data-adv-slot></div>`
        + `</div>`

    const listHtml = groups.length
        ? groups.map((g) => `<div class="cu-sec">${esc(g.label)}</div>` + g.items.map((f) => {
            const key = ruleKey(f)
            return `<button type="button" class="cu-item${key === selectedRule ? ' on' : ''}" data-rl-sel="${esc(key)}">`
                + `${icon('file', 14)}<span class="cu-it-main"><b>${esc(f.title || f.name)}</b><small>${f.exists ? tt('已存在', 'active') : tt('新建', 'new')}</small></span></button>`
        }).join('')).join('')
        : empty(tt('暂无规则文件', 'No rule files'), '')

    return policyHtml
        + `<div class="cu-split st-split-body" data-rules-wb>`
        + `<div class="cu-left"><div class="cu-list">${listHtml}</div></div>`
        + sashHtml('custom')
        + `<div class="cu-right" data-rl-detail>${renderDetail(cur)}</div>`
        + `</div>`
}

export function wire(ctx, pane) {
    const wb = pane.querySelector('[data-rules-wb]')
    if (!wb || !lastData) return
    const { got, identId, scopeParams } = lastData
    const { flat } = groupedRules(got)

    const bindEditor = () => {
        const cur = findRule(flat, selectedRule)
        const ta = wb.querySelector('[data-rl-text]')
        const dirty = wb.querySelector('[data-dirty]')
        if (ctx.setDirty) ctx.setDirty(false)
        if (ta && dirty && cur) {
            ta.oninput = () => {
                const isDirty = ta.value !== (cur.text || '')
                if (ctx.setDirty) ctx.setDirty(isDirty)
                dirty.hidden = !isDirty
            }
        }
    }

    const redrawDetail = () => {
        const detail = wb.querySelector('[data-rl-detail]')
        const cur = findRule(flat, selectedRule)
        wb.querySelectorAll('[data-rl-sel]').forEach((b) => b.classList.toggle('on', b.dataset.rlSel === selectedRule))
        if (!detail) return
        detail.innerHTML = renderDetail(cur)
        bindEditor()
    }

    bindEditor()
    wb.onclick = async (e) => {
        const sel = e.target.closest('[data-rl-sel]')
        if (sel) {
            if (sel.dataset.rlSel === selectedRule) return
            if (ctx.guardUnsaved && !(await ctx.guardUnsaved())) return
            selectedRule = sel.dataset.rlSel
            redrawDetail()
            return
        }
        const personalityBtn = e.target.closest('[data-rl-personality]')
        if (personalityBtn) {
            const cur = findRule(flat, selectedRule)
            if (cur && cur.scope === 'persona' && cur.name === 'SOUL.md') {
                if (ctx.guardUnsaved && !(await ctx.guardUnsaved())) return
                const app = ctx.app || {}
                openPersonalityEditor(app, {
                    identityId: identId,
                    identityName: (app.identity && app.identity.name) || ctx.name || identId,
                    onSaved: async () => {
                        if (app.reloadIdentities) await app.reloadIdentities()
                        if (ctx.invalidateCache) ctx.invalidateCache('/api/app/rules')
                        if (ctx.reload) await ctx.reload()
                    },
                })
                return
            }
        }
        const save = e.target.closest('[data-rl-save]')
        if (save) {
            const cur = findRule(flat, selectedRule)
            const ta = wb.querySelector('[data-rl-text]')
            const dirty = wb.querySelector('[data-dirty]')
            if (!cur || !ta) return
            save.disabled = true
            const r = await post('/api/app/rules', {
                identity: identId,
                ...scopeParams,
                ...(cur.place ? { place: cur.place } : {}),
                scope: cur.scope,
                file: cur.name,
                text: ta.value,
            })
            save.disabled = false
            if (!r.ok) return said(r)
            cur.text = ta.value
            cur.exists = true
            if (ctx.setDirty) ctx.setDirty(false)
            if (dirty) dirty.hidden = true
            const activeItem = wb.querySelector(`[data-rl-sel="${CSS.escape ? CSS.escape(selectedRule) : selectedRule}"] small`)
            if (activeItem) activeItem.textContent = tt('已存在', 'active')
            if (ctx.invalidateCache) ctx.invalidateCache('/api/app/rules')
            toast(tt(`已保存 ${cur.title || cur.name}`, `Saved ${cur.title || cur.name}`))
        }
    }
}

export function actions() {}
