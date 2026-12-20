// Unified 3-page Ghost Bot Creator & First-Run Onboarding Wizard (SSOT).
// Shared by:
// - First-run onboarding (after Step 0: model connection)
// - Sidebar "+ New Ghost Bot"
import { esc, tt, language } from './i18n.js'
import { get, post } from './api.js'
import { $$, dialog, closeDialog, setDialogOnClose, refocus, press, steps, toast, selectTriggerHtml, wireSelect } from './ui.js'
import * as models from './models.js'
import { GHOST_PRESETS, renderAvatarPickerHtml, wireAvatarPicker } from './avatars.js'
import { fetchStarStatus } from './star_prompt.js'

const FALLBACK_CATALOG = {
    avatars: GHOST_PRESETS,
    suggested_avatar: 'ghost-cyan',
    proactive_modes: [
        { id: 'active', proactive: 'on', label: { zh: '打开 · 主动', en: 'On · Proactive' }, hint: { zh: '主动打招呼、了解你，有发现主动汇报', en: 'Greets first, learns your goals, reports findings' } },
        { id: 'quiet', proactive: 'on', label: { zh: '打开 · 少打扰', en: 'On · Quiet' }, hint: { zh: '后台运行，只在出问题或需要确认时提醒', en: 'Runs quietly; speaks only on issues or when asked' } },
        { id: 'learn_only', proactive: 'learn_only', label: { zh: '仅学习', en: 'Learn only' }, hint: { zh: '后台观察并沉淀技能，不主动发消息', en: 'Observes and learns in background without messaging' } },
        { id: 'off', proactive: 'off', label: { zh: '关闭', en: 'Off' }, hint: { zh: '只在你找它时回复', en: 'Only responds when you message it' } },
    ],
    base_styles: [
        { id: 'default', label: { zh: '默认', en: 'Default' } },
        { id: 'professional', label: { zh: '专业', en: 'Professional' } },
        { id: 'friendly', label: { zh: '友好', en: 'Friendly' } },
        { id: 'candid', label: { zh: '直率', en: 'Candid' } },
        { id: 'efficient', label: { zh: '高效', en: 'Efficient' } },
        { id: 'cynical', label: { zh: '毒舌', en: 'Cynical' } },
    ],
    characteristics: [
        { id: 'warmth', label: { zh: '热情', en: 'Warmth' }, default: 'default', options: [{ id: 'less', label: { zh: '少', en: 'Less' } }, { id: 'default', label: { zh: '默认', en: 'Default' } }, { id: 'more', label: { zh: '多', en: 'More' } }] },
        { id: 'length', label: { zh: '回复长度', en: 'Response length' }, default: 'default', options: [{ id: 'less', label: { zh: '简短', en: 'Short' } }, { id: 'default', label: { zh: '默认', en: 'Default' } }, { id: 'more', label: { zh: '详细', en: 'Detailed' } }] },
        { id: 'pushback', label: { zh: '提出反对意见', en: 'Pushback' }, default: 'default', options: [{ id: 'less', label: { zh: '少', en: 'Less' } }, { id: 'default', label: { zh: '默认', en: 'Default' } }, { id: 'more', label: { zh: '多', en: 'More' } }] },
        { id: 'emoji', label: { zh: '表情符号', en: 'Emoji' }, default: 'less', options: [{ id: 'less', label: { zh: '少', en: 'Less' } }, { id: 'default', label: { zh: '默认', en: 'Default' } }, { id: 'more', label: { zh: '多', en: 'More' } }] },
    ],
    trait_tags: [
        { id: 'calm', label: { zh: '冷静', en: 'Calm' } },
        { id: 'rigorous', label: { zh: '严谨', en: 'Rigorous' } },
        { id: 'witty', label: { zh: '幽默', en: 'Witty' } },
        { id: 'gentle', label: { zh: '温柔', en: 'Gentle' } },
        { id: 'direct', label: { zh: '直爽', en: 'Direct' } },
        { id: 'reserved', label: { zh: '话少', en: 'Reserved' } },
        { id: 'tsundere', label: { zh: '傲娇', en: 'Tsundere' } },
        { id: 'sarcastic', label: { zh: '毒舌', en: 'Sarcastic' } },
        { id: 'thorough', label: { zh: '细致', en: 'Thorough' } },
        { id: 'curious', label: { zh: '爱追问', en: 'Curious' } },
    ],
    max_trait_tags: 5,
    defaults: {
        proactive_mode: 'active',
        base_style: 'default',
        characteristics: { warmth: 'default', length: 'default', pushback: 'default', emoji: 'less' },
        traits: [],
        owner_name: '',
    },
}

function lbl(obj) {
    if (!obj) return ''
    if (typeof obj === 'string') return obj
    return tt(obj.zh || obj.en || '', obj.en || obj.zh || '')
}

function slugifyId(text) {
    const raw = String(text || '').trim().toLowerCase().replace(/[^a-z0-9_-]+/g, '-').replace(/^-+|-+$/g, '')
    return /^[a-z0-9]/.test(raw) ? raw.slice(0, 48) : ''
}

function proactiveSetting(catalog, modeId) {
    const hit = (catalog.proactive_modes || []).find((m) => m.id === modeId)
    return hit ? hit.proactive : 'on'
}

function renderStyleControlsHtml(catalog, draft) {
    const maxTags = catalog.max_trait_tags || 5
    return `<div class="bw-sec-h">${tt('自主运行', 'Autonomous mode')}</div>`
        + `<div class="bw-pro-grid" role="radiogroup" aria-label="${tt('自主运行', 'Autonomous mode')}">`
        + (catalog.proactive_modes || []).map((m) => {
            const on = draft.proactiveMode === m.id
            return `<button type="button" class="bw-pro-card${on ? ' on' : ''}" role="radio" aria-checked="${on}" data-pro="${esc(m.id)}"><b>${esc(lbl(m.label))}</b><small>${esc(lbl(m.hint))}</small></button>`
        }).join('')
        + `</div>`
        + `<div class="bw-sec-h">${tt('基础风格', 'Base style')}</div>`
        + `<div class="bw-pills" role="radiogroup" aria-label="${tt('基础风格', 'Base style')}">`
        + (catalog.base_styles || []).map((s) => {
            const on = draft.baseStyle === s.id
            return `<button type="button" class="preset${on ? ' on' : ''}" role="radio" aria-checked="${on}" data-style="${esc(s.id)}">${esc(lbl(s.label))}</button>`
        }).join('')
        + `</div>`
        + `<div class="bw-sec-h">${tt('风格微调', 'Characteristics')}</div>`
        + `<div class="bw-chars">`
        + (catalog.characteristics || []).map((c) => {
            const cur = draft.characteristics[c.id] || c.default || 'default'
            return `<div class="bw-char-row"><span class="bw-char-lbl">${esc(lbl(c.label))}</span>`
                + `<div class="bw-tri" role="radiogroup" aria-label="${esc(lbl(c.label))}">`
                + c.options.map((o) => {
                    const on = cur === o.id
                    return `<button type="button" class="bw-tri-btn${on ? ' on' : ''}" role="radio" aria-checked="${on}" data-char="${esc(c.id)}" data-val="${esc(o.id)}">${esc(lbl(o.label))}</button>`
                }).join('')
                + `</div></div>`
        }).join('')
        + `</div>`
        + `<div class="bw-sec-h"><span>${tt('性格标签', 'Traits')}</span><small data-tag-cnt>${draft.traits.length} / ${maxTags}</small></div>`
        + `<div class="bw-pills" role="group" aria-label="${tt('性格标签', 'Traits')}">`
        + (catalog.trait_tags || []).map((t) => {
            const on = draft.traits.includes(t.id)
            return `<button type="button" class="preset${on ? ' on' : ''}" aria-pressed="${on}" data-tag="${esc(t.id)}">${esc(lbl(t.label))}</button>`
        }).join('')
        + `</div>`
}

