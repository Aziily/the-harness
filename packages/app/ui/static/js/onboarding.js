// The first run, the same steps as in a terminal (the host's onboarding: /api/app/found,
// /api/app/onboard, /api/app/onboarded), laid over the window as Hermes Desktop's first run
// is: a few seconds to the first message, and "choose later" to look around first. Step one
// lists what can be the model: an agent signed in here (Claude Code, Codex, Gemini CLI, Grok:
// it runs under the owner's own plan, no key; one that is not on this computer is listed with
// how to get it, and the rest of the ACP Registry is one row further), a provider's key found
// here, a local model, or a key typed now. The one chosen is asked for one word and kept only
// when it answers. Step
// two says it stays on and opens the chat, where it asks for its own name and manner. "Later"
// leaves it for now; the composer then says that a model is still to be chosen.
import { esc, tt, modelName } from './i18n.js'
import { get, post } from './api.js'
import { $$, dialog, closeDialog, refocus, press, steps, selectTriggerHtml, wireSelect } from './ui.js'
import * as models from './models.js'
import { openBotWizard } from './bot_wizard.js'

const NAMES = () => [tt('模型', 'Model'), tt('基本信息', 'Basics'), tt('性格与主动性', 'Style'), tt('称呼与人设', 'Persona')]
const WAIT = (ms) => new Promise((done) => setTimeout(done, ms))
const KIND = { hermes: 'Hermes', openclaw: 'OpenClaw' }

// An agent as a source of the model: whether it can be tried as it is, and what is said of it
// (signed in and under whose plan, or how to sign in, or how to get it).
// (one that needs no command line here installs its adapter when chosen, and is signed in to through it)
export const agentUsable = (a) => (a.installed !== false ? a.signed_in !== false : !!a.standalone)
export function agentNote(a) {
    // its state, and nothing else: what to do about it is said when it is chosen and fails
    if (a.installed === false) return a.standalone ? tt('可安装', 'can be installed') : tt('未安装', 'not installed')
    if (a.signed_in === false) return tt('未登录', 'not signed in')
    return a.signed_in === true ? tt('已登录', 'signed in') : tt('已安装', 'installed')
}

// An agent answered "not signed in" and offers to be signed in to through it (the answer's
// `sign_in`: [{id, name, description}], as Zed shows an agent's authentication methods): a
// button for each way under the failure. The agent opens a page in the browser; when its user
// is through, `again` tries the source once more.
export function signInOffer(holder, provider, ways, again) {
    if (!ways || !ways.length) return
    const box = document.createElement('div')
    box.className = 'signin'
    box.innerHTML = `<span>${tt('在这里登录：', 'Sign in here:')}</span>` + ways.map((w, i) => `<button type="button" class="btn quiet" data-way="${i}" title="${esc(w.description || '')}">${esc(w.name)}</button>`).join('') + `<small role="status"></small>`
    holder.append(box)
    const said = box.querySelector('small')
    box.querySelectorAll('[data-way]').forEach((b) => { b.onclick = async () => {
        box.querySelectorAll('button').forEach((x) => { x.disabled = true })
        said.innerHTML = `<span class="spin"></span>${tt('在打开的页面里完成登录…', 'Finish signing in on the page it opens…')}`
        const r = await post('/api/app/acp', { action: 'sign_in', id: provider, method: ways[Number(b.dataset.way)].id })
        if (!r.ok) { box.querySelectorAll('button').forEach((x) => { x.disabled = false }); said.innerHTML = `<span class="c-failed">✕ ${esc(r.error || tt('登录失败', 'Sign-in failed'))}</span>${r.fix ? ` ${esc(r.fix)}` : ''}`; return }
        said.innerHTML = `<span class="c-done">✓ ${tt('已登录', 'signed in')}</span>`
        again()
    } })
}

