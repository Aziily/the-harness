// Settings › Memory & Learning (Identity): compact learning policy strip + review model,
// paired with the full two-pane Memory workbench scoped to the selected Ghost Bot (`ctx.id`).
import { esc, tt, language } from '../i18n.js'
import { post, failed } from '../api.js'
import { flash, lock, empty, problem, toast, said, confirm, dialog, closeDialog, selectTriggerHtml, wireSelect } from '../ui.js'
import { icon } from '../icons.js'
import { sashHtml } from '../sash.js'
import { settingHint, said as saidText } from '../names.js'
import * as models from '../models.js'

export const identity = true
export const split = true

let reviewModels = []
let selectedMemory = null // "scope:name"
let memoryQuery = ''
let memoryFilter = 'all'
let lastMemState = null

export function onOpen(opts) {
    if (opts && opts.memory) selectedMemory = opts.memory
}

function activeChatScope(ctx) {
    const app = ctx.app || {}
    if (!app.identity || ctx.id !== app.identity.id) return {}
    if (app.chatScope) return app.chatScope()
    if (app.isDraft && app.isDraft()) return app.draft && app.draft.place ? { place: app.draft.place } : {}
    return app.chat ? { chat: app.chat } : {}
}

export async function draw(ctx) {
    const scopeParams = activeChatScope(ctx)
    const [got, gotModels] = await Promise.all([
        ctx.get('/api/app/rules', { identity: ctx.id, ...scopeParams }),
        ctx.get('/api/app/models'),
    ])
    if (!got) {
        lastMemState = null
        return problem(failed.get('/api/app/rules'), { title: tt('无法加载记忆与学习数据', 'Failed to load learning & memory'), retry: 'settings' })
    }

    reviewModels = (gotModels && gotModels.models) || []
    const reviewVal = ctx.value('learning.review_model') || ''
    const reviewEntry = reviewModels.find((m) => m.id === reviewVal)
    const reviewSpec = ctx.spec('learning.review_model') || {}
    const reviewTitle = saidText(reviewSpec.title) || tt('反思模型', 'Review model')
    const reviewHint = settingHint(reviewSpec)
    const reviewLabel = reviewEntry ? models.modelLabel(reviewEntry) : reviewVal || tt('此身份的模型', "This identity's model")
    const reviewRow = reviewSpec.shown === false
        ? ''
        : `<div class="sr" data-review-model-row><div><b id="sr-review-model">${esc(reviewTitle)}</b>${reviewHint ? `<small>${esc(reviewHint)}</small>` : ''}</div><div class="ctl">${models.modelTriggerHtml({ label: reviewLabel, attrs: `aria-labelledby="sr-review-model" data-review-model data-value="${esc(reviewVal)}"` })}</div></div>`

    const policyHtml = `<div class="st-policy-strip">`
        + ctx.setting('learning.mode')
        + reviewRow
        + ctx.setting('agent.keep_days')
        + ctx.setting('learning.admission')
        + ctx.setting('learning.active_minutes')
        + `<div data-adv-slot></div>`
        + `</div>`

    const placeId = got.place || null
    const placeTitle = got.place_title || got.project || placeId || ''
    const stats = got.memory_stats || {}
    const memFiles = (got.files || []).filter((f) => f.scope === 'memory' || f.scope === 'memory_archive' || (f.scope === 'persona' && f.name === 'MEMORY.md'))
    const keyOf = (f) => `${f.scope}:${f.name}`
    const activeEntries = memFiles.filter((f) => f.scope === 'memory')
    const archivedEntries = memFiles.filter((f) => f.scope === 'memory_archive')
    const projectEntries = placeId ? activeEntries.filter((f) => f.mem_scope === 'project' && f.place === placeId) : []
    const globalEntries = activeEntries.filter((f) => (f.mem_scope || 'private') === 'private')
    const scopedEntries = activeEntries.filter((f) => f.mem_scope === 'scoped')
    const chatEntries = activeEntries.filter((f) => f.mem_scope === 'chat')
    const indexFile = memFiles.find((f) => f.name === 'MEMORY.md') || null

    if (memoryFilter === 'project' && !placeId) memoryFilter = 'all'
    if (memoryFilter === 'chat' && !chatEntries.length) memoryFilter = 'all'
    if (!selectedMemory || !memFiles.some((f) => keyOf(f) === selectedMemory)) {
        const first = projectEntries[0] || globalEntries[0] || scopedEntries[0] || chatEntries[0] || activeEntries[0] || archivedEntries[0] || indexFile
        selectedMemory = first ? keyOf(first) : null
    }
    if (ctx.setDirty) ctx.setDirty(false)

    const fmtChars = (n) => (n >= 1000 ? `${(n / 1000).toFixed(1)}k` : String(n || 0))
    const budgetText = stats.hot_limit ? `${fmtChars(stats.hot_chars || 0)} / ${fmtChars(stats.hot_limit)}` : ''

    const filterBtns = [
        ...(placeId ? [['project', `${tt('项目', 'Project')} ${projectEntries.length}`]] : []),
        ['global', `${tt('全局', 'Global')} ${globalEntries.length}`],
        ['scoped', `${tt('按需', 'Scoped')} ${scopedEntries.length}`],
        ...(chatEntries.length ? [['chat', `${tt('对话', 'Chat')} ${chatEntries.length}`]] : []),
        ['archive', `${tt('归档', 'Archive')} ${archivedEntries.length}`],
        ['all', `${tt('全部', 'All')}`],
    ]

    const identRow = ((ctx.app && ctx.app.identities) || []).find((i) => i.id === ctx.id)
    const retired = !!(identRow && identRow.moved)

    lastMemState = {
        scopeParams, placeId, placeTitle, budgetText, retired,
        memFiles, activeEntries, archivedEntries, projectEntries, globalEntries, scopedEntries, chatEntries, indexFile,
    }

    return policyHtml
        + `<div class="cu-split st-split-body" data-mem-wb>`
        + `<div class="cu-left">`
        + `<div class="cu-bar">`
        + `<input class="field" type="search" data-mem-q value="${esc(memoryQuery)}" placeholder="${tt('搜索记忆…', 'Search memory…')}">`
        + (retired ? '' : `<button type="button" class="b" data-mem-new>${icon('plus', 13)}${tt('新建', 'New')}</button>`)
        + `</div>`
        + `<div class="cu-scope-bar">`
        + `<div class="cu-scope-pills">${filterBtns.map(([id, label]) => `<button type="button" class="cu-scope-pill${memoryFilter === id ? ' on' : ''}" data-mem-filter="${id}">${esc(label)}</button>`).join('')}</div>`
        + `${budgetText ? `<span class="cu-mem-budget" title="${tt('热记忆字符预算', 'Hot memory budget')}">${esc(budgetText)}</span>` : ''}`
        + `</div>`
        + `<div class="cu-list" data-mem-list></div>`
        + `</div>`
        + sashHtml('custom')
        + `<div class="cu-right" data-mem-detail></div>`
        + `</div>`
}

