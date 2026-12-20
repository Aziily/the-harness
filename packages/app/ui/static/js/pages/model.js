// Settings › Models & Providers (Global): default model & reasoning effort with unified
// auto-save, provider model catalog, detected local/CLI providers, and adding new providers.
// Per-identity model overrides live in Identity › Profile & Persona.
import { esc, tt } from '../i18n.js'
import { post, failed } from '../api.js'
import { on, confirm, dialog, closeDialog, said, flash, row, mark, act, empty, problem } from '../ui.js'
import { icon } from '../icons.js'
import { modelDialog } from '../onboarding.js'
import * as models from '../models.js'

export const identity = false
let c = null
let found = null, status = null, list = []

const shown = (m) => models.modelLabel(m)
const has = (p) => list.some((x) => x.provider === p)

export async function draw(ctx) {
    c = ctx
    const [s, got, f] = await Promise.all([ctx.get('/api/app'), ctx.get('/api/app/models'), ctx.get('/api/app/found')])
    if (!got) return problem(failed.get('/api/app/models'), { title: tt('无法加载模型列表', 'Failed to load models'), retry: 'settings' })
    status = s || {}; list = got.models || []; found = f || { agents: [], keys: [], local: [] }
    const llm = status.llm || {}
    const usable = list.filter((m) => m.enabled !== false)
    const activeEntry = list.find((m) => m.id === llm.id) || (llm.model ? llm : null)
    const curEffort = models.resolveEffectiveEffort({
        modelEntry: activeEntry,
        globalEffort: ctx.value('model.reasoning_effort') || llm.effort || 'default',
    })
    const curOpts = models.resolveEffectiveModelOptions({
        modelEntry: activeEntry,
        globalOptions: ctx.value('model.model_options') || llm.model_options || {},
    })
    const activeHtml = activeEntry
        ? models.modelSummaryHtml(activeEntry, { effort: curEffort, modelOptions: curOpts })
        : esc(tt('选择模型…', 'Select model…'))
    const state = llm.ready === false ? mark(tt('不可用', 'unavailable'), 'prop') : llm.model ? mark(tt('可用', 'ready'), 'eff') : ''
    const main = `<div class="lg">${tt('全局默认模型', 'Default model')}</div>`
        + (usable.length ? `<div class="model-defaults" data-main>`
            + `<div class="sr" data-default-row><div><b id="mm-default">${tt('默认模型', 'Default model')} ${state}</b><small data-default-status></small></div><div class="ctl">${models.modelTriggerHtml({ html: activeHtml, attrs: `aria-labelledby="mm-default" data-default-model data-value="${esc(llm.id || '')}"` })}</div></div>`
            + `</div>`
            : empty(tt('暂无可用模型', 'No models configured'), ''))
        + ctx.setting('model.max_output_tokens') + ctx.setting('model.checker') + ctx.setting('model.vision') + ctx.setting('model.stream')

    const all = models.bySource(list, { defaultId: llm.id })
    const saved = all.map((g) => {
        const badge = g.badge ? ` ${mark(g.badge, g.kind === 'plan' ? 'eff' : 'none')}` : ''
        return `<div class="lg">${esc(g.source)}${badge}</div>`
            + g.models.map((m) => row({
                title: esc(models.modelLabel(m, { inGroup: true })),
                sub: esc([m.model && m.model !== 'default' ? m.model : '', (m.efforts || []).length ? tt(`思考强度：${m.efforts.map(models.effortLabel).join('、')}`, `effort: ${m.efforts.map(models.effortLabel).join(', ')}`) : tt('思考强度不可调', 'no effort levels')].filter(Boolean).join(' · ')),
                marks: (m.id === llm.id ? mark(tt('默认', 'default'), 'own') : '') + (m.enabled === false ? mark(tt('已停用', 'off'), 'off') : ''),
                actions: (m.provider === 'custom' ? act(tt('思考强度', 'Efforts'), 'model-efforts', m.id) : '')
                    + act(m.enabled === false ? tt('启用', 'Enable') : tt('停用', 'Disable'), 'model-enable', m.id, { more: `data-on="${m.enabled === false ? 1 : 0}"` })
                    + act(tt('移除', 'Remove'), 'model-remove', m.id, { danger: true }),
            })).join('')
            + `<div class="btns"><button type="button" class="b" data-act="model-more" data-arg="${esc(g.provider)}" data-source="${esc(g.label)}">${icon('plus', 14)}${esc(tt('浏览更多模型…', 'Browse more models…'))}</button></div>`
    }).join('') || `<div class="lg">${tt('模型', 'Models')}</div>` + empty(tt('暂无已保存模型', 'No saved models'))

    const source = (title, sub, p, m, note) => row({ title: esc(title), sub: esc(sub), marks: note || '',
        actions: act(tt('添加…', 'Add…'), 'model-add', '', { more: `data-provider="${esc(p)}" data-model="${esc(m || '')}"` }) })
    const agentMark = (a) => a.installed === false && a.standalone ? mark(tt('可安装', 'can be installed'), 'none') : a.installed === false ? mark(tt('未安装', 'not installed'), 'off') : a.signed_in === true ? mark(tt('已登录', 'signed in'), 'eff') : a.signed_in === false ? mark(tt('未登录', 'not signed in'), 'prop') : ''
    const agents = (found.agents || []).filter((a) => (a.installed !== false || a.standalone) && !has(a.provider)).map((a) => {
        const meta = models.providerDisplay(a.provider, a.name)
        return source(meta.title, '', a.provider, a.model || 'default', agentMark(a))
    })
    const keys = (found.keys || []).filter((k) => !has(k.provider)).map((k) => {
        const meta = models.providerDisplay(k.provider, k.name)
        return source(meta.vendor, k.kept ? '' : k.key_env, k.provider, k.model, mark('API Key', 'none'))
    })
    const local = (found.local || []).filter((l) => !has(l.provider)).map((l) => source(`Ollama · ${l.model}`, tt('本地', 'Local'), l.provider, l.model, ''))
    const here = [...agents, ...keys, ...local].length ? `<div class="lg">${tt('可连接的提供方', 'Available providers')}</div>` + [...agents, ...keys, ...local].join('') : ''
    const absent = (found.agents || []).filter((a) => a.installed === false && !a.standalone).map((a) => {
        const meta = models.providerDisplay(a.provider, a.name)
        return row({ title: esc(meta.title), marks: agentMark(a), actions: '' })
    })
    const others = `<div class="lg">${tt('更多提供方', 'More providers')}</div>` + absent.join('')
        + row({ title: tt('ACP 公开目录里的其它代理', 'Other agents in the ACP Registry'), sub: '', marks: '',
            actions: act(tt('在自定义中管理…', 'Manage in Customizations…'), 'model-connectors', '') })
        + `<div class="btns"><button type="button" class="b" data-act="model-add">${icon('plus', 14)}${tt('添加提供方…', 'Add provider…')}</button></div>`
    return main + saved + here + others
}