// What the host found; asked again for a few seconds while it does not answer yet (a host
// that is still starting must not look like "nothing to set up").
export async function found() {
    for (let i = 0; i < 12; i++) {
        const f = await get('/api/app/found')
        if (f) return f
        await WAIT(500)
    }
    return null
}

export async function needed() {
    const f = await found()
    return !!f && !!f.needed
}

function options(f) {
    const agent = (a) => {
        const meta = models.providerDisplay(a.provider, a.name)
        return { provider: a.provider, model: a.model || 'default', name: a.name, title: meta.title, note: agentNote(a) }
    }
    const ready = (f.agents || []).filter(agentUsable).map(agent), rest = (f.agents || []).filter((a) => !agentUsable(a)).map(agent)
    const keys = (f.keys || []).map((k) => {
        const meta = models.providerDisplay(k.provider, k.name)
        return {
            provider: k.provider, model: k.model || '', ask: !k.model, title: `${meta.vendor}${k.model ? ' · ' + modelName(k.model) : ''}`,
            note: k.kept ? 'API Key' : `API Key · ${k.key_env}`,
        }
    })
    const local = (f.local || []).slice(0, 3).map((m) => ({ provider: m.provider, model: m.model, title: `Ollama · ${m.model}`, note: tt('本地', 'Local') }))
    // what can be tried as it is comes first; then the agents that are not here or not signed in, each with how to get it
    const usable = ready.length + keys.length + local.length
    const all = [...ready, ...keys, ...local, ...rest,
        { more: true, title: tt('更多 ACP 代理…', 'More ACP agents…'), note: '' },
        { fresh: true, title: tt('使用 API Key / 自定义接口…', 'Use API Key / Custom endpoint…'), note: '' }]
    return { all, start: usable ? 0 : all.length - 1 }
}