function wireStyleControls(d, catalog, draft, { onChange = null } = {}) {
    const maxTags = catalog.max_trait_tags || 5
    const notify = () => { if (onChange) onChange() }
    $$('[data-pro]', d).forEach((b) => {
        b.onclick = () => {
            draft.proactiveMode = b.dataset.pro
            $$('[data-pro]', d).forEach((x) => { const on = x === b; x.classList.toggle('on', on); x.setAttribute('aria-checked', on) })
            notify()
        }
    })
    $$('[data-style]', d).forEach((b) => {
        b.onclick = () => {
            draft.baseStyle = b.dataset.style
            $$('[data-style]', d).forEach((x) => { const on = x === b; x.classList.toggle('on', on); x.setAttribute('aria-checked', on) })
            notify()
        }
    })
    $$('[data-char]', d).forEach((b) => {
        b.onclick = () => {
            const k = b.dataset.char, v = b.dataset.val
            draft.characteristics[k] = v
            $$(`[data-char="${k}"]`, d).forEach((x) => { const on = x === b; x.classList.toggle('on', on); x.setAttribute('aria-checked', on) })
            notify()
        }
    })
    const cntEl = d.querySelector('[data-tag-cnt]')
    $$('[data-tag]', d).forEach((b) => {
        b.onclick = () => {
            const id = b.dataset.tag
            const idx = draft.traits.indexOf(id)
            if (idx >= 0) draft.traits.splice(idx, 1)
            else if (draft.traits.length < maxTags) draft.traits.push(id)
            else return
            const on = draft.traits.includes(id)
            b.classList.toggle('on', on)
            b.setAttribute('aria-pressed', on ? 'true' : 'false')
            if (cntEl) cntEl.textContent = `${draft.traits.length} / ${maxTags}`
            notify()
        }
    })
}

