// Settings › Profile & Persona (Identity): display name, id, folder & key fingerprint,
// per-identity model override (instant save), persona Markdown files, and backup/share/delete.
import { esc, tt } from '../i18n.js'
import { post, failed } from '../api.js'
import { on, flash, lock, row, ic, mark, empty, problem, dialog, closeDialog, press, toast } from '../ui.js'
import * as models from '../models.js'
import * as dataPage from './data.js'
import { renderAvatarPickerHtml, wireAvatarPicker } from '../avatars.js'
import { fetchStarStatus } from '../star_prompt.js'
import { openPersonalityEditor } from '../bot_wizard.js'

export const identity = true
let c = null
let modelsList = []
let globalLlm = {}
let lastPersona = null

export async function draw(ctx) {
    c = ctx
    const [p, about, gotModels, appStatus] = await Promise.all([
        ctx.get('/api/app/persona', { identity: ctx.id }),
        ctx.get('/api/app/about', { identity: ctx.id }),
        ctx.get('/api/app/models'),
        ctx.get('/api/app'),
    ])
    lastPersona = p || {}
    const copy = (text) => (text ? ic('copy', tt('复制', 'Copy'), { act: 'copy-text', attrs: `data-arg="${esc(text)}"` }) : '')
    const fact = (label, value, more = '') => row({ title: esc(label), actions: `<span class="fv">${esc(value || '—')}</span>${more}` })

    modelsList = (gotModels && gotModels.models) || []
    globalLlm = (appStatus && appStatus.llm) || {}
    const mine = ctx.value('agent.model') || ''
    const chosen = modelsList.find((m) => m.id === mine)
    const globalEntry = modelsList.find((m) => m.id === globalLlm.id) || (globalLlm.model ? globalLlm : null)
    const effectiveEntry = chosen || globalEntry
    const effEffort = models.resolveEffectiveEffort({
        modelEntry: effectiveEntry,
        identityEffort: ctx.value('agent.reasoning_effort') || '',
        globalEffort: ctx.value('model.reasoning_effort') || globalLlm.effort || '',
    })
    const effOpts = models.resolveEffectiveModelOptions({
        modelEntry: effectiveEntry,
        identityModel: mine,
        identityOptions: ctx.value('agent.model_options') || {},
        globalOptions: ctx.value('model.model_options') || globalLlm.model_options || {},
    })
    const triggerHtml = effectiveEntry
        ? models.modelSummaryHtml(effectiveEntry, {
            effort: effEffort,
            modelOptions: effOpts,
            followDefault: !mine,
        })
        : esc(mine || tt('跟随全局默认（未配置）', 'Follow global default (Not set)'))

    const liveIdent = ((ctx.app && ctx.app.identities) || []).find((i) => i.id === ctx.id)
    const avPreset = (liveIdent && liveIdent.avatar_preset) || (p && p.avatar_preset) || 'ghost-cyan'
    const avHas = liveIdent && typeof liveIdent.has_avatar === 'boolean' ? liveIdent.has_avatar : !!(p && p.has_avatar)
    const avMtime = (liveIdent && liveIdent.avatar_mtime) || (p && p.avatar_mtime) || 0
    const avIdent = { id: ctx.id, avatar_preset: avPreset, has_avatar: avHas, avatar_mtime: avMtime }
    const wsSnap = (about && about.workspace) || null
    const wsPathVal = ctx.value('agent.workspace_path') || ''
    const wsSub = wsSnap
        ? `${wsSnap.path} · ${wsSnap.used_mb} / ${wsSnap.quota_mb > 0 ? `${wsSnap.quota_mb} MB` : '∞'}`
        : ''
    const overview = `<div class="lg">${tt('身份信息', 'Identity')}</div>`
        + `<div class="sr" data-avatar-row><div><b>${tt('头像', 'Avatar')}</b><small data-av-status role="status"></small></div><div class="ctl">${renderAvatarPickerHtml({ preset: avPreset, existingIdentity: avIdent })}</div></div>`
        + `<div class="sr" data-rename><div><b id="sr-rename">${tt('显示名', 'Display name')}</b><small${ctx.name === ctx.id ? ' hidden' : ''}>${esc(ctx.id)}</small></div><div class="ctl"><input type="text" aria-labelledby="sr-rename" value="${esc(ctx.name)}"></div></div>`
        + `<div class="sr" data-own-model-row><div><b id="sr-own-model">${tt('默认模型', 'Default model')}</b></div><div class="ctl">${models.modelTriggerHtml({ html: triggerHtml, attrs: `aria-labelledby="sr-own-model" data-own-model data-value="${esc(mine)}"` })}</div></div>`
        + `<div class="sr" data-ws-path-row><div><b id="sr-ws-path">${tt('个人空间目录', 'Personal space folder')}</b>${wsSub ? `<small data-ws-sub>${esc(wsSub)}</small>` : ''}</div><div class="ctl bw-path-row"><input type="text" aria-labelledby="sr-ws-path" data-ws-path value="${esc(wsPathVal)}" placeholder="${tt('默认', 'Default')}" spellcheck="false"><button type="button" class="btn quiet" data-ws-pick>${tt('浏览', 'Browse')}</button></div></div>`
        + ctx.setting('agent.workspace_quota_mb', { step: 128, resettable: true })
        + ctx.setting('agent.improvement_program')
        + (about ? fact(tt('文件夹', 'Folder'), about.folder, copy(about.folder)) + fact(tt('密钥指纹', 'Key fingerprint'), about.fingerprint, copy(about.fingerprint)) : '')

    const isCurrentActive = ctx.id === (ctx.app && ctx.app.identity && ctx.app.identity.id) && !dataPage.isIdentityRetired(ctx)
    const personaFiles = ((p && p.files) || []).filter((f) => f.name !== 'MEMORY.md')
    const filesHtml = !p
        ? problem(failed.get('/api/app/persona'), { title: tt('无法加载人设文件', 'Failed to load persona files'), retry: 'settings' })
        : `<div class="lg">${tt('人设文件', 'Persona files')}</div>`
            + (personaFiles.length
                ? personaFiles.map((f) => {
                    const raw = (f.text || '').trim()
                    const lines = raw ? raw.split(/\r?\n/).length : 0
                    const editAction = isCurrentActive
                        ? `<button type="button" class="lb" data-act="customizations-jump" data-arg="rules" data-rule="${esc(`persona:${f.name}`)}">${tt('编辑…', 'Edit…')}</button>`
                        : `<button type="button" class="lb" data-act="persona-modal-edit" data-arg="${esc(f.name)}">${tt('编辑…', 'Edit…')}</button>`
                    const wizardAction = f.name === 'SOUL.md'
                        ? `<button type="button" class="lb" data-act="persona-wizard">${tt('性格设置…', 'Personality…')}</button>`
                        : ''
                    return row({
                        title: esc(f.name),
                        marks: raw ? `<span class="fv">${tt(`${lines} 行`, `${lines} line${lines === 1 ? '' : 's'}`)}</span>` : mark(tt('空', 'empty'), 'off'),
                        actions: wizardAction + editAction,
                    })
                }).join('')
                : empty(tt('暂无人设文件', 'No persona files')))

    const retiredNotice = dataPage.drawRetiredNotice(ctx)
    const dataActions = await dataPage.drawIdentityActions(ctx)
    return retiredNotice + overview + filesHtml + dataActions
}