export async function modelDialog(app, { first = false, setDefault = first, provider: wantProvider = '', model: wantModel = '', after } = {}) {
    const f = (await found()) || { agents: [], keys: [], local: [], elsewhere: [], providers: [] }
    const providers = f.providers || []
    const { all: opts, start: defaultStart } = options(f)
    const freshIdx = opts.findIndex((o) => o.fresh)
    let start = defaultStart
    let prefillProvider = ''
    let prefillModel = wantModel && wantModel !== 'default' ? wantModel : ''
    if (wantProvider) {
        const directIdx = opts.findIndex((o) => o.provider === wantProvider && (!prefillModel || !o.model || o.model === prefillModel))
        if (directIdx >= 0) {
            start = directIdx
        } else if (providers.some((p) => p.id === wantProvider) && freshIdx >= 0) {
            start = freshIdx
            prefillProvider = wantProvider
        }
    }
    const question = tt('模型来源', 'Model source')
    const showDefaultToggle = !first && !setDefault
    const d = dialog(`${first ? steps(NAMES(), 0) : ''}<h5>${question}</h5>
<div role="radiogroup" aria-label="${esc(question)}">${opts.map((o, i) => `<button type="button" class="opt${i === start ? ' on' : ''}" role="radio" aria-checked="${i === start}" tabindex="${i === start ? 0 : -1}"${i === start ? ' autofocus' : ''} data-i="${i}"><b>${esc(o.title)}</b>${o.note ? `<small>${esc(o.note)}</small>` : ''}</button>`).join('')}</div>
<div class="opt-extra"></div>
${showDefaultToggle ? `<label class="check opt-default"><input type="checkbox" data-set-default><span>${tt('同时设为全局默认模型', 'Also set as global default model')}</span></label>` : ''}
<div class="kept" hidden></div>

${first && (f.elsewhere || []).length ? `<button type="button" class="imp" data-import>${tt(`检测到本机已有 ${KIND[f.elsewhere[0]] || f.elsewhere[0]} 身份 · 导入`, `Found local ${KIND[f.elsewhere[0]] || f.elsewhere[0]} agent · Import`)}</button>` : ''}
<div class="row"><span class="res" role="status"></span>${first ? `<button type="button" class="btn quiet" data-later>${tt('稍后再选模型', 'Choose a model later')}</button>` : `<button type="button" class="btn quiet" data-cancel>${tt('取消', 'Cancel')}</button>`}<button type="button" class="btn" data-try data-default>${tt('测试连接', 'Test connection')}</button></div>`, {
        onClose: () => { cleanupExtra(); cleanupKept() },
    })
    d.classList.add('model-setup')
    let chosen = start, directory = null
    let extraState = null
    let keptCb = null
    let lastCatalog = { provider: '', models: [] }
    const extra = d.querySelector('.opt-extra')
    const defaultCb = d.querySelector('[data-set-default]')
    const wantsDefault = () => (!!setDefault || !!(defaultCb && defaultCb.checked))
    const btn = d.querySelector('[data-try]'), res = d.querySelector('.res'), later = d.querySelector('[data-later]'), cancel = d.querySelector('[data-cancel]')
    const keptBox = d.querySelector('.kept')
    const cleanupExtra = () => {
        if (extraState && extraState.debounce) clearTimeout(extraState.debounce)
        if (extraState && extraState.combobox) extraState.combobox.destroy()
        extraState = null
    }
    const cleanupKept = () => {
        if (keptCb) { keptCb.destroy(); keptCb = null }
    }
    const reset = () => {
        cleanupKept()
        delete btn.dataset.next
        btn.textContent = tt('测试连接', 'Test connection')
        res.innerHTML = ''
        keptBox.hidden = true
        keptBox.innerHTML = ''
        d.classList.remove('is-kept')
    }
    // The source answered and one of its models is kept: which model, and how hard it thinks.
    // Both ACP agents and API providers get a live searchable model selector + themed effort menu.
    const kept = async (entry, asDefault = true) => {
        const source = entry.source || models.sourceLabel(entry), agent = models.isAgent(entry)
        let activeAsDefault = asDefault
        const switchToModel = async (targetModel, prevModel, onFail) => {
            if (!targetModel || targetModel === prevModel) return
            res.innerHTML = `<span class="spin"></span>${tt('正在测试连接…', 'Testing connection…')}`
            const r = await post('/api/app/onboard', { provider: entry.provider, model: targetModel, base_url: entry.base_url || null, set_default: activeAsDefault })
            if (r.ok && r.data && r.data.ok) {
                activeAsDefault = r.data.default_updated !== false
                res.innerHTML = `<span class="c-done">✓ ${activeAsDefault
                    ? tt(`${models.modelLabel(r.data)} 连接成功 · ${r.data.seconds} 秒 · 已保存`, `${models.modelLabel(r.data)} connected · ${r.data.seconds} s · saved`)
                    : tt(`${models.modelLabel(r.data)} 连接成功 · ${r.data.seconds} 秒 · 已保存（默认模型未更改）`, `${models.modelLabel(r.data)} connected · ${r.data.seconds} s · saved (default model unchanged)`)}</span>`
                if (activeAsDefault) {
                    await post('/api/app/settings', { model: { reasoning_effort: 'default' } })
                }
                const cached = lastCatalog.provider === r.data.provider ? lastCatalog.models : null
                drawKept(r.data, cached)
            } else {
                if (onFail) onFail()
                res.innerHTML = `<span class="c-failed">✕ ${esc((r.data && (r.data.detail || r.data.error)) || r.error || tt('连接失败', 'Connection failed'))}</span>${(r.data && r.data.fix) || r.fix ? `<small class="fix">${esc((r.data && r.data.fix) || r.fix)}</small>` : ''}`
            }
        }
        const drawKept = (m, list) => {
            cleanupKept()
            keptBox.hidden = false
            d.classList.add('is-kept')
            const hasEfforts = (m.efforts || []).length > 0
            const modelCtl = agent
                ? (list && list.length > 1
                    ? selectTriggerHtml({
                        value: m.model || '',
                        label: models.modelLabel(m),
                        attrs: `data-km aria-label="${esc(tt('模型', 'Model'))}"`,
                    })
                    : `<b>${esc(models.modelLabel(m))}</b>`)
                : `<div class="mcb-host" data-km-host></div>`
            const effortCtl = hasEfforts
                ? selectTriggerHtml({
                    value: 'default',
                    label: models.effortLabel('default', m),
                    attrs: `data-ke aria-label="${esc(tt('思考强度', 'Reasoning effort'))}"`,
                })
                : `<small>—</small>`
            keptBox.innerHTML = `<div class="kh"><span>${esc(source)}</span><button type="button" data-other>${tt('换一个来源', 'Another source')}</button></div>
<label><span>${tt('模型', 'Model')}</span>${modelCtl}</label>${activeAsDefault ? `
<label><span>${tt('思考强度', 'Reasoning effort')}</span>${effortCtl}</label>` : ''}`
            keptBox.querySelector('[data-other]').onclick = () => { reset(); radios[chosen].focus() }
            const keBtn = keptBox.querySelector('[data-ke]')
            if (activeAsDefault && keBtn && hasEfforts) {
                const effOpts = ['default', ...m.efforts].map((e) => ({ value: e, label: models.effortLabel(e, m) }))
                wireSelect(keBtn, {
                    options: effOpts,
                    value: 'default',
                    label: tt('思考强度', 'Reasoning effort'),
                    onChange: (val) => post('/api/app/settings', { model: { reasoning_effort: val || 'default' } }),
                })
            }
            if (agent) {
                const kmBtn = keptBox.querySelector('[data-km]')
                if (kmBtn && list && list.length > 1) {
                    const mOpts = list.map((x) => ({
                        value: x.id,
                        label: x.name || modelName(x.id),
                        sub: x.name && x.name !== x.id ? x.id : '',
                    }))
                    const kmCtrl = wireSelect(kmBtn, {
                        options: mOpts,
                        value: m.model || '',
                        label: tt('模型', 'Model'),
                        filter: mOpts.length > 8 ? tt('搜索模型…', 'Search models…') : '',
                        onChange: (val, prev) => {
                            kmCtrl.setDisabled(true)
                            switchToModel(val, prev, () => { kmCtrl.setValue(prev, { silent: true }); kmCtrl.setDisabled(false) })
                        },
                    })
                }
            } else {
                const host = keptBox.querySelector('[data-km-host]')
                if (host) {
                    const cb = models.mountModelCombobox(host, {
                        value: m.model || '',
                        ariaLabel: tt('模型', 'Model'),
                        placeholder: tt('搜索并切换模型…', 'Search and switch model…'),
                        onSelect: (picked) => {
                            if (picked && picked.id && picked.id !== m.model) {
                                switchToModel(picked.id, m.model, () => cb.setValue(m.model || '', { silent: true }))
                            }
                        },
                        onRefresh: () => cb.load(() => models.fetchCatalog({ provider: m.provider, base_url: m.base_url || null })),
                    })
                    keptCb = cb
                    if (Array.isArray(list) && list.length) {
                        cb.setState({ items: list })
                    } else {
                        cb.load(async () => {
                            const got = await models.fetchCatalog({ provider: m.provider, base_url: m.base_url || null })
                            if (got.ok) lastCatalog = { provider: m.provider, models: got.models }
                            return got
                        })
                    }
                }
            }
        }
        const reuse = lastCatalog.provider === entry.provider ? lastCatalog.models : null
        drawKept(entry, reuse)
        if (agent) {
            const got = await models.offered(entry.provider)
            if (d.isConnected && got && (got.models || []).length > 1 && keptBox.querySelector('b')) {
                lastCatalog = { provider: entry.provider, models: got.models }
                drawKept(entry, got.models)
            }
        }
    }
    const showExtra = () => {
        cleanupExtra()
        const o = opts[chosen]
        if (o.fresh) {
            const initProv = prefillProvider && providers.some((p) => p.id === prefillProvider)
                ? prefillProvider
                : (providers[0] ? providers[0].id : 'openrouter')
            prefillProvider = ''
            const initModel = prefillModel
            prefillModel = ''
            const providerOptions = providers.map((p) => {
                const meta = models.providerDisplay(p.id, p.name)
                return { value: p.id, label: meta.kind === 'key' ? meta.vendor : meta.title }
            })
            extra.innerHTML = `<div class="opt-form">
<label><span>${tt('提供方', 'Provider')}</span>${selectTriggerHtml({ value: initProv, attrs: `data-p aria-label="${esc(tt('提供方', 'Provider'))}"` })}</label>
<label data-url-row hidden><span>${tt('接口地址', 'Base URL')}</span><input class="field" data-u aria-label="${esc(tt('接口地址', 'Base URL'))}" placeholder="https://…/v1" spellcheck="false"></label>
<label data-key-row><span>API Key</span><input class="field" data-k type="password" autocomplete="off" aria-label="API Key"></label>
<label><span>${tt('模型', 'Model')}</span><div class="mcb-host" data-m-host></div></label>
</div>`
            const pBtn = extra.querySelector('[data-p]')
            const urlRow = extra.querySelector('[data-url-row]')
            const keyRow = extra.querySelector('[data-key-row]')
            const uEl = extra.querySelector('[data-u]')
            const kEl = extra.querySelector('[data-k]')
            const mHost = extra.querySelector('[data-m-host]')
            let lastFetchSig = ''

            const state = { provider: initProv, combobox: null, debounce: null }
            extraState = state

            const loadModels = (force = false) => {
                const pid = state.provider
                const spec = providers.find((x) => x.id === pid) || {}
                const baseVal = urlRow.hidden ? '' : uEl.value.trim()
                const keyVal = keyRow.hidden ? '' : kEl.value.trim()
                const savedKey = (f.keys || []).some((x) => x.provider === pid)
                if (pid === 'custom' && !/^https?:\/\/\S+/i.test(baseVal)) {
                    state.combobox.invalidate()
                    state.combobox.setState({ loading: false, items: [], error: '', hint: tt('填写接口地址后自动获取模型列表', 'Enter a base URL to fetch models') })
                    lastFetchSig = ''
                    return
                }
                const needsKey = pid !== 'openrouter' && pid !== 'ollama' && pid !== 'custom' && !!spec.key_env
                if (needsKey && !keyVal && !savedKey) {
                    state.combobox.invalidate()
                    state.combobox.setState({ loading: false, items: [], error: '', hint: tt('填写 API Key 后自动获取模型列表', 'Enter an API key to fetch models') })
                    lastFetchSig = ''
                    return
                }
                const sig = `${pid}\n${baseVal}\n${keyVal}`
                if (!force && sig === lastFetchSig) return
                lastFetchSig = sig
                state.combobox.load(async () => {
                    const got = await models.fetchCatalog({
                        provider: pid,
                        base_url: baseVal || null,
                        key: keyVal || null,
                    })
                    if (got.ok) lastCatalog = { provider: pid, models: got.models }
                    return got
                })
            }

            state.combobox = models.mountModelCombobox(mHost, {
                value: initModel,
                ariaLabel: tt('模型', 'Model'),
                placeholder: tt('搜索关键词或输入模型 ID…', 'Search or enter model ID…'),
                onRefresh: () => loadModels(true),
            })

            const fitProvider = (pid) => {
                state.provider = pid
                const spec = providers.find((x) => x.id === pid) || {}
                urlRow.hidden = (!!spec.base_url && pid !== 'ollama') || pid === 'openrouter'
                keyRow.hidden = !spec.key_env
                const saved = (f.keys || []).find((x) => x.provider === pid)
                kEl.placeholder = saved
                    ? tt('已有密钥，留空沿用', 'Key saved; leave empty to keep')
                    : (pid === 'custom' ? tt('选填', 'Optional') : (spec.key_env || ''))
                uEl.placeholder = spec.base_url || 'https://…/v1'
                lastFetchSig = ''
                loadModels(true)
            }

            const pCtrl = wireSelect(pBtn, {
                options: providerOptions,
                value: initProv,
                label: tt('提供方', 'Provider'),
                filter: providerOptions.length > 8 ? tt('搜索提供方…', 'Search providers…') : '',
                onChange: (val) => {
                    state.combobox.setValue('', { silent: true })
                    fitProvider(val)
                    reset()
                },
            })
            state.pCtrl = pCtrl

            const scheduleLoad = () => {
                if (state.debounce) clearTimeout(state.debounce)
                state.debounce = setTimeout(() => loadModels(false), 400)
            }
            uEl.addEventListener('input', scheduleLoad)
            uEl.addEventListener('blur', () => loadModels(false))
            kEl.addEventListener('input', scheduleLoad)
            kEl.addEventListener('blur', () => loadModels(false))
            fitProvider(initProv)
        } else if (o.ask) {
            const initModel = prefillModel || o.model || ''
            prefillModel = ''
            extra.innerHTML = `<div class="opt-form"><label><span>${tt('模型', 'Model')}</span><div class="mcb-host" data-m-host></div></label></div>`
            const mHost = extra.querySelector('[data-m-host]')
            const load = () => cb.load(async () => {
                const got = await models.fetchCatalog({ provider: o.provider })
                if (got.ok) lastCatalog = { provider: o.provider, models: got.models }
                return got
            })
            const cb = models.mountModelCombobox(mHost, {
                value: initModel,
                ariaLabel: tt('模型', 'Model'),
                placeholder: tt('搜索关键词或输入模型 ID…', 'Search or enter model ID…'),
                onRefresh: load,
            })
            extraState = { combobox: cb }
            load()
        } else if (o.more) {
            extra.innerHTML = `<div class="opt-form"><label><span>${tt('代理', 'Agent')}</span>${selectTriggerHtml({ value: '', placeholder: tt('正在读取目录…', 'Reading the registry…'), disabled: true, attrs: `data-a aria-label="${esc(tt('ACP 目录里的代理', 'An agent of the ACP Registry'))}"` })}</label></div>`
            const aBtn = extra.querySelector('[data-a]')
            const aCtrl = wireSelect(aBtn, {
                options: [],
                value: '',
                placeholder: tt('正在读取目录…', 'Reading the registry…'),
                label: tt('ACP 目录里的代理', 'An agent of the ACP Registry'),
                filter: tt('搜索代理…', 'Search agents…'),
                onChange: () => reset(),
            })
            extraState = { aCtrl }
            fill(aCtrl)
        } else {
            extra.innerHTML = ''
        }
    }
    // the rest of the ACP Registry, read once (it takes the network the first time)
    const fill = async (aCtrl) => {
        if (!directory) directory = get('/api/app/acp', { registry: 1 }).then((got) => got && (got.agents || []).filter((a) => a.state === 'available' && a.runs_here !== false && !(f.agents || []).some((x) => x.provider === a.id)))
        const rows = await directory
        if (!extraState || extraState.aCtrl !== aCtrl || !d.isConnected) return
        if (!rows) {
            directory = null
            aCtrl.setOptions([{ value: '', label: tt('无法加载目录，请重新选择重试', 'Failed to load registry; select again to retry'), disabled: true }], '')
            aCtrl.setDisabled(true)
            return
        }
        aCtrl.setOptions(rows.map((a) => ({ value: a.id, label: a.name || a.id, sub: a.id !== a.name ? a.id : '' })), '')
        const lbl = extra.querySelector('[data-a] .sb-label')
        if (lbl) lbl.textContent = tt('选择代理…', 'Select an agent…')
        aCtrl.setDisabled(false)
    }
    // one of them is chosen, as radio buttons are: a click or the arrow keys move the choice
    const radios = $$('.opt[data-i]', d)
    const choose = (i, focus = false) => {
        chosen = i
        radios.forEach((x, n) => { x.classList.toggle('on', n === i); x.setAttribute('aria-checked', n === i); x.tabIndex = n === i ? 0 : -1 })
        if (focus) radios[i].focus()
        showExtra(); reset()
    }
    radios.forEach((b, i) => {
        b.onclick = () => choose(i)
        b.onkeydown = (e) => {
            if (e.key === 'ArrowDown' || e.key === 'ArrowRight') { e.preventDefault(); choose((i + 1) % radios.length, true) }
            else if (e.key === 'ArrowUp' || e.key === 'ArrowLeft') { e.preventDefault(); choose((i - 1 + radios.length) % radios.length, true) }
            else if (e.key === 'Enter') { e.preventDefault(); btn.click() } // Enter tries the chosen one
        }
    })
    showExtra()
    refocus(d)
    if (d.querySelector('[data-import]')) d.querySelector('[data-import]').onclick = () => importDialog(app)
    if (later) later.onclick = () => { closeDialog(); if (app.modelHint) app.modelHint() }
    if (cancel) cancel.onclick = closeDialog
    press(btn, async () => {
        if (btn.dataset.next) { if (first) return identityStep(app, d, f); closeDialog(); if (app.modelHint) app.modelHint(); return after && after() }
        const o = opts[chosen]
        const body = { provider: o.provider, model: o.model, ...(o.name ? { name: o.name } : {}) }
        if (o.more) {
            const pick = extraState && extraState.aCtrl
            if (!pick || !pick.value) { res.innerHTML = `<span class="c-failed">✕ ${tt('请先从目录中选择一个代理。', 'Select an agent from the registry first.')}</span>`; return }
            body.provider = pick.value; body.model = 'default'; body.name = (pick.selected && pick.selected.label) || pick.value
        } else if (o.fresh) {
            body.provider = extraState.provider
            body.model = extraState.combobox ? extraState.combobox.value : ''
            const kEl = d.querySelector('[data-k]'), uEl = d.querySelector('[data-u]')
            body.key = kEl && !kEl.closest('[hidden]') ? kEl.value : ''
            body.base_url = uEl && !uEl.closest('[hidden]') ? (uEl.value.trim() || null) : null
            if (!body.model) {
                res.innerHTML = `<span class="c-failed">✕ ${tt('请先选择或输入模型 ID', 'Select or enter a model ID first')}</span>`
                if (extraState.combobox) extraState.combobox.focus()
                return
            }
        } else if (o.ask) {
            body.model = (extraState && extraState.combobox ? extraState.combobox.value : '') || o.model
            if (!body.model) {
                res.innerHTML = `<span class="c-failed">✕ ${tt('请先选择或输入模型 ID', 'Select or enter a model ID first')}</span>`
                if (extraState && extraState.combobox) extraState.combobox.focus()
                return
            }
        }
        if (extraState && extraState.combobox) extraState.combobox.close()
        body.set_default = wantsDefault()
        res.innerHTML = `<span class="spin"></span>${tt('正在测试连接…', 'Testing connection…')}`
        const r = await post('/api/app/onboard', body)
        if (r.ok && r.data && r.data.ok) {
            const asDefault = r.data.default_updated !== false
            f.chosenProvider = body.provider
            res.innerHTML = `<span class="c-done">✓ ${asDefault
                ? tt(`${r.data.source || '模型'} 连接成功 · ${r.data.seconds} 秒 · 已保存`, `${r.data.source || 'Model'} connected · ${r.data.seconds} s · saved`)
                : tt(`${r.data.source || '模型'} 连接成功 · ${r.data.seconds} 秒 · 已保存（默认模型未更改）`, `${r.data.source || 'Model'} connected · ${r.data.seconds} s · saved (default model unchanged)`)}</span>`
            btn.textContent = tt('继续', 'Continue'); btn.dataset.next = '1'
            btn.focus()
            kept(r.data, asDefault)
        } else {
            const why = (r.data && (r.data.detail || r.data.error)) || r.error || tt('连接失败', 'Connection failed')
            const fix = (r.data && r.data.fix) || r.fix || ''
            res.innerHTML = `<span class="c-failed">✕ ${esc(why)}</span>${fix ? `<small class="fix">${esc(fix)}</small>` : ''}`
            // not signed in, and it can be signed in to from here: its own ways, then tried again
            signInOffer(res, body.provider, r.data && r.data.sign_in, () => btn.click())
        }
    })
    return d
}