async function applyDefaultModel(base, effort, statusNode, chosen) {
    const prev = base.dataset.value || ''
    const m = chosen || list.find((x) => x.id === prev)
    if (!m || m.id === prev) return
    const busy = ((await c.get('/api/agent/life', { identity: c.app.identity.id })) || {}).busy || []
    if (busy.length) {
        const go = await confirm({
            title: tt('当前有任务正在运行，确定切换模型？', 'Tasks are running. Switch model now?'),
            text: tt(`${busy.length} 个对话正在运行；下一次调用将切换至新模型。`, `${busy.length} chat${busy.length === 1 ? '' : 's'} running; the new model takes effect on the next call.`),
            yes: tt('切换', 'Switch'), no: tt('取消', 'Cancel'),
        })
        if (!go) return
    }
    base.disabled = true
    if (statusNode) statusNode.innerHTML = `<span class="spin"></span>${tt('正在测试连接…', 'Testing connection…')}`
    const r = await post('/api/app/onboard', { provider: m.provider, model: m.model, base_url: m.base_url || null })
    base.disabled = false
    if (!(r.ok && r.data && r.data.ok)) {
        const why = (r.data && (r.data.detail || r.data.error)) || r.error || tt('未收到响应', 'No response')
        if (statusNode) statusNode.innerHTML = `<span class="c-failed">✕ ${esc(why)}</span>`
        flash(base.parentElement, why, { error: true, fix: (r.data && r.data.fix) || r.fix || '' })
        return
    }
    base.dataset.value = m.id
    const lbl = base.querySelector('.mp-label')
    if (lbl) lbl.textContent = shown(m)
    if (statusNode) statusNode.textContent = ''
    flash(base.parentElement, tt('已保存', 'Saved'))
    await c.app.modelHint()
    c.reload()
}