export function wire(ctx, pane) {
    const p = lastPersona || {}
    const liveIdent = ((ctx.app && ctx.app.identities) || []).find((i) => i.id === ctx.id)
    const avPreset = (liveIdent && liveIdent.avatar_preset) || p.avatar_preset || 'ghost-cyan'
    const avHas = liveIdent && typeof liveIdent.has_avatar === 'boolean' ? liveIdent.has_avatar : !!p.has_avatar
    const avMtime = (liveIdent && liveIdent.avatar_mtime) || p.avatar_mtime || 0
    const avState = {
        avatarPreset: avPreset,
        avatarDataUrl: '',
        existingHasAvatar: avHas,
        clearCustomAvatar: false,
        existingIdentity: { id: ctx.id, avatar_preset: avPreset, has_avatar: avHas, avatar_mtime: avMtime },
    }
    const avStatus = pane.querySelector('[data-av-status]')
    wireAvatarPicker(pane, avState, {
        onChange: async (st, err) => {
            if (err) {
                if (avStatus) avStatus.innerHTML = `<span class="c-failed">${esc(err.message || String(err))}</span>`
                return
            }
            if (avStatus) avStatus.textContent = tt('保存中…', 'Saving…')
            const body = {
                identity: ctx.id,
                ...(st.avatarDataUrl ? { avatar_png_b64: st.avatarDataUrl } : { avatar_preset: st.avatarPreset, clear: !!st.clearCustomAvatar }),
            }
            const r = await post('/api/app/avatar', body)
            if (!r.ok) {
                if (avStatus) avStatus.innerHTML = `<span class="c-failed">${esc(r.error || tt('保存失败', 'Failed to save'))}</span>`
                return
            }
            st.existingHasAvatar = !!(r.data && r.data.has_avatar)
            st.existingIdentity = { id: ctx.id, ...(r.data || {}) }
            st.avatarDataUrl = ''
            st.clearCustomAvatar = false
            if (avStatus) avStatus.innerHTML = `<span class="c-done">${tt('已保存', 'Saved')}</span>`
            setTimeout(() => { if (avStatus) avStatus.textContent = '' }, 2000)
            if (ctx.app && ctx.app.reloadIdentities) ctx.app.reloadIdentities()
        },
    })
    const name = pane.querySelector('[data-rename] input')
    if (name) {
        const id = pane.querySelector('[data-rename] small')
        name.dataset.was = name.value
        name.onchange = () => lock(name, post('/api/agent/identity', { action: 'rename', id: ctx.id, name: name.value }).then((r) => {
            if (!r.ok) { name.value = name.dataset.was; return flash(name.parentElement, r.error || tt('重命名失败', 'Failed to rename'), { error: true, fix: r.fix || '' }) }
            name.dataset.was = name.value
            id.hidden = name.value.trim() === ctx.id
            flash(name.parentElement, tt('已保存', 'Saved'))
            ctx.app.reloadIdentities()
        }))
    }
    const wsPathEl = pane.querySelector('[data-ws-path]')
    if (wsPathEl) {
        wsPathEl.dataset.was = wsPathEl.value
        const saveWsPath = () => {
            const val = wsPathEl.value.trim()
            if (val === wsPathEl.dataset.was) return
            lock(wsPathEl, ctx.save('agent.workspace_path', val).then((r) => {
                if (!r.ok) {
                    wsPathEl.value = wsPathEl.dataset.was
                    return flash(wsPathEl.parentElement, r.error || tt('保存失败', 'Failed to save'), { error: true, fix: r.fix || '' })
                }
                wsPathEl.dataset.was = val
                flash(wsPathEl.parentElement, tt('已保存', 'Saved'))
            }))
        }
        wsPathEl.onchange = saveWsPath
        const wsPickBtn = pane.querySelector('[data-ws-pick]')
        if (wsPickBtn) {
            wsPickBtn.onclick = async () => {
                const initPath = wsPathEl.value.trim()
                const picked = await post('/api/app/pick_folder', initPath ? { initial: initPath } : {})
                if (picked.ok && picked.data && picked.data.path) {
                    wsPathEl.value = picked.data.path
                    saveWsPath()
                }
            }
        }
    }
    const btn = pane.querySelector('[data-own-model]')
    if (btn) {
        const defaultLabel = globalLlm.model ? models.modelLabel(globalLlm) : tt('未配置', 'Not set')
        const resolveEffectiveEntry = (modelId) => {
            const chosen = modelId ? modelsList.find((m) => m.id === modelId) : null
            const globalEntry = modelsList.find((m) => m.id === globalLlm.id) || (globalLlm.model ? globalLlm : null)
            return chosen || globalEntry
        }
        const getMenuState = () => {
            const selectedId = btn.dataset.value || ''
            const m = resolveEffectiveEntry(selectedId)
            const efforts = Array.isArray(m && m.efforts) ? m.efforts : []
            const gEff = ctx.value('model.reasoning_effort') || globalLlm.effort || 'default'
            const curIdEff = ctx.value('agent.reasoning_effort') || ''
            const effResolved = models.resolveEffectiveEffort({
                modelEntry: m,
                identityEffort: curIdEff,
                globalEffort: gEff,
            })
            const effG = (gEff && gEff !== 'default' && efforts.includes(gEff)) ? gEff : 'default'
            const followEffLabel = !selectedId
                ? tt(`跟随全局默认（${models.effortLabel(effG, m)}）`, `Follow global default (${models.effortLabel(effG, m)})`)
                : tt('跟随全局默认', 'Follow global default')
            const effortChoices = [
                { value: '', label: followEffLabel },
                { value: 'default', label: tt('模型默认', "Model's default") },
                ...efforts.map((e) => ({ value: e, label: models.effortLabel(e, m) })),
            ]
            const resolvedOpts = models.resolveEffectiveModelOptions({
                modelEntry: m,
                identityModel: selectedId,
                identityOptions: ctx.value('agent.model_options') || {},
                globalOptions: ctx.value('model.model_options') || globalLlm.model_options || {},
            })
            return {
                modelEntry: m,
                selectedId,
                defaultId: globalLlm.id || '',
                defaultLabel,
                modelsList,
                effort: effResolved,
                effortSelected: curIdEff,
                effortDisplay: !curIdEff
                    ? (effResolved && effResolved !== 'default' ? models.effortLabel(effResolved, m) : tt('全局默认', 'Global default'))
                    : curIdEff === 'default'
                        ? tt('模型默认', "Model's default")
                        : models.effortLabel(curIdEff, m),
                effortChoices,
                modelOptions: resolvedOpts,
            }
        }
        const refreshTrigger = () => {
            const st = getMenuState()
            const lbl = btn.querySelector('.mp-label')
            if (!lbl) return
            lbl.innerHTML = st.modelEntry
                ? models.modelSummaryHtml(st.modelEntry, {
                    effort: st.effort,
                    modelOptions: st.modelOptions,
                    followDefault: !st.selectedId,
                })
                : esc(st.selectedId || tt('跟随全局默认（未配置）', 'Follow global default (Not set)'))
        }
        btn.onclick = () => {
            models.openModelConfigPopover(btn, {
                getState: getMenuState,
                allowDefault: true,
                side: 'bottom',
                align: 'end',
                onAddProvider: () => ctx.app.openSettings('model'),
                onManage: () => ctx.app.openSettings('model'),
                onCatalogModels: (allModels) => { modelsList = allModels },
                onSelectModel: async (m, allModels) => {
                    if (Array.isArray(allModels)) modelsList = allModels
                    const val = m ? m.id : ''
                    if (val === (btn.dataset.value || '')) return
                    await lock(btn, ctx.save('agent.model', val).then((r) => {
                        if (!r.ok) return flash(btn.parentElement, r.error || tt('保存失败', 'Failed to save'), { error: true, fix: r.fix || '' })
                        btn.dataset.value = val
                        refreshTrigger()
                        flash(btn.parentElement, tt('已保存', 'Saved'))
                        ctx.app.reloadIdentities()
                        ctx.app.modelHint()
                    }))
                },
                onSelectEffort: async (lvl) => {
                    const r = await ctx.save('agent.reasoning_effort', lvl || null)
                    if (!r.ok) return flash(btn.parentElement, r.error || tt('保存失败', 'Failed to save'), { error: true, fix: r.fix || '' })
                    refreshTrigger()
                    flash(btn.parentElement, tt('已保存', 'Saved'))
                    ctx.app.reloadIdentities()
                    ctx.app.modelHint()
                },
                onSelectOption: async (optId, optVal) => {
                    const cur = ctx.value('agent.model_options') || {}
                    const nextMap = { ...(typeof cur === 'object' && cur ? cur : {}), [optId]: optVal }
                    const r = await ctx.save('agent.model_options', nextMap)
                    if (!r.ok) return flash(btn.parentElement, r.error || tt('保存失败', 'Failed to save'), { error: true, fix: r.fix || '' })
                    refreshTrigger()
                    flash(btn.parentElement, tt('已保存', 'Saved'))
                    ctx.app.reloadIdentities()
                    ctx.app.modelHint()
                },
            })
        }
    }
    const impLabel = pane.querySelector('#sr-agent-improvement_program')
    const impRow = impLabel && impLabel.closest('.sr')
    if (impRow) {
        fetchStarStatus().then((st) => {
            if (st && !st.available && document.contains(impRow)) {
                const sub = impRow.querySelector('small')
                const note = tt('未登录 gh', 'gh not signed in')
                if (sub && !sub.textContent.includes(note)) {
                    sub.textContent = `${sub.textContent} · ${note}`
                }
            }
        }).catch(() => {})
    }
}