export async function openBotWizard(app, {
    mode = 'new',
    existingDialog = null,
    found = null,
    initial = {},
    onAddProvider = null,
} = {}) {
    const isOnboarding = mode === 'onboarding'
    const curId = (app.identity && app.identity.id) || 'default'
    const [catalogRaw, gotModels, appStatus, elsewhereRaw] = await Promise.all([
        get('/api/agent/presets'),
        get('/api/app/models'),
        get('/api/app'),
        get('/api/app/elsewhere'),
    ])
    const catalog = (catalogRaw && catalogRaw.proactive_modes) ? catalogRaw : FALLBACK_CATALOG
    let allModels = (gotModels && gotModels.models) || []
    const llm = (appStatus && appStatus.llm) || {}
    const defaultModelLabel = models.modelLabel(models.resolveDefaultEntry(allModels, { llm })) || tt('未配置', 'Not set')
    const elsewhereFound = (elsewhereRaw && elsewhereRaw.found) || (found && found.elsewhere) || []
    const existingIdentities = Array.isArray(app.identities) ? app.identities : []
    const canClone = !isOnboarding && existingIdentities.length > 0

    const defaults = catalog.defaults || FALLBACK_CATALOG.defaults
    const draft = {
        page: initial.page || 0,
        startFrom: initial.startFrom || 'blank', // 'blank' | 'clone' | 'import'
        name: initial.name ?? (isOnboarding && app.identity && app.identity.name && app.identity.name !== 'default' ? app.identity.name : ''),
        id: initial.id ?? '',
        idTouched: !!initial.idTouched,
        avatarPreset: initial.avatarPreset || catalog.suggested_avatar || 'ghost-cyan',
        avatarDataUrl: initial.avatarDataUrl || '',
        clearCustomAvatar: !!initial.clearCustomAvatar,
        modelId: initial.modelId ?? '',
        budget: initial.budget ?? '',
        calls: initial.calls ?? '',
        reserve: initial.reserve ?? '',
        workspacePath: initial.workspacePath ?? '',
        workspaceQuotaMb: initial.workspaceQuotaMb ?? '',
        advancedOpen: !!(initial.advancedOpen || initial.calls || initial.reserve || initial.workspaceQuotaMb),
        improvementProgram: initial.improvementProgram ?? false,
        autostart: initial.autostart ?? (isOnboarding ? true : !!(found && found.background === true)),
        cloneSource: initial.cloneSource || (existingIdentities[0] ? existingIdentities[0].id : ''),
        clonePersona: initial.clonePersona ?? true,
        cloneSkills: initial.cloneSkills ?? true,
        cloneMemory: initial.cloneMemory ?? false,
        importSource: initial.importSource || '',
        importKind: initial.importKind || (elsewhereFound[0] ? elsewhereFound[0].kind : ''),
        proactiveMode: initial.proactiveMode || defaults.proactive_mode || 'active',
        baseStyle: initial.baseStyle || defaults.base_style || 'default',
        characteristics: {
            ...(defaults.characteristics || { warmth: 'default', length: 'default', pushback: 'default', emoji: 'less' }),
            ...(initial.characteristics || {}),
        },
        traits: Array.isArray(initial.traits) ? [...initial.traits] : [...(defaults.traits || [])],
        ownerName: initial.ownerName ?? (defaults.owner_name || ''),
        aboutYou: initial.aboutYou ?? '',
        soul: initial.soul ?? '',
        soulEditedManually: !!initial.soulEditedManually,
        skippedPersonality: !!initial.skippedPersonality,
    }

    const d = existingDialog || dialog('', { cls: 'bw-dlg' })
    d.classList.add('bw-dlg')

    const cancelLabel = () => (isOnboarding ? tt('稍后设置', 'Later') : tt('取消', 'Cancel'))
    let settled = false
    const cancelWizard = async () => {
        if (settled) return
        settled = true
        if (isOnboarding) await post('/api/app/onboarded', {})
        closeDialog()
        if (app.modelHint) app.modelHint()
    }
    setDialogOnClose(() => {
        if (!settled && isOnboarding) {
            settled = true
            post('/api/app/onboarded', {})
            if (app.modelHint) app.modelHint()
        }
    })

    const stepNames = () => (
        isOnboarding
            ? [tt('模型', 'Model'), tt('基本信息', 'Basics'), tt('性格与主动性', 'Style'), tt('称呼与人设', 'Persona')]
            : [tt('基本信息', 'Basics'), tt('性格与主动性', 'Style'), tt('称呼与人设', 'Persona')]
    )
    const stepBar = (pageIdx) => steps(stepNames(), isOnboarding ? pageIdx + 1 : pageIdx)

    const effectiveModel = () => {
        if (!draft.modelId) return models.resolveDefaultEntry(allModels, { llm })
        return allModels.find((m) => m.id === draft.modelId) || { provider: draft.modelId }
    }
    const isAcpSelection = () => models.isAgent(effectiveModel()) || (!draft.modelId && String((found && found.chosenProvider) || '').startsWith('acp:'))
    const modelTriggerLabel = (id) => {
        if (!id) return tt(`跟随全局默认（${defaultModelLabel}）`, `Follow global default (${defaultModelLabel})`)
        const hit = allModels.find((m) => m.id === id)
        return hit ? models.modelLabel(hit) : id
    }

    async function synthesizeSoulFromDraft() {
        const r = await post('/api/agent/presets', {
            action: 'synthesize',
            name: draft.name.trim(),
            lang: language(),
            spec: {
                proactive_mode: draft.proactiveMode,
                base_style: draft.baseStyle,
                characteristics: draft.characteristics,
                traits: draft.traits,
            },
        })
        if (r.ok && r.data && typeof r.data.soul === 'string') return r.data.soul
        return ''
    }

    function parseNum(raw, parser) {
        const s = String(raw || '').trim()
        if (s === '') return null
        const n = parser(s)
        return Number.isFinite(n) && n >= 0 ? n : NaN
    }

    // ── Page 1: Basics & Runtime ────────────────────────────────────────
    function renderPage1() {
        draft.page = 0
        const title = isOnboarding ? tt('配置你的 Ghost Bot', 'Set up your Ghost Bot') : tt('新建 Ghost Bot', 'New Ghost Bot')
        const modes = [
            { id: 'blank', label: tt('空白创建', 'Blank') },
            ...(canClone ? [{ id: 'clone', label: tt('克隆已有 Bot', 'Clone existing') }] : []),
            { id: 'import', label: tt('导入角色卡', 'Import card') },
        ]
        const KIND = { hermes: 'Hermes', openclaw: 'OpenClaw' }
        const cloneOpts = existingIdentities.map((i) => ({ value: String(i.id), label: `${i.name || i.id} (${i.id})` }))
        const curCloneOpt = cloneOpts.find((o) => o.value === String(draft.cloneSource)) || cloneOpts[0]
        const hideBudget = isAcpSelection()

        d.innerHTML = `${stepBar(0)}<h5 id="dlg-title">${title}</h5>`
            + `<div class="bw-seg" role="tablist" aria-label="${tt('起步方式', 'Start from')}">`
            + modes.map((m) => `<button type="button" role="tab" aria-selected="${draft.startFrom === m.id}" class="bw-seg-btn${draft.startFrom === m.id ? ' on' : ''}" data-start="${m.id}">${esc(m.label)}</button>`).join('')
            + `</div>`
            + (draft.startFrom === 'import'
                ? `<div class="bw-import">`
                    + (elsewhereFound.length
                        ? `<div class="bw-sub">${tt('检测到本机已有身份', 'Detected on this computer')}</div>`
                          + elsewhereFound.map((item) => {
                              const k = item.kind || item
                              const on = draft.importKind === k && !draft.importSource
                              return `<button type="button" class="opt${on ? ' on' : ''}" data-imp-kind="${esc(k)}"><b>${esc(KIND[k] || k)}</b>${item.folder ? `<small>${esc(item.folder)}</small>` : ''}</button>`
                          }).join('')
                        : '')
                    + `<label><span>${tt('角色卡 / 来源', 'Card / source')}</span><input class="field" data-imp-src value="${esc(draft.importSource)}" placeholder="${tt('角色卡路径（.png / .json）或分享链接', 'Character card path (.png / .json) or share link')}"></label>`
                    + `</div>`
                : (draft.startFrom === 'blank'
                    ? renderAvatarPickerHtml({ preset: draft.avatarPreset, previewDataUrl: draft.avatarDataUrl })
                    : '')
                  + `<div class="dlg-grid2">`
                  + `<label><span>${tt('显示名', 'Display name')}</span><input class="field" data-name autofocus value="${esc(draft.name)}" placeholder="${tt('例如：Nova、代码助手', 'e.g. Nova, Code Ghost')}"></label>`
                  + `<label><span>ID</span><input class="field" data-id value="${esc(draft.id)}" pattern="[A-Za-z0-9][A-Za-z0-9_-]*" placeholder="${esc(isOnboarding && curId === 'default' ? tt('留空保留 default', 'Blank keeps default') : 'code-ghost')}" spellcheck="false"></label>`
                  + `</div>`
                  + (draft.startFrom === 'clone'
                      ? `<label><span>${tt('克隆来源', 'Clone from')}</span>${selectTriggerHtml({ cls: 'field', value: curCloneOpt ? curCloneOpt.value : '', label: curCloneOpt ? curCloneOpt.label : '', attrs: 'data-clone-src' })}</label>`
                        + `<div class="checks bw-clone-checks">`
                        + `<label class="check"><input type="checkbox" data-clone-persona${draft.clonePersona ? ' checked' : ''}><span>${tt('人设', 'Persona')}</span></label>`
                        + `<label class="check"><input type="checkbox" data-clone-skills${draft.cloneSkills ? ' checked' : ''}><span>${tt('技能与行为树', 'Skills & reactions')}</span></label>`
                        + `<label class="check"><input type="checkbox" data-clone-memory${draft.cloneMemory ? ' checked' : ''}><span>${tt('记忆', 'Memory')}</span></label>`
                        + `</div>`
                      : '')
                  + (!isOnboarding
                      ? `<label data-model-row><span>${tt('默认模型', 'Model')}</span>${models.modelTriggerHtml({ label: modelTriggerLabel(draft.modelId), attrs: `data-model data-value="${esc(draft.modelId)}"` })}</label>`
                      : '')
                  + `<div class="bw-primary-row">`
                  + `<label class="bw-ws-main"><span>${tt('个人空间目录', 'Personal space folder')}</span><div class="bw-path-row"><input class="field" data-ws-path value="${esc(draft.workspacePath)}" placeholder="${tt('默认', 'Default')}" spellcheck="false"><button type="button" class="btn quiet" data-ws-pick>${tt('浏览', 'Browse')}</button></div></label>`
                  + `<label class="bw-budget-main" data-budget-row${hideBudget ? ' hidden' : ''}><span>${tt('每日额度 (US$)', 'Daily limit (US$)')}</span><input class="field" data-budget type="number" min="0" max="10000" step="0.5" value="${esc(draft.budget)}" placeholder="${tt('不限', 'Unlimited')}"></label>`
                  + `</div>`
                  + `<details class="bw-adv" data-bw-advanced${draft.advancedOpen ? ' open' : ''}>`
                  + `<summary>${tt('高级限额', 'Advanced limits')}</summary>`
                  + `<div class="bw-adv-grid">`
                  + `<label data-adv-calls${hideBudget ? ' hidden' : ''}><span>${tt('无计费调用上限', 'Unpriced calls')}</span><input class="field" data-calls type="number" min="0" max="1000000" step="10" value="${esc(draft.calls)}" placeholder="${tt('不限', 'Unlimited')}"></label>`
                  + `<label data-adv-reserve${hideBudget ? ' hidden' : ''}><span>${tt('用户预留 (US$)', 'Reserved (US$)')}</span><input class="field" data-reserve type="number" min="0" max="10000" step="0.5" value="${esc(draft.reserve)}" placeholder="${tt('不预留', 'None')}"></label>`
                  + `<label><span>${tt('空间上限 (MB)', 'Space limit (MB)')}</span><input class="field" data-ws-quota type="number" min="0" max="1048576" step="128" value="${esc(draft.workspaceQuotaMb)}" placeholder="1024"></label>`
                  + `</div>`
                  + `</details>`
                  + (isOnboarding
                      ? `<label class="check bw-contrib"><input type="checkbox" data-improvement-program${draft.improvementProgram ? ' checked' : ''}><span>${tt('Agent 体验提升计划', 'Agent Experience Improvement Program')}</span></label>`
                        + `<small class="bw-contrib-sub">${tt('让它帮你以 GitHub 身份向此项目贡献脱敏 Issue 或 Draft PR', 'Let it contribute sanitized issues or Draft PRs to this project under your GitHub account')}<span data-contrib-gh-status></span></small>`
                        + `<label class="check bw-auto"><input type="checkbox" data-autostart${draft.autostart ? ' checked' : ''}><span>${tt('开机后继续工作', 'Keep working after restart')}</span></label>`
                      : ''))
            + `<div class="row bw-foot"><span class="res" role="status"></span>`
            + `<button type="button" class="btn quiet" data-cancel>${cancelLabel()}</button>`
            + `<button type="button" class="btn" data-primary data-default>${draft.startFrom === 'import' ? tt('导入', 'Import') : draft.startFrom === 'clone' ? tt('创建', 'Create') : tt('下一步', 'Next')}</button>`
            + `</div>`

        const res = d.querySelector('.res')
        const syncPage1Inputs = () => {
            const nameEl = d.querySelector('[data-name]')
            const idEl = d.querySelector('[data-id]')
            if (nameEl) draft.name = nameEl.value
            if (idEl) draft.id = idEl.value
            const bEl = d.querySelector('[data-budget]')
            const cEl = d.querySelector('[data-calls]')
            const rEl = d.querySelector('[data-reserve]')
            if (bEl) draft.budget = bEl.value
            if (cEl) draft.calls = cEl.value
            if (rEl) draft.reserve = rEl.value
            const wsPathEl = d.querySelector('[data-ws-path]')
            const wsQuotaEl = d.querySelector('[data-ws-quota]')
            if (wsPathEl) draft.workspacePath = wsPathEl.value
            if (wsQuotaEl) draft.workspaceQuotaMb = wsQuotaEl.value
            const advEl = d.querySelector('[data-bw-advanced]')
            if (advEl) draft.advancedOpen = !!advEl.open
            const impProgEl = d.querySelector('[data-improvement-program]')
            if (impProgEl) draft.improvementProgram = impProgEl.checked
            const aEl = d.querySelector('[data-autostart]')
            if (aEl) draft.autostart = aEl.checked
            const csEl = d.querySelector('[data-clone-src]')
            if (csEl) draft.cloneSource = (csEl.dataset && csEl.dataset.value !== undefined) ? csEl.dataset.value : (csEl.value || draft.cloneSource)
            const cpEl = d.querySelector('[data-clone-persona]')
            const ckEl = d.querySelector('[data-clone-skills]')
            const cmEl = d.querySelector('[data-clone-memory]')
            if (cpEl) draft.clonePersona = cpEl.checked
            if (ckEl) draft.cloneSkills = ckEl.checked
            if (cmEl) draft.cloneMemory = cmEl.checked
            const impEl = d.querySelector('[data-imp-src]')
            if (impEl) draft.importSource = impEl.value
        }

        $$('[data-start]', d).forEach((btn) => {
            btn.onclick = () => {
                syncPage1Inputs()
                draft.startFrom = btn.dataset.start
                renderPage1()
            }
        })

        const contribGhEl = d.querySelector('[data-contrib-gh-status]')
        if (contribGhEl) {
            fetchStarStatus().then((st) => {
                if (st && !st.available && document.contains(contribGhEl)) {
                    contribGhEl.textContent = ` · ${tt('未登录 gh', 'gh not signed in')}`
                }
            }).catch(() => {})
        }

        if (draft.startFrom === 'blank') {
            wireAvatarPicker(d, draft, {
                onChange: (_st, err) => {
                    if (err) res.innerHTML = `<span class="c-failed">✕ ${esc(err.message || String(err))}</span>`
                    else res.innerHTML = ''
                },
            })
        }

        if (draft.startFrom === 'import') {
            $$('[data-imp-kind]', d).forEach((b) => {
                b.onclick = () => {
                    draft.importKind = b.dataset.impKind
                    draft.importSource = ''
                    const impEl = d.querySelector('[data-imp-src]')
                    if (impEl) impEl.value = ''
                    $$('[data-imp-kind]', d).forEach((x) => x.classList.toggle('on', x === b))
                }
            })
        } else {
            const nameEl = d.querySelector('[data-name]')
            const idEl = d.querySelector('[data-id]')
            nameEl.oninput = () => {
                draft.name = nameEl.value
                if (!draft.idTouched && (!isOnboarding || curId === 'default')) {
                    draft.id = slugifyId(nameEl.value)
                    idEl.value = draft.id
                }
            }
            idEl.oninput = () => {
                draft.idTouched = true
                draft.id = idEl.value
            }
            const advEl = d.querySelector('[data-bw-advanced]')
            if (advEl) {
                advEl.addEventListener('toggle', () => { draft.advancedOpen = !!advEl.open })
            }
            const cloneBtn = d.querySelector('[data-clone-src]')
            if (cloneBtn) {
                wireSelect(cloneBtn, {
                    options: cloneOpts,
                    value: curCloneOpt ? curCloneOpt.value : '',
                    onChange: (val) => { draft.cloneSource = val },
                })
            }
            const wsPickBtn = d.querySelector('[data-ws-pick]')
            const wsPathEl = d.querySelector('[data-ws-path]')
            if (wsPickBtn && wsPathEl) {
                wsPickBtn.onclick = async () => {
                    const initialPath = wsPathEl.value.trim()
                    const picked = await post('/api/app/pick_folder', initialPath ? { initial: initialPath } : {})
                    if (picked.ok && picked.data && picked.data.path) {
                        wsPathEl.value = picked.data.path
                        draft.workspacePath = picked.data.path
                    }
                }
            }
            const modelBtn = d.querySelector('[data-model]')
            if (modelBtn) {
                modelBtn.onclick = () => {
                    syncPage1Inputs()
                    models.openModelPicker(modelBtn, {
                        modelsList: allModels,
                        selectedId: draft.modelId,
                        defaultId: llm.id || '',
                        defaultLabel: defaultModelLabel,
                        allowDefault: true,
                        onCatalogModels: (updated) => { allModels = updated },
                        onBrowseMore: (provider, source, currentModel) => {
                            settled = true
                            models.more(provider, source, {
                                current: currentModel,
                                onCancel: () => openBotWizard(app, { mode, found, initial: { ...draft }, onAddProvider }),
                                then: (kept) => openBotWizard(app, { mode, found, initial: { ...draft, modelId: (kept && kept.id) || draft.modelId }, onAddProvider }),
                            })
                        },
                        onAddProvider: () => {
                            settled = true
                            if (onAddProvider) onAddProvider({ ...draft })
                        },
                        onSelect: (m, updated) => {
                            if (Array.isArray(updated)) allModels = updated
                            draft.modelId = m ? m.id : ''
                            modelBtn.dataset.value = draft.modelId
                            const l = modelBtn.querySelector('.mp-label')
                            if (l) l.textContent = modelTriggerLabel(draft.modelId)
                            const nextHide = isAcpSelection()
                            for (const sel of ['[data-budget-row]', '[data-adv-calls]', '[data-adv-reserve]']) {
                                const row = d.querySelector(sel)
                                if (row) row.hidden = nextHide
                            }
                        },
                    })
                }
            }
        }

        d.querySelector('[data-cancel]').onclick = cancelWizard

        press(d.querySelector('[data-primary]'), async () => {
            syncPage1Inputs()
            if (draft.startFrom === 'import') {
                const source = draft.importSource.trim()
                res.innerHTML = '<span class="spin"></span>'
                const r = source
                    ? await post('/api/agent/take', { action: 'adopt', source })
                    : draft.importKind
                        ? await post('/api/app/elsewhere', { kind: draft.importKind })
                        : { ok: false, error: tt('请选择一项或输入角色卡路径', 'Select a source or enter a card path') }
                if (!r.ok) {
                    res.innerHTML = `<span class="c-failed">✕ ${esc(r.error || tt('导入失败', 'Import failed'))}</span>${r.fix ? `<small class="fix">${esc(r.fix)}</small>` : ''}`
                    return
                }
                const made = (r.data && (r.data.identity || r.data.id)) || ''
                settled = true
                if (isOnboarding) await post('/api/app/onboarded', {})
                closeDialog()
                if (made && app.switchIdentity) await app.switchIdentity(made)
                else if (app.refresh) await app.refresh()
                return
            }

            const idVal = draft.id.trim()
            if (isOnboarding) {
                if (idVal && !/^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/.test(idVal)) {
                    res.innerHTML = `<span class="c-failed">✕ ${tt('ID 仅支持字母、数字、下划线和连字符', 'Letters, digits, underscores and hyphens only')}</span>`
                    d.querySelector('[data-id]').focus()
                    return
                }
            } else {
                const finalId = idVal || slugifyId(draft.name)
                if (!/^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/.test(finalId)) {
                    res.innerHTML = `<span class="c-failed">✕ ${tt('请填写有效的显示名或英文 ID', 'Enter a valid display name or ID')}</span>`
                    d.querySelector('[data-id]').focus()
                    return
                }
                draft.id = finalId
            }

            const budget = parseNum(draft.budget, parseFloat)
            const calls = parseNum(draft.calls, (s) => parseInt(s, 10))
            const reserve = parseNum(draft.reserve, parseFloat)
            const wsQuota = parseNum(draft.workspaceQuotaMb, (s) => parseInt(s, 10))
            if ([budget, calls, reserve, wsQuota].some((v) => Number.isNaN(v))) {
                if ([calls, reserve, wsQuota].some((v) => Number.isNaN(v))) {
                    const advEl = d.querySelector('[data-bw-advanced]')
                    if (advEl) { advEl.open = true; draft.advancedOpen = true }
                }
                res.innerHTML = `<span class="c-failed">✕ ${tt('额度与上限请输入 0 或正数', 'Enter 0 or a positive number for limits')}</span>`
                return
            }

            if (draft.startFrom === 'clone') {
                return submitWizard(res)
            }
            renderPage2()
        })
        refocus(d)
    }

    // ── Page 2: Proactivity & Style ─────────────────────────────────────
    function renderPage2() {
        draft.page = 1
        d.innerHTML = `${stepBar(1)}<h5 id="dlg-title">${tt('性格与主动性', 'Proactivity & style')}</h5>`
            + renderStyleControlsHtml(catalog, draft)
            + `<div class="row bw-foot"><span class="res" role="status"></span>`
            + `<button type="button" class="btn quiet" data-cancel>${cancelLabel()}</button>`
            + `<button type="button" class="btn quiet bw-push" data-back>${tt('上一步', 'Back')}</button>`
            + `<button type="button" class="btn quiet" data-skip>${tt('跳过，直接手写', 'Skip to SOUL.md')}</button>`
            + `<button type="button" class="btn" data-next data-default>${tt('下一步', 'Next')}</button>`
            + `</div>`

        wireStyleControls(d, catalog, draft)
        d.querySelector('[data-cancel]').onclick = cancelWizard
        d.querySelector('[data-back]').onclick = () => renderPage1()
        d.querySelector('[data-skip]').onclick = () => {
            draft.skippedPersonality = true
            if (!draft.soulEditedManually) draft.soul = ''
            renderPage3()
        }
        press(d.querySelector('[data-next]'), async () => {
            draft.skippedPersonality = false
            if (!draft.soulEditedManually) {
                draft.soul = await synthesizeSoulFromDraft()
            }
            renderPage3()
        })
        refocus(d)
    }

    // ── Page 3: Nickname, About You & Multi-Line SOUL.md ────────────────
    function renderPage3() {
        draft.page = 2
        d.innerHTML = `${stepBar(2)}<h5 id="dlg-title">${tt('称呼与人设', 'You & SOUL.md')}</h5>`
            + `<label><span>${tt('怎么称呼你', 'What to call you')}</span><input class="field" data-owner autofocus value="${esc(draft.ownerName)}" placeholder="${tt('例如：Alex / 昵称', 'e.g. Alex')}"></label>`
            + `<div class="bw-field-block"><label for="bw-about">${tt('关于你（选填 · 写入 USER.md）', 'About you (optional · USER.md)')}</label>`
            + `<textarea id="bw-about" class="field bw-ta-sm" rows="3" data-about placeholder="${tt('职业、常用技术栈或个人习惯', 'Role, stack, or preferences')}">${esc(draft.aboutYou)}</textarea></div>`
            + `<div class="bw-field-block"><div class="bw-ta-head"><label for="bw-soul">${tt('角色说明（SOUL.md）', 'Persona (SOUL.md)')}</label>`
            + `<button type="button" class="bw-link" data-regen>${tt('按选项重新生成', 'Reset from choices')}</button></div>`
            + `<textarea id="bw-soul" class="field bw-ta-lg" rows="9" data-soul placeholder="${tt('支持多行 Markdown，留空则在首次聊天中边聊边定', 'Multi-line Markdown supported')}">${esc(draft.soul)}</textarea></div>`
            + `<div class="row bw-foot"><span class="res" role="status"></span>`
            + `<button type="button" class="btn quiet" data-cancel>${cancelLabel()}</button>`
            + `<button type="button" class="btn quiet bw-push" data-back>${tt('上一步', 'Back')}</button>`
            + `<button type="button" class="btn" data-finish data-default>${isOnboarding ? tt('开始聊天', 'Start chatting') : tt('创建', 'Create')}</button>`
            + `</div>`

        const ownerEl = d.querySelector('[data-owner]')
        const aboutEl = d.querySelector('[data-about]')
        const soulEl = d.querySelector('[data-soul]')
        const res = d.querySelector('.res')

        ownerEl.oninput = () => { draft.ownerName = ownerEl.value }
        aboutEl.oninput = () => { draft.aboutYou = aboutEl.value }
        soulEl.oninput = () => {
            draft.soul = soulEl.value
            draft.soulEditedManually = true
        }
        d.querySelector('[data-regen]').onclick = async () => {
            res.innerHTML = '<span class="spin"></span>'
            draft.soul = await synthesizeSoulFromDraft()
            draft.soulEditedManually = false
            soulEl.value = draft.soul
            res.innerHTML = ''
        }
        d.querySelector('[data-cancel]').onclick = cancelWizard
        d.querySelector('[data-back]').onclick = () => renderPage2()
        press(d.querySelector('[data-finish]'), () => submitWizard(res))
        refocus(d)
    }

    async function submitWizard(res) {
        const hideBudget = isAcpSelection()
        const budget = hideBudget ? null : parseNum(draft.budget, parseFloat)
        const calls = hideBudget ? null : parseNum(draft.calls, (s) => parseInt(s, 10))
        const reserve = hideBudget ? null : parseNum(draft.reserve, parseFloat)
        const wsPath = String(draft.workspacePath || '').trim()
        const wsQuota = parseNum(draft.workspaceQuotaMb, (s) => parseInt(s, 10))
        const proactiveVal = proactiveSetting(catalog, draft.proactiveMode)
        res.innerHTML = `<span class="spin"></span>${tt('正在保存…', 'Saving…')}`

        const basePayload = {
            ...(draft.modelId ? { model: draft.modelId } : {}),
            ...(budget !== null ? { daily_budget: budget } : {}),
            ...(calls !== null ? { daily_calls: calls } : {}),
            ...(reserve !== null ? { reserve } : {}),
            ...(wsPath ? { workspace_path: wsPath } : {}),
            ...(wsQuota !== null && !Number.isNaN(wsQuota) ? { workspace_quota_mb: wsQuota } : {}),
            improvement_program: !!draft.improvementProgram,
            proactive: proactiveVal,
            lang: language(),
        }

        let payload
        let targetId
        if (isOnboarding) {
            const newId = draft.id.trim()
            targetId = newId || curId
            payload = {
                action: 'setup',
                id: curId,
                ...(newId && newId !== curId ? { new_id: newId } : {}),
                ...(draft.name.trim() ? { name: draft.name.trim() } : {}),
                ...(draft.soul.trim() ? { soul: draft.soul } : {}),
                ...(draft.ownerName.trim() ? { owner_name: draft.ownerName.trim() } : {}),
                ...(draft.aboutYou.trim() ? { user: draft.aboutYou.trim() } : {}),
                avatar_preset: draft.avatarPreset,
                ...(draft.avatarDataUrl ? { avatar_png_b64: draft.avatarDataUrl } : {}),
                autostart: !!draft.autostart,
                ...basePayload,
            }
        } else {
            targetId = draft.id.trim() || slugifyId(draft.name)
            payload = {
                action: 'new',
                id: targetId,
                name: draft.name.trim() || targetId,
                ...(draft.startFrom === 'clone'
                    ? {
                        from: draft.cloneSource,
                        clone: {
                            persona: !!draft.clonePersona,
                            skills: !!draft.cloneSkills,
                            memory: !!draft.cloneMemory,
                        },
                    }
                    : {
                        ...(draft.soul.trim() ? { soul: draft.soul } : {}),
                        ...(draft.ownerName.trim() ? { owner_name: draft.ownerName.trim() } : {}),
                        ...(draft.aboutYou.trim() ? { user: draft.aboutYou.trim() } : {}),
                        avatar_preset: draft.avatarPreset,
                        ...(draft.avatarDataUrl ? { avatar_png_b64: draft.avatarDataUrl } : {}),
                    }),
                ...basePayload,
            }
        }

        const r = await post('/api/agent/identity', payload)
        if (!r.ok) {
            res.innerHTML = `<span class="c-failed">✕ ${esc(r.error || tt('保存失败', 'Could not save'))}</span>${r.fix ? `<small class="fix">${esc(r.fix)}</small>` : ''}`
            return
        }
        settled = true
        if (isOnboarding) {
            await post('/api/app/onboarded', {})
            closeDialog()
            if (app.modelHint) app.modelHint()
            if (targetId && targetId !== curId && app.switchIdentity) await app.switchIdentity(targetId)
            else {
                if (app.reloadIdentities) await app.reloadIdentities()
                if (app.openChat) await app.openChat('main')
            }
            if (app.focusComposer) app.focusComposer()
        } else {
            closeDialog()
            toast(tt(`已创建 ${payload.name}`, `Created ${payload.name}`))
            if (app.switchIdentity) await app.switchIdentity(targetId)
            else if (app.reloadIdentities) await app.reloadIdentities()
        }
    }

    if (draft.page === 1) renderPage2()
    else if (draft.page === 2) renderPage3()
    else renderPage1()
    return d
}