export const STARTERS = () => [tt('你能在这台电脑上做什么？', 'What can you do on this computer?'), tt('看看这个文件夹里有什么', 'Look at this folder and tell me what is in it'), tt('每天早上给我一个当天的摘要', 'Give me a summary of the day every morning')]

export function identityStep(app, d, f) {
    return openBotWizard(app, {
        mode: 'onboarding',
        existingDialog: d,
        found: f,
        onAddProvider: (draft) => modelDialog(app, {
            after: async () => {
                if (app.modelHint) await app.modelHint()
                openBotWizard(app, { mode: 'onboarding', found: f, initial: draft })
            },
        }),
    })
}

// Bringing an OpenClaw or Hermes agent over, or adopting a shared one (a link, a file or a
// character card): persona, memory and skills come; channel tokens and keys never do.
export async function importDialog(app) {
    const here = ((await get('/api/app/elsewhere')) || {}).found || []
    const d = dialog(`<h5>${tt('从 OpenClaw 或 Hermes 导入', 'Import from OpenClaw or Hermes')}</h5>
${here.map((f) => `<button type="button" class="opt" data-kind="${esc(f.kind)}"><b>${esc(KIND[f.kind] || f.kind)}</b><small>${esc(f.folder)}</small></button>`).join('') || `<p class="note">${tt('这台电脑上没有找到 OpenClaw 或 Hermes。', 'No OpenClaw or Hermes agent on this computer.')}</p>`}
<label><span>${tt('或从外部导入', 'Or import from')}</span><input class="field" placeholder="${tt('分享链接、文件或角色卡', 'a share link, a file or a character card')}"></label>
<div class="row"><span class="res" role="status"></span><button type="button" class="btn quiet" data-no>${tt('关闭', 'Close')}</button><button type="button" class="btn" data-default>${tt('导入', 'Import')}</button></div>`)
    let kind = here.length ? here[0].kind : null
    $$('[data-kind]', d).forEach((b, i) => { b.classList.toggle('on', i === 0); b.onclick = () => { kind = b.dataset.kind; $$('[data-kind]', d).forEach((x) => x.classList.toggle('on', x === b)) } })
    d.querySelector('[data-no]').onclick = closeDialog
    press(d.querySelector('[data-default]'), async () => {
        const source = d.querySelector('input').value.trim(), res = d.querySelector('.res')
        res.innerHTML = '<span class="spin"></span>'
        const r = source ? await post('/api/agent/take', { action: 'adopt', source }) : kind ? await post('/api/app/elsewhere', { kind }) : { ok: false, error: tt('请选择一项或输入来源', 'Select an option or enter a source') }
        if (!r.ok) { res.innerHTML = `<span class="c-failed">✕ ${esc(r.error)}</span>${r.fix ? `<small class="fix">${esc(r.fix)}</small>` : ''}`; return }
        const made = r.data.identity || r.data.id
        res.innerHTML = `<span class="c-done">✓ ${tt('新身份', 'new identity')} ${esc(made || '')}</span>`
        if (app && app.refresh) app.refresh()
    })
}

export async function start(app) {
    if (await needed()) await modelDialog(app, { first: true })
    else if (app.modelHint) app.modelHint()
}