export function wire(ctx, pane) {
    const box = pane.querySelector('[data-main]')
    if (!box) return
    const base = box.querySelector('[data-default-model]')
    const statusNode = box.querySelector('[data-default-status]')
    const activeModelEntry = () => list.find((x) => x.id === (base.dataset.value || '')) || (status && status.llm && status.llm.model ? status.llm : null)
    const getMenuState = () => {
        const m = activeModelEntry()
        const effVal = models.resolveEffectiveEffort({
            modelEntry: m,
            globalEffort: ctx.value('model.reasoning_effort') || (status && status.llm && status.llm.effort) || 'default',
        })
        const resolvedOpts = models.resolveEffectiveModelOptions({
            modelEntry: m,
            globalOptions: ctx.value('model.model_options') || (status && status.llm && status.llm.model_options) || {},
        })
        return {
            modelEntry: m,
            selectedId: base.dataset.value || '',
            defaultId: (status && status.llm && status.llm.id) || '',
            modelsList: list,
            effort: effVal,
            modelOptions: resolvedOpts,
        }
    }
    const refreshTrigger = () => {
        const st = getMenuState()
        const lbl = base.querySelector('.mp-label')
        if (!lbl) return
        lbl.innerHTML = st.modelEntry
            ? models.modelSummaryHtml(st.modelEntry, { effort: st.effort, modelOptions: st.modelOptions })
            : esc(tt('选择模型…', 'Select model…'))
    }
    base.onclick = () => {
        models.openModelConfigPopover(base, {
            getState: getMenuState,
            side: 'bottom',
            align: 'end',
            onAddProvider: () => add(),
            onCatalogModels: (allModels) => { list = allModels },
            onSelectModel: async (m, allModels) => {
                if (Array.isArray(allModels)) list = allModels
                if (!m) return
                await applyDefaultModel(base, null, statusNode, m)
            },
            onSelectEffort: async (lvl) => {
                const r = await ctx.save('model.reasoning_effort', lvl || 'default')
                if (!r.ok) return flash(base.parentElement, r.error || tt('保存失败', 'Failed to save'), { error: true, fix: r.fix || '' })
                refreshTrigger()
                flash(base.parentElement, tt('已保存', 'Saved'))
                await ctx.app.modelHint()
            },
            onSelectOption: async (optId, optVal) => {
                const cur = ctx.value('model.model_options') || {}
                const nextMap = { ...(typeof cur === 'object' && cur ? cur : {}), [optId]: optVal }
                const r = await ctx.save('model.model_options', nextMap)
                if (!r.ok) return flash(base.parentElement, r.error || tt('保存失败', 'Failed to save'), { error: true, fix: r.fix || '' })
                refreshTrigger()
                flash(base.parentElement, tt('已保存', 'Saved'))
                await ctx.app.modelHint()
            },
        })
    }
}

function add(given = {}) {
    return modelDialog(c.app, {
        first: false,
        provider: given.provider || '',
        model: given.model || '',
        after: async () => {
            await c.app.modelHint()
            c.reload()
        },
    })
}

