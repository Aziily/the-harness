// Settings › Learning & Memory (Identity): learning policy settings + review model,
// with compact count/status summary jumps into the Customizations workbench
// (Skills, Behavior Tree, Memory) and read-only shared libraries.
import { settingHint, said } from '../names.js'
import { esc, tt, treeNodeLabel } from '../i18n.js'
import { failed } from '../api.js'
import { flash, lock, row, mark, problem } from '../ui.js'
import * as models from '../models.js'

export const identity = true
let reviewModels = []

function countTreeNodes(nodes) {
    let total = 0
    for (const n of (nodes || [])) {
        total += 1
        if (Array.isArray(n.children)) total += countTreeNodes(n.children)
    }
    return total
}

export async function draw(ctx) {
    const [got, tree, sources, gotModels] = await Promise.all([
        ctx.get('/api/agent/learned', { identity: ctx.id }),
        ctx.get('/api/agent/tree', { identity: ctx.id, all: 1 }),
        ctx.get('/api/agent/skill_sources', { identity: ctx.id }),
        ctx.get('/api/app/models'),
    ])
    if (!got) return problem(failed.get('/api/agent/learned'), { title: tt('无法加载学习记录', 'Failed to load learning data'), retry: 'settings' })

    const skills = got.skills || []
    const activeSkills = skills.filter((s) => !s.archived && s.loaded !== false).length
    const pendingSkills = skills.filter((s) => s.waiting).length

    const rawMem = got.memory || {}
    const memory = Array.isArray(rawMem)
        ? rawMem
        : Object.entries(rawMem).map(([key, v]) => (typeof v === 'string' ? { key, text: v } : { key, ...v }))
    const shared = (sources && sources.shared && sources.shared.length ? sources.shared : got.shared_libraries) || []

    const roots = (tree && tree.nodes) || []
    const topBranches = roots.length === 1 && roots[0].name === 'root' && Array.isArray(roots[0].children)
        ? roots[0].children
        : roots
    const totalNodes = countTreeNodes(roots)

    const identRow = ((ctx.app && ctx.app.identities) || []).find((i) => i.id === ctx.id)
    const retired = !!(identRow && identRow.moved)
    const jump = (tab) => (retired
        ? ''
        : `<button type="button" class="lb" data-act="customizations-jump" data-arg="${esc(tab)}" data-identity="${esc(ctx.id)}">${tt('管理…', 'Manage…')}</button>`)

    reviewModels = (gotModels && gotModels.models) || []
    const reviewVal = ctx.value('learning.review_model') || ''
    const reviewEntry = reviewModels.find((m) => m.id === reviewVal)
    const reviewSpec = ctx.spec('learning.review_model') || {}
    const reviewTitle = said(reviewSpec.title) || tt('反思模型', 'Review model')
    const reviewHint = settingHint(reviewSpec)
    const reviewLabel = reviewEntry ? models.modelLabel(reviewEntry) : reviewVal || tt('此身份的模型', "This identity's model")
    const reviewRow = reviewSpec.shown === false
        ? ''
        : `<div class="sr" data-review-model-row><div><b id="sr-review-model">${esc(reviewTitle)}</b>${reviewHint ? `<small>${esc(reviewHint)}</small>` : ''}</div><div class="ctl">${models.modelTriggerHtml({ label: reviewLabel, attrs: `aria-labelledby="sr-review-model" data-review-model data-value="${esc(reviewVal)}"` })}</div></div>`

    return ''
        + ctx.group(tt('学习策略', 'Learning'), ['learning.mode', 'learning.admission', 'learning.active_minutes', 'agent.keep_days'])
        + reviewRow
        + `<div class="lg">${tt('学习资产', 'Learned assets')}</div>`
        + row({
            title: esc(tt('技能', 'Skills')),
            sub: esc(skills.length ? skills.slice(0, 4).map((s) => s.name).join(' · ') : tt('暂无已学习技能', 'No learned skills')),
            marks: (pendingSkills ? mark(tt(`${pendingSkills} 待批准`, `${pendingSkills} pending`), 'prop') : '')
                + (skills.length ? `<span class="fv">${tt(`${activeSkills}/${skills.length} 已启用`, `${activeSkills}/${skills.length} active`)}</span>` : ''),
            actions: jump('skills'),
        })
        + row({
            title: esc(tt('行为树', 'Behavior tree')),
            sub: esc(topBranches.length ? topBranches.slice(0, 4).map((n) => treeNodeLabel(n) || n.name).join(' · ') : tt('暂无节点', 'No nodes')),
            marks: totalNodes ? `<span class="fv">${tt(`${totalNodes} 个节点`, `${totalNodes} node${totalNodes === 1 ? '' : 's'}`)}</span>` : '',
            actions: jump('tree'),
        })
        + row({
            title: esc(tt('记忆', 'Memory')),
            sub: esc(memory.length ? memory.slice(0, 3).map((m) => m.key || (m.text || '').slice(0, 28)).filter(Boolean).join(' · ') : tt('暂无记忆', 'No memories yet')),
            marks: memory.length ? `<span class="fv">${tt(`${memory.length} 条`, `${memory.length} ${memory.length === 1 ? 'entry' : 'entries'}`)}</span>` : '',
            actions: jump('memory'),
        })
        + (shared.length ? `<div class="lg">${tt('共享库 · 只读', 'Shared libraries · read only')}</div>` + shared.map((l) => row({
            title: esc(l.name || l),
            sub: esc([l.package, l.folder || l.path].filter(Boolean).join(' · ')),
            marks: l.entries !== undefined ? `<span class="fv">${tt(`${l.entries} 项`, `${l.entries} entries`)}</span>` : '',
        })).join('') : '')
}

export function wire(ctx, pane) {
    const btn = pane.querySelector('[data-review-model]')
    if (!btn) return
    const defaultOpt = tt('此身份的模型', "This identity's model")
    btn.onclick = () => {
        models.openModelPicker(btn, {
            modelsList: reviewModels,
            selectedId: btn.dataset.value || '',
            allowDefault: true,
            defaultOptionLabel: defaultOpt,
            align: 'end',
            onAddProvider: () => ctx.app.openSettings('model'),
            onManage: () => ctx.app.openSettings('model'),
            onCatalogModels: (allModels) => { reviewModels = allModels },
            onSelect: (m, allModels) => {
                if (Array.isArray(allModels)) reviewModels = allModels
                const val = m ? m.id : ''
                if (val === (btn.dataset.value || '')) return
                lock(btn, ctx.save('learning.review_model', val).then((r) => {
                    if (!r.ok) return flash(btn.parentElement, r.error || tt('保存失败', 'Failed to save'), { error: true, fix: r.fix || '' })
                    btn.dataset.value = val
                    const lbl = btn.querySelector('.mp-label')
                    if (lbl) lbl.textContent = m ? models.modelLabel(m) : defaultOpt
                    flash(btn.parentElement, tt('已保存', 'Saved'))
                }))
            },
        })
    }
}

export function actions() {}