export function wire(ctx, pane) {
    const btn = pane.querySelector('[data-review-model]')
    if (btn) {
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

    const wb = pane.querySelector('[data-mem-wb]')
    if (!wb || !lastMemState) return
    const st = lastMemState
    const keyOf = (f) => `${f.scope}:${f.name}`
    const listEl = wb.querySelector('[data-mem-list]')
    const detailEl = wb.querySelector('[data-mem-detail]')

    const scopeLabel = (f) => {
        if (f.scope === 'memory_archive') return tt('已归档', 'Archived')
        if (f.mem_scope === 'project') {
            if (st.placeId && f.place === st.placeId) return tt('当前项目', 'Project')
            return f.place_title || f.place || tt('项目', 'Project')
        }
        if (f.mem_scope === 'scoped') return tt('按需挂载', 'Scoped')
        if (f.mem_scope === 'chat') return tt('对话', 'Chat')
        return tt('全局', 'Global')
    }

    const whyLabel = (f) => {
        const why = f.why_loaded || ''
        if (why === 'bt_on_demand') return tt('行为树按需挂载', 'BT on-demand')
        if (why === 'unmounted_scoped') return tt('未挂载', 'Unmounted')
        if (why === 'archived') return tt('已归档', 'Archived')
        if (why === 'always_hot:project') return tt('常驻 · 项目', 'Always hot · Project')
        if (why === 'always_hot:chat') return tt('常驻 · 对话', 'Always hot · Chat')
        if (why === 'always_hot:global') return tt('常驻 · 全局', 'Always hot · Global')
        return ''
    }

    const poolForFilter = () => {
        if (memoryFilter === 'project') return st.projectEntries
        if (memoryFilter === 'global') return st.globalEntries
        if (memoryFilter === 'scoped') return st.scopedEntries
        if (memoryFilter === 'chat') return st.chatEntries
        if (memoryFilter === 'archive') return st.archivedEntries
        return st.activeEntries
    }

    const drawList = () => {
        const q = memoryQuery.trim().toLowerCase()
        const pool = poolForFilter()
        const filtered = q
            ? pool.filter((f) => {
                const nodes = (f.mounted_by || []).map((m) => `${m.node || ''} ${m.when || ''}`).join(' ')
                return `${f.title || ''} ${f.name} ${f.place_title || ''} ${nodes} ${f.text || ''}`.toLowerCase().includes(q)
            })
            : pool
        const idxHtml = (memoryFilter === 'all' && st.indexFile)
            ? `<div class="cu-sec">${tt('索引', 'Index')}</div>`
                + `<button type="button" class="cu-item${keyOf(st.indexFile) === selectedMemory ? ' on' : ''}" data-mem-sel="${esc(keyOf(st.indexFile))}">`
                + `${icon('context', 14)}<span class="cu-it-main"><b>MEMORY.md</b><small>${esc(st.budgetText || tt('只读', 'Read-only'))}</small></span></button>`
            : ''
        const secLabel = memoryFilter === 'project'
            ? `${st.placeTitle || tt('当前项目', 'Project')} (${filtered.length})`
            : memoryFilter === 'global'
                ? `${tt('全局', 'Global')} (${filtered.length})`
                : memoryFilter === 'scoped'
                    ? `${tt('按需挂载', 'Scoped')} (${filtered.length})`
                    : memoryFilter === 'chat'
                        ? `${tt('对话', 'Chat')} (${filtered.length})`
                        : memoryFilter === 'archive'
                            ? `${tt('已归档', 'Archived')} (${filtered.length})`
                            : `${tt('记忆', 'Memory')} (${filtered.length})`
        const entHtml = `<div class="cu-sec">${esc(secLabel)}</div>`
            + (filtered.length
                ? filtered.map((f) => {
                    const mounts = Array.isArray(f.mounted_by) ? f.mounted_by : []
                    const mountTag = mounts.length
                        ? `BT:${mounts.map((m) => m.node).filter(Boolean).join(',')}`
                        : (f.why_loaded === 'unmounted_scoped' ? tt('未挂载', 'Unmounted') : '')
                    const meta = [scopeLabel(f), mountTag, f.visibility === 'private' ? tt('仅私密', 'Private') : '', f.name].filter(Boolean).join(' · ')
                    return `<button type="button" class="cu-item${f.scope === 'memory_archive' ? ' dim' : ''}${keyOf(f) === selectedMemory ? ' on' : ''}" data-mem-sel="${esc(keyOf(f))}">`
                        + `${icon('file', 14)}<span class="cu-it-main"><b>${esc(f.title || f.name)}</b><small>${esc(meta)}</small></span></button>`
                }).join('')
                : empty(q ? tt('没有匹配', 'No matches') : tt('暂无条目', 'Empty'), ''))
        listEl.innerHTML = idxHtml + entHtml
    }

    const drawDetail = () => {
        if (ctx.setDirty) ctx.setDirty(false)
        const cur = st.memFiles.find((f) => keyOf(f) === selectedMemory) || null
        if (!cur) {
            detailEl.innerHTML = empty(tt('未选择记忆', 'No memory selected'), '')
            return
        }
        const ro = !!cur.readonly || st.retired
        const isArch = cur.scope === 'memory_archive'
        const isMem = cur.scope === 'memory'
        const curScopeVal = cur.mem_scope === 'project' ? 'project' : cur.mem_scope === 'scoped' ? 'scoped' : 'private'
        const curVisVal = cur.visibility === 'private' ? 'private' : 'shared'
        const scopeOpts = [
            ...(st.placeId ? [{ value: 'project', label: tt('当前项目', 'Project') }] : []),
            { value: 'private', label: tt('全局', 'Global') },
            { value: 'scoped', label: tt('按需挂载', 'Scoped') },
        ]
        const curScopeOpt = scopeOpts.find((o) => o.value === curScopeVal) || scopeOpts[0]
        const visOpts = [
            { value: 'shared', label: tt('共享', 'Shared') },
            { value: 'private', label: tt('仅私密', 'Private') },
        ]
        const curVisOpt = visOpts.find((o) => o.value === curVisVal) || visOpts[0]
        const scopeSelect = (isMem && !st.retired && cur.mem_scope !== 'chat')
            ? selectTriggerHtml({ cls: 'cu-scope-sel', value: curScopeOpt.value, label: curScopeOpt.label, attrs: `data-mem-scope aria-label="${esc(tt('作用域', 'Scope'))}"` })
            : ''
        const visSelect = (isMem && !st.retired)
            ? selectTriggerHtml({ cls: 'cu-scope-sel', value: curVisOpt.value, label: curVisOpt.label, attrs: `data-mem-vis aria-label="${esc(tt('可见性', 'Visibility'))}"` })
            : ''
        const mounts = Array.isArray(cur.mounted_by) ? cur.mounted_by : []
        const provWhy = whyLabel(cur)
        const provHtml = (isMem || isArch) && (provWhy || mounts.length)
            ? `<div class="cu-mem-prov" data-mem-prov>`
                + `${provWhy ? `<span class="cu-prov-pill${cur.why_loaded === 'unmounted_scoped' ? ' warn' : ''}">${esc(provWhy)}</span>` : ''}`
                + `${mounts.map((m) => `<button type="button" class="cu-prov-node${m.enabled === false ? ' dim' : ''}" data-mem-bt="${esc(m.node)}" title="${esc(m.when || '')}">${esc(m.node)}${m.when ? `<small>${esc(m.when)}</small>` : ''}${m.enabled === false ? `<em>${esc(tt('停用', 'off'))}</em>` : ''}</button>`).join('')}`
                + `</div>`
            : ''
        const subLine = [scopeLabel(cur), curVisVal === 'private' ? tt('仅私密', 'Private') : '', cur.archive_reason || '', cur.path].filter(Boolean).join(' · ')
        detailEl.innerHTML = `<div class="cu-ins-head">`
            + `<div><h3>${esc(cur.title || cur.name)}</h3><p class="cu-sub">${esc(subLine)}</p></div>`
            + `<div class="cu-ins-acts">`
            + `${ro ? '' : `<span class="cu-dirty" data-dirty hidden>${tt('未保存', 'Unsaved')}</span>`}`
            + `${scopeSelect}${visSelect}`
            + `${isMem && !st.retired ? `<button type="button" class="b quiet" data-mem-archive>${tt('归档', 'Archive')}</button>` : ''}`
            + `${isArch && !st.retired ? `<button type="button" class="b" data-mem-restore>${tt('恢复', 'Restore')}</button>` : ''}`
            + `${(isMem || isArch) && !st.retired ? `<button type="button" class="b quiet danger" data-mem-del>${tt('删除', 'Delete')}</button>` : ''}`
            + `${ro ? '' : `<button type="button" class="b" data-mem-save>${tt('保存', 'Save')}</button>`}`
            + `</div></div>`
            + `${provHtml}`
            + `<textarea class="cu-editor" data-mem-text spellcheck="false"${ro ? ' readonly' : ''} placeholder="${tt('输入记忆内容…', 'Memory content…')}">${esc(cur.text || '')}</textarea>`
        const ta = detailEl.querySelector('[data-mem-text]'), dirty = detailEl.querySelector('[data-dirty]')
        const scSel = detailEl.querySelector('[data-mem-scope]')
        const visSel = detailEl.querySelector('[data-mem-vis]')
        const syncDirty = () => {
            if (!dirty) return
            const textChanged = ta ? ta.value !== (cur.text || '') : false
            const scopeChanged = scSel ? scSel.value !== curScopeVal : false
            const visChanged = visSel ? visSel.value !== curVisVal : false
            const isDirty = textChanged || scopeChanged || visChanged
            if (ctx.setDirty) ctx.setDirty(isDirty)
            dirty.hidden = !isDirty
        }
        if (ta && !ro) ta.oninput = syncDirty
        if (scSel) wireSelect(scSel, { options: scopeOpts, value: curScopeVal, align: 'end', onChange: syncDirty })
        if (visSel) wireSelect(visSel, { options: visOpts, value: curVisVal, align: 'end', onChange: syncDirty })
    }

    const openNewMemoryDialog = () => {
        const defaultScope = memoryFilter === 'scoped'
            ? 'scoped'
            : ((memoryFilter === 'global' || !st.placeId) ? 'private' : 'project')
        const newScopeOpts = [
            ...(st.placeId ? [{ value: 'project', label: `${tt('当前项目', 'Project')} · ${st.placeTitle}` }] : []),
            { value: 'private', label: tt('全局', 'Global') },
            { value: 'scoped', label: tt('按需挂载', 'Scoped') },
        ]
        const curNewScope = newScopeOpts.find((o) => o.value === defaultScope) || newScopeOpts[0]
        const newVisOpts = [
            { value: 'shared', label: tt('共享', 'Shared') },
            { value: 'private', label: tt('仅私密', 'Private') },
        ]
        const d = dialog(`<h5>${tt('新建记忆', 'New Memory')}</h5>
            <label><span>${tt('标题', 'Title')}</span><input class="field" data-m-title placeholder="${tt('例如：测试命令', 'e.g. Test command')}" autofocus></label>
            <label><span>${tt('作用域', 'Scope')}</span>${selectTriggerHtml({ cls: 'field', value: curNewScope.value, label: curNewScope.label, attrs: 'data-m-scope' })}</label>
            <label><span>${tt('可见性', 'Visibility')}</span>${selectTriggerHtml({ cls: 'field', value: 'shared', label: newVisOpts[0].label, attrs: 'data-m-vis' })}</label>
            <label><span>${tt('文件名', 'Filename')}</span><input class="field" data-m-slug placeholder="test-command.md" spellcheck="false"></label>
            <label><span>${tt('内容', 'Content')}</span><textarea class="field" data-m-body rows="5" placeholder="${tt('记忆正文…', 'Content…')}"></textarea></label>
            <div class="row"><span class="res" role="status"></span><button type="button" class="btn quiet" data-no>${tt('取消', 'Cancel')}</button><button type="button" class="btn" data-default>${tt('创建', 'Create')}</button></div>`)
        const titleIn = d.querySelector('[data-m-title]'), slugIn = d.querySelector('[data-m-slug]')
        const bodyIn = d.querySelector('[data-m-body]'), scopeIn = d.querySelector('[data-m-scope]')
        const visIn = d.querySelector('[data-m-vis]'), res = d.querySelector('.res')
        if (scopeIn) wireSelect(scopeIn, { options: newScopeOpts, value: curNewScope.value })
        if (visIn) wireSelect(visIn, { options: newVisOpts, value: 'shared' })
        titleIn.oninput = () => {
            if (slugIn.dataset.touched) return
            const base = titleIn.value.trim().toLowerCase().replace(/[^a-z0-9\u4e00-\u9fa5_-]+/g, '-').replace(/^-+|-+$/g, '')
            slugIn.value = base ? `${base}.md` : ''
        }
        slugIn.oninput = () => { slugIn.dataset.touched = '1' }
        d.querySelector('[data-no]').onclick = closeDialog
        d.querySelector('[data-default]').onclick = async () => {
            const titleVal = titleIn.value.trim()
            let file = slugIn.value.trim().replace(/[\\/]/g, '')
            if (!file) file = `note-${Date.now().toString(36)}.md`
            if (!file.endsWith('.md')) file += '.md'
            if (file.startsWith('.')) { res.innerHTML = `<span class="c-failed">✕ ${tt('文件名不能以点开头', 'Filename cannot start with a dot')}</span>`; return }
            const content = bodyIn.value.trim()
            const chosenScope = scopeIn ? scopeIn.value : 'private'
            const chosenVis = visIn ? visIn.value : 'shared'
            const keyVal = titleVal || file.replace(/\.md$/i, '')
            const md = `---\nkey: ${JSON.stringify(keyVal)}\nscope: ${JSON.stringify(chosenScope)}\n`
                + (chosenVis === 'private' ? `visibility: "private"\n` : '')
                + (chosenScope === 'project' && st.placeId ? `place: ${JSON.stringify(st.placeId)}\n` : '')
                + `---\n${content || keyVal}\n`
            const r = await post('/api/app/rules', {
                identity: ctx.id, ...st.scopeParams, scope: 'memory',
                mem_scope: chosenScope, visibility: chosenVis,
                ...(chosenScope === 'project' && st.placeId ? { place: st.placeId } : {}),
                file, text: md,
            })
            if (!r.ok) { res.innerHTML = `<span class="c-failed">✕ ${esc(r.error)}</span>`; return }
            closeDialog()
            selectedMemory = `memory:${file}`
            if (memoryFilter === 'archive') memoryFilter = chosenScope === 'project' ? 'project' : (chosenScope === 'scoped' ? 'scoped' : 'global')
            toast(tt(`已创建 ${keyVal}`, `Created ${keyVal}`))
            return ctx.reload()
        }
    }

    const qIn = wb.querySelector('[data-mem-q]')
    if (qIn) qIn.oninput = () => { memoryQuery = qIn.value; drawList() }
    wb.onclick = async (e) => {
        const flt = e.target.closest('[data-mem-filter]')
        if (flt) {
            if (flt.dataset.memFilter === memoryFilter) return
            if (ctx.guardUnsaved && !(await ctx.guardUnsaved())) return
            memoryFilter = flt.dataset.memFilter
            wb.querySelectorAll('[data-mem-filter]').forEach((b) => b.classList.toggle('on', b.dataset.memFilter === memoryFilter))
            const pool = poolForFilter()
            if (!pool.some((f) => keyOf(f) === selectedMemory)) {
                selectedMemory = pool[0] ? keyOf(pool[0]) : (memoryFilter === 'all' && st.indexFile ? keyOf(st.indexFile) : null)
            }
            drawList(); drawDetail(); return
        }
        if (e.target.closest('[data-mem-new]')) {
            if (ctx.guardUnsaved && !(await ctx.guardUnsaved())) return
            openNewMemoryDialog(); return
        }
        const btBtn = e.target.closest('[data-mem-bt]')
        if (btBtn) {
            if (ctx.guardUnsaved && !(await ctx.guardUnsaved())) return
            const nodeName = btBtn.dataset.memBt
            if (ctx.app && ctx.app.identity && ctx.id !== ctx.app.identity.id && ctx.app.switchIdentity && !st.retired) {
                await ctx.app.switchIdentity(ctx.id)
            }
            if (ctx.app && ctx.app.openCustomizations) ctx.app.openCustomizations('tree', { node: nodeName })
            return
        }
        const sel = e.target.closest('[data-mem-sel]')
        if (sel) {
            if (sel.dataset.memSel === selectedMemory) return
            if (ctx.guardUnsaved && !(await ctx.guardUnsaved())) return
            selectedMemory = sel.dataset.memSel
            drawList(); drawDetail(); return
        }
        const arch = e.target.closest('[data-mem-archive]')
        if (arch) {
            const cur = st.memFiles.find((f) => keyOf(f) === selectedMemory)
            if (!cur || cur.scope !== 'memory') return
            arch.disabled = true
            const r = await post('/api/app/rules', { identity: ctx.id, ...st.scopeParams, scope: 'memory', file: cur.name, action: 'archive' })
            arch.disabled = false
            if (!r.ok) return said(r)
            selectedMemory = null
            if (ctx.setDirty) ctx.setDirty(false)
            toast(tt(`已归档 ${cur.title || cur.name}`, `Archived ${cur.title || cur.name}`))
            return ctx.reload()
        }
        const rest = e.target.closest('[data-mem-restore]')
        if (rest) {
            const cur = st.memFiles.find((f) => keyOf(f) === selectedMemory)
            if (!cur || cur.scope !== 'memory_archive') return
            rest.disabled = true
            const r = await post('/api/app/rules', { identity: ctx.id, ...st.scopeParams, scope: 'memory_archive', file: cur.name, action: 'restore' })
            rest.disabled = false
            if (!r.ok) return said(r)
            selectedMemory = `memory:${cur.name}`
            memoryFilter = 'all'
            if (ctx.setDirty) ctx.setDirty(false)
            toast(tt(`已恢复 ${cur.title || cur.name}`, `Restored ${cur.title || cur.name}`))
            return ctx.reload()
        }
        const del = e.target.closest('[data-mem-del]')
        if (del) {
            const cur = st.memFiles.find((f) => keyOf(f) === selectedMemory)
            if (!cur || (cur.scope !== 'memory' && cur.scope !== 'memory_archive')) return
            if (!(await confirm({ title: tt(`删除“${cur.title || cur.name}”？`, `Delete "${cur.title || cur.name}"?`), text: tt('此操作无法撤销。', 'This cannot be undone.'), yes: tt('删除', 'Delete'), danger: true }))) return
            del.disabled = true
            const r = await post('/api/app/rules', { identity: ctx.id, ...st.scopeParams, scope: cur.scope, file: cur.name, action: 'delete' })
            del.disabled = false
            if (!r.ok) return said(r)
            selectedMemory = null
            if (ctx.setDirty) ctx.setDirty(false)
            toast(tt(`已删除 ${cur.title || cur.name}`, `Deleted ${cur.title || cur.name}`))
            return ctx.reload()
        }
        const save = e.target.closest('[data-mem-save]')
        if (save) {
            const cur = st.memFiles.find((f) => keyOf(f) === selectedMemory)
            const ta = detailEl.querySelector('[data-mem-text]'), scSel = detailEl.querySelector('[data-mem-scope]')
            const visSel = detailEl.querySelector('[data-mem-vis]')
            if (!cur || !ta) return
            const nextScope = scSel ? scSel.value : undefined
            const nextVis = visSel ? visSel.value : undefined
            save.disabled = true
            const r = await post('/api/app/rules', {
                identity: ctx.id, ...st.scopeParams, scope: 'memory', file: cur.name, text: ta.value,
                ...(nextScope ? { mem_scope: nextScope, ...(nextScope === 'project' && st.placeId ? { place: st.placeId } : {}) } : {}),
                ...(nextVis ? { visibility: nextVis } : {}),
            })
            save.disabled = false
            if (!r.ok) return said(r)
            if (ctx.setDirty) ctx.setDirty(false)
            toast(tt(`已保存 ${cur.title || cur.name}`, `Saved ${cur.title || cur.name}`))
            return ctx.reload()
        }
    }
    drawList()
    drawDetail()
}

export function actions() {}