function openEffortsDialog(m) {
    const { presets, custom } = models.splitCustomEfforts(m.efforts || [])
    const presetSet = new Set(presets)
    const title = shown(m) || tt('思考强度', 'Efforts')
    const sub = m.model && m.model !== title ? `<p class="say">${esc(m.model)}</p>` : ''
    const chips = models.STANDARD_EFFORTS.map((id) =>
        `<label class="eff-chip"><input type="checkbox" value="${esc(id)}"${presetSet.has(id) ? ' checked' : ''}><span>${esc(models.effortLabel(id, m))}</span></label>`
    ).join('')
    const d = dialog(
        `<h5>${esc(title)}</h5>${sub}`
        + `<div class="eff-chips" role="group" aria-label="${esc(tt('思考强度', 'Efforts'))}">${chips}</div>`
        + `<label class="eff-custom"><span>${esc(tt('自定义', 'Custom'))}</span>`
        + `<input class="field" type="text" data-custom value="${esc(custom.join(', '))}" placeholder="fast, deep_think" autocomplete="off" spellcheck="false"></label>`
        + `<div class="row"><span class="res" role="alert"></span>`
        + `<button type="button" class="btn quiet" data-cancel>${esc(tt('取消', 'Cancel'))}</button>`
        + `<button type="button" class="btn" data-save data-default>${esc(tt('保存', 'Save'))}</button></div>`,
        { label: tt('思考强度', 'Efforts') },
    )
    const customIn = d.querySelector('[data-custom]')
    const res = d.querySelector('.res')
    const saveBtn = d.querySelector('[data-save]')
    d.querySelector('[data-cancel]').onclick = closeDialog
    const submit = async () => {
        const picked = [...d.querySelectorAll('.eff-chips input:checked')].map((el) => el.value)
        const parsed = models.parseEffortsInput(picked, customIn.value)
        if (!parsed.ok) {
            res.innerHTML = `<span class="c-failed">${esc(tt(`无效档位：${parsed.invalid.join(', ')}`, `Invalid effort ID: ${parsed.invalid.join(', ')}`))}</span>`
            customIn.focus()
            return
        }
        res.textContent = ''
        saveBtn.disabled = true
        const r = await post('/api/app/models', models.buildEffortSavePayload(m, parsed.efforts))
        saveBtn.disabled = false
        if (!r.ok) {
            const why = (r.data && (r.data.detail || r.data.error)) || r.error || tt('保存失败', 'Failed to save')
            res.innerHTML = `<span class="c-failed">${esc(why)}</span>`
            return
        }
        closeDialog()
        await c.app.modelHint()
        c.reload()
    }
    saveBtn.onclick = submit
    customIn.onkeydown = (e) => { if (e.key === 'Enter') { e.preventDefault(); submit() } }
}

export function actions() {
    on('model-connectors', () => c.app.openCustomizations('connectors'))
    on('model-more', (n) => models.more(n.dataset.arg, n.dataset.source, { then: () => c.reload() }))
    on('model-add', (n) => add({ provider: n.dataset.provider, model: n.dataset.model }))
    on('model-efforts', (n) => {
        const m = list.find((x) => x.id === n.dataset.arg)
        if (m && m.provider === 'custom') openEffortsDialog(m)
    })
    on('model-enable', async (n) => {
        const r = await post('/api/app/models', { action: 'enable', id: n.dataset.arg, enabled: n.dataset.on === '1' })
        if (!r.ok) return said(r)
        await c.app.modelHint(); return c.reload()
    })
    on('model-remove', async (n) => {
        const m = list.find((x) => x.id === n.dataset.arg)
        if (!(await confirm({ title: tt(`移除“${shown(m)}”？`, `Remove "${shown(m)}"?`), text: tt('使用此模型的对话将回退到默认模型。', 'Chats using this model fall back to the default model.'), yes: tt('移除', 'Remove'), danger: true }))) return
        const r = await post('/api/app/models', { action: 'remove', id: n.dataset.arg })
        if (!r.ok) return said(r)
        await c.app.modelHint(); return c.reload()
    })
}
export const addModel = add