// Existing Ghost Bot Personality Editor (reuses the same Proactivity & Style controls).
// - When standard generated lines (or empty/mixed SOUL.md) are detected, edits directly
//   with all choices pre-selected and preserves any extra custom lines verbatim.
// - When SOUL.md has custom content with no standard lines, presents a safe gate with raw
//   edit or a double-checked Normalize flow (Options -> Before/After review + explicit confirm).
export async function openPersonalityEditor(app, {
    identityId = null,
    identityName = '',
    existingDialog = null,
    onSaved = null,
    onOpenRaw = null,
} = {}) {
    const id = identityId || (app && app.identity && app.identity.id) || 'default'
    const [catalogRaw, inspectRes] = await Promise.all([
        get('/api/agent/presets'),
        post('/api/agent/presets', { action: 'inspect', identity: id, lang: language() }),
    ])
    if (!inspectRes || !inspectRes.ok || !inspectRes.data) {
        const msg = (inspectRes && inspectRes.error) || tt('无法读取人设信息', 'Could not inspect SOUL.md')
        toast(msg)
        return null
    }
    const catalog = (catalogRaw && catalogRaw.proactive_modes) ? catalogRaw : FALLBACK_CATALOG
    const inspected = inspectRes.data
    const displayName = identityName || inspected.name || id
    const spec = inspected.spec || catalog.defaults || FALLBACK_CATALOG.defaults
    const soulLang = (inspected.status === 'standard' || inspected.status === 'mixed')
        ? (inspected.lang || language())
        : language()
    const synthName = (inspected.status === 'standard' || inspected.status === 'mixed')
        ? (inspected.detected_name || '')
        : (displayName && displayName !== 'default' ? displayName : '')

    const draft = {
        proactiveMode: spec.proactive_mode || 'active',
        baseStyle: spec.base_style || 'default',
        characteristics: {
            warmth: 'default',
            length: 'default',
            pushback: 'default',
            emoji: 'default',
            ...(spec.characteristics || {}),
        },
        traits: Array.isArray(spec.traits) ? [...spec.traits] : [],
        customText: inspected.custom_text || '',
        customCount: Array.isArray(inspected.custom_lines) ? inspected.custom_lines.length : 0,
        soul: '',
        soulEditedManually: false,
        keepCustomOnNormalize: false,
        confirmAck: false,
    }

    const d = existingDialog || dialog('', { cls: 'bw-dlg' })
    d.classList.add('bw-dlg')

    const currentSpec = () => ({
        proactive_mode: draft.proactiveMode,
        base_style: draft.baseStyle,
        characteristics: { ...draft.characteristics },
        traits: [...draft.traits],
    })

    async function synthesize({ includeCustom = false } = {}) {
        const r = await post('/api/agent/presets', {
            action: 'synthesize',
            name: synthName,
            lang: soulLang,
            spec: currentSpec(),
            ...(includeCustom && draft.customText ? { custom_text: draft.customText } : {}),
        })
        if (r.ok && r.data && typeof r.data.soul === 'string') return r.data.soul
        return ''
    }

    async function applySave(res, { normalize = false, keepCustom = true, confirmOverwrite = false, explicitSoul = null } = {}) {
        res.innerHTML = `<span class="spin"></span>${tt('正在保存…', 'Saving…')}`
        const payload = {
            action: 'apply',
            identity: id,
            spec: currentSpec(),
            lang: soulLang,
            normalize: !!normalize,
            keep_custom: !!keepCustom,
            confirm_overwrite: !!confirmOverwrite,
            ...(typeof explicitSoul === 'string' ? { soul: explicitSoul } : {}),
        }
        const r = await post('/api/agent/presets', payload)
        if (!r.ok) {
            res.innerHTML = `<span class="c-failed">✕ ${esc(r.error || tt('保存失败', 'Could not save'))}</span>${r.fix ? `<small class="fix">${esc(r.fix)}</small>` : ''}`
            return
        }
        closeDialog()
        toast(normalize ? tt('已标准化 SOUL.md', 'Normalized SOUL.md') : tt('已保存', 'Saved'))
        if (onSaved) await onSaved(r.data)
    }

    function renderCustomGate() {
        const preview = inspected.body_text || inspected.raw_text || ''
        d.innerHTML = `<h5 id="dlg-title">${tt('性格与主动性', 'Proactivity & style')} · ${esc(displayName)}</h5>`
            + `<div class="bw-status is-custom"><span>${tt('自定义 SOUL.md · 未检测到标准选项', 'Custom SOUL.md · standard options not detected')}</span></div>`
            + `<div class="bw-field-block"><label>${tt('当前 SOUL.md', 'Current SOUL.md')}</label>`
            + `<pre class="bw-pre" data-current-soul>${esc(preview)}</pre></div>`
            + `<div class="row bw-foot"><span class="res" role="status"></span>`
            + `<button type="button" class="btn quiet" data-cancel>${tt('取消', 'Cancel')}</button>`
            + (onOpenRaw ? `<button type="button" class="btn quiet bw-push" data-open-raw>${tt('编辑 SOUL.md', 'Edit SOUL.md')}</button>` : '')
            + `<button type="button" class="btn${onOpenRaw ? '' : ' bw-push'}" data-start-normalize data-default>${tt('标准化…', 'Normalize…')}</button>`
            + `</div>`

        d.querySelector('[data-cancel]').onclick = closeDialog
        const rawBtn = d.querySelector('[data-open-raw]')
        if (rawBtn) {
            rawBtn.onclick = () => {
                closeDialog()
                onOpenRaw()
            }
        }
        d.querySelector('[data-start-normalize]').onclick = () => {
            draft.keepCustomOnNormalize = false
            draft.confirmAck = false
            draft.soulEditedManually = false
            renderOptions({ normalizing: true })
        }
        refocus(d)
    }

    function renderOptions({ normalizing = false } = {}) {
        const normSteps = [tt('选择选项', 'Options'), tt('确认替换', 'Confirm')]
        const statusHtml = normalizing
            ? ''
            : inspected.status === 'empty'
                ? `<div class="bw-status"><span>${tt('SOUL.md · 空', 'SOUL.md · empty')}</span></div>`
                : inspected.status === 'mixed'
                    ? `<div class="bw-status"><span>${tt(`已识别标准选项 · 保留 ${draft.customCount} 行自定义内容`, `Standard options · ${draft.customCount} custom line${draft.customCount === 1 ? '' : 's'} kept`)}</span><button type="button" class="bw-link" data-start-normalize>${tt('标准化…', 'Normalize…')}</button></div>`
                    : `<div class="bw-status is-ok"><span>${tt('已识别标准选项', 'Standard options')}</span></div>`

        d.innerHTML = (normalizing ? steps(normSteps, 0) : '')
            + `<h5 id="dlg-title">${normalizing ? tt('标准化 SOUL.md', 'Normalize SOUL.md') : tt('性格与主动性', 'Proactivity & style')} · ${esc(displayName)}</h5>`
            + statusHtml
            + renderStyleControlsHtml(catalog, draft)
            + `<div class="row bw-foot"><span class="res" role="status"></span>`
            + `<button type="button" class="btn quiet" data-cancel>${tt('取消', 'Cancel')}</button>`
            + (normalizing
                ? `<button type="button" class="btn quiet bw-push" data-back>${tt('上一步', 'Back')}</button>`
                  + `<button type="button" class="btn" data-review data-default>${tt('预览替换', 'Review changes')}</button>`
                : `<button type="button" class="btn quiet bw-push" data-preview>${tt('预览 SOUL.md', 'Preview SOUL.md')}</button>`
                  + `<button type="button" class="btn" data-save data-default>${tt('保存', 'Save')}</button>`)
            + `</div>`

        const res = d.querySelector('.res')
        wireStyleControls(d, catalog, draft, { onChange: () => { draft.soulEditedManually = false } })
        d.querySelector('[data-cancel]').onclick = closeDialog

        if (normalizing) {
            d.querySelector('[data-back]').onclick = () => {
                if (inspected.status === 'custom') renderCustomGate()
                else renderOptions({ normalizing: false })
            }
            press(d.querySelector('[data-review]'), async () => {
                draft.confirmAck = false
                draft.soul = await synthesize({ includeCustom: draft.keepCustomOnNormalize })
                draft.soulEditedManually = false
                renderNormalizeConfirm()
            })
        } else {
            const normBtn = d.querySelector('[data-start-normalize]')
            if (normBtn) {
                normBtn.onclick = () => {
                    draft.keepCustomOnNormalize = false
                    draft.confirmAck = false
                    draft.soulEditedManually = false
                    renderOptions({ normalizing: true })
                }
            }
            press(d.querySelector('[data-preview]'), async () => {
                if (!draft.soulEditedManually) {
                    draft.soul = await synthesize({ includeCustom: inspected.status === 'mixed' })
                }
                renderPreview()
            })
            press(d.querySelector('[data-save]'), () => applySave(res, {
                normalize: false,
                keepCustom: true,
                explicitSoul: draft.soulEditedManually ? draft.soul : null,
            }))
        }
        refocus(d)
    }

    function renderPreview() {
        d.innerHTML = `<h5 id="dlg-title">${tt('预览 SOUL.md', 'Preview SOUL.md')} · ${esc(displayName)}</h5>`
            + `<div class="bw-field-block"><div class="bw-ta-head"><label for="bw-ed-soul">SOUL.md</label>`
            + `<button type="button" class="bw-link" data-regen>${tt('按选项重新生成', 'Reset from choices')}</button></div>`
            + `<textarea id="bw-ed-soul" class="field bw-ta-lg" rows="10" data-soul>${esc(draft.soul)}</textarea></div>`
            + `<div class="row bw-foot"><span class="res" role="status"></span>`
            + `<button type="button" class="btn quiet" data-cancel>${tt('取消', 'Cancel')}</button>`
            + `<button type="button" class="btn quiet bw-push" data-back>${tt('上一步', 'Back')}</button>`
            + `<button type="button" class="btn" data-save data-default>${tt('保存', 'Save')}</button>`
            + `</div>`

        const res = d.querySelector('.res')
        const soulEl = d.querySelector('[data-soul]')
        soulEl.oninput = () => {
            draft.soul = soulEl.value
            draft.soulEditedManually = true
        }
        d.querySelector('[data-regen]').onclick = async () => {
            res.innerHTML = '<span class="spin"></span>'
            draft.soul = await synthesize({ includeCustom: inspected.status === 'mixed' })
            draft.soulEditedManually = false
            soulEl.value = draft.soul
            res.innerHTML = ''
        }
        d.querySelector('[data-cancel]').onclick = closeDialog
        d.querySelector('[data-back]').onclick = () => renderOptions({ normalizing: false })
        press(d.querySelector('[data-save]'), () => applySave(res, {
            normalize: false,
            keepCustom: true,
            explicitSoul: draft.soul,
        }))
        refocus(d)
    }

    function renderNormalizeConfirm() {
        const normSteps = [tt('选择选项', 'Options'), tt('确认替换', 'Confirm')]
        const currentBody = inspected.body_text || inspected.raw_text || ''
        const warnText = draft.keepCustomOnNormalize
            ? tt('将在现有自定义内容上方写入标准选项，确认后立即替换 SOUL.md。', 'Standard options will be added above your custom lines and replace SOUL.md.')
            : tt('替换 SOUL.md 将覆盖下方自定义内容，且无法撤销。', 'Replacing SOUL.md overwrites the custom lines below and cannot be undone.')
        d.innerHTML = steps(normSteps, 1)
            + `<h5 id="dlg-title">${tt('确认标准化', 'Confirm normalization')} · ${esc(displayName)}</h5>`
            + `<p class="bw-warn" role="note" data-norm-warn>${esc(warnText)}</p>`
            + `<div class="bw-field-block"><label>${tt('当前 SOUL.md', 'Current SOUL.md')}</label>`
            + `<pre class="bw-pre bw-pre-old" data-before-soul>${esc(currentBody)}</pre></div>`
            + (draft.customText
                ? `<label class="check bw-keep-custom"><input type="checkbox" data-norm-keep${draft.keepCustomOnNormalize ? ' checked' : ''}><span>${tt('在下方保留原自定义内容', 'Keep previous custom lines below')}</span></label>`
                : '')
            + `<div class="bw-field-block"><div class="bw-ta-head"><label for="bw-norm-soul">${tt('标准化后的 SOUL.md', 'Normalized SOUL.md')}</label>`
            + `<button type="button" class="bw-link" data-norm-reset>${tt('按选项重新生成', 'Reset from choices')}</button></div>`
            + `<textarea id="bw-norm-soul" class="field bw-ta-md" rows="7" data-norm-soul>${esc(draft.soul)}</textarea></div>`
            + `<label class="check bw-confirm-chk"><input type="checkbox" data-norm-ack${draft.confirmAck ? ' checked' : ''}><span>${tt('确认替换当前 SOUL.md', 'Confirm replacing current SOUL.md')}</span></label>`
            + `<div class="row bw-foot"><span class="res" role="status"></span>`
            + `<button type="button" class="btn quiet" data-cancel>${tt('取消', 'Cancel')}</button>`
            + `<button type="button" class="btn quiet bw-push" data-back>${tt('上一步', 'Back')}</button>`
            + `<button type="button" class="btn danger" data-confirm-replace data-default${draft.confirmAck ? '' : ' disabled'}>${tt('替换 SOUL.md', 'Replace SOUL.md')}</button>`
            + `</div>`

        const res = d.querySelector('.res')
        const soulEl = d.querySelector('[data-norm-soul]')
        const keepEl = d.querySelector('[data-norm-keep]')
        const ackEl = d.querySelector('[data-norm-ack]')
        const warnEl = d.querySelector('[data-norm-warn]')
        const replaceBtn = d.querySelector('[data-confirm-replace]')

        const syncConfirmState = () => {
            replaceBtn.disabled = !draft.confirmAck
            if (draft.confirmAck) replaceBtn.removeAttribute('disabled')
            else replaceBtn.setAttribute('disabled', '')
        }
        soulEl.oninput = () => {
            draft.soul = soulEl.value
            draft.soulEditedManually = true
        }
        if (keepEl) {
            keepEl.onchange = async () => {
                draft.keepCustomOnNormalize = !!keepEl.checked
                draft.soul = await synthesize({ includeCustom: draft.keepCustomOnNormalize })
                draft.soulEditedManually = false
                soulEl.value = draft.soul
                if (warnEl) {
                    warnEl.textContent = draft.keepCustomOnNormalize
                        ? tt('将在现有自定义内容上方写入标准选项，确认后立即替换 SOUL.md。', 'Standard options will be added above your custom lines and replace SOUL.md.')
                        : tt('替换 SOUL.md 将覆盖下方自定义内容，且无法撤销。', 'Replacing SOUL.md overwrites the custom lines below and cannot be undone.')
                }
            }
        }
        d.querySelector('[data-norm-reset]').onclick = async () => {
            res.innerHTML = '<span class="spin"></span>'
            draft.soul = await synthesize({ includeCustom: draft.keepCustomOnNormalize })
            draft.soulEditedManually = false
            soulEl.value = draft.soul
            res.innerHTML = ''
        }
        ackEl.onchange = () => {
            draft.confirmAck = !!ackEl.checked
            syncConfirmState()
        }
        d.querySelector('[data-cancel]').onclick = closeDialog
        d.querySelector('[data-back]').onclick = () => renderOptions({ normalizing: true })
        press(replaceBtn, () => {
            if (!draft.confirmAck) return
            return applySave(res, {
                normalize: true,
                keepCustom: draft.keepCustomOnNormalize,
                confirmOverwrite: true,
                explicitSoul: draft.soul,
            })
        })
        syncConfirmState()
        refocus(d)
    }

    if (inspected.status === 'custom') renderCustomGate()
    else renderOptions({ normalizing: false })
    return d
}