export function actions(app) {
    const openPersonaModalEdit = (name) => {
        const entry = ((lastPersona && lastPersona.files) || []).find((f) => f.name === name)
        const currentText = (entry && entry.text) || ''
        const d = dialog(`<h5>${esc(name)} · ${esc((c && c.name) || '')}</h5>`
            + `<textarea class="field persona-ta" rows="12" spellcheck="false" aria-label="${esc(name)}">${esc(currentText)}</textarea>`
            + `<div class="row"><span class="res" role="status"></span><button type="button" class="btn quiet" data-no>${tt('取消', 'Cancel')}</button><button type="button" class="btn" data-default>${tt('保存', 'Save')}</button></div>`)
        d.classList.add('wide')
        const area = d.querySelector('textarea')
        d.querySelector('[data-no]').onclick = closeDialog
        press(d.querySelector('[data-default]'), async () => {
            const r = await post('/api/app/persona', { identity: c.id, file: name, text: area.value })
            if (!r.ok) {
                d.querySelector('.res').innerHTML = `<span class="c-failed">✕ ${esc(r.error || tt('保存失败', 'Failed to save'))}</span>${r.fix ? `<small class="fix">${esc(r.fix)}</small>` : ''}`
                return
            }
            closeDialog()
            toast(tt('已保存', 'Saved'))
            c.reload()
        })
        if (area) area.focus()
    }
    on('persona-modal-edit', (n) => openPersonaModalEdit(n.dataset.arg))
    on('persona-wizard', () => {
        if (!c) return
        const isCurrentActive = c.id === (app && app.identity && app.identity.id) && !dataPage.isIdentityRetired(c)
        return openPersonalityEditor(app, {
            identityId: c.id,
            identityName: c.name,
            onOpenRaw: () => {
                if (isCurrentActive && app && app.openCustomizations) {
                    app.openCustomizations('rules', { rule: 'persona:SOUL.md' })
                } else {
                    openPersonaModalEdit('SOUL.md')
                }
            },
            onSaved: async () => {
                if (app && app.reloadIdentities) await app.reloadIdentities()
                c.reload()
            },
        })
    })
    dataPage.actions(app)
}
