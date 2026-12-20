// Settings shell (SSOT aligned with src/harness/settings.py CATALOG_PAGES):
//   - Two explicit scopes in the left rail: Global (this computer) and Identity (selected agent).
//   - Top search bar filters all shown settings live and renders interactive rows inline.
//   - Compact searchable Identity Switcher (sorted: current -> recently active -> name) with
//     quick "New identity…" action replaces the old flat alphabetical button strip.
//   - Legacy section aliases (permissions, computer, packages, connectors, personalization, data)
//     resolve cleanly so every in-app entry point keeps working.
import { esc, tt, language, sectionName, GLOBAL_SECTIONS, IDENTITY_SECTIONS } from './i18n.js'
import { get as fetchJson, post, failed } from './api.js'
import { $, $$, on, loading, problem, dialogOpen, menu, menuOpen, empty, confirm } from './ui.js'
import { icon } from './icons.js'
import { renderAvatarHtml } from './avatars.js'
import { settingRow, wireSettings } from './fields.js'
import { rulesDialog } from './rules.js'
import { prefs } from './prefs.js'
import { resolveSection, isIdentityPage, sortIdentities, searchSettings, identitySubtitle } from './settings_logic.js'
import { openOptimizeModal, syncOptimizeSlot } from './optimize.js'
import * as plugins from './plugins.js'
import * as general from './pages/general.js'
import * as model from './pages/model.js'
import * as safety from './pages/safety.js'
import * as rules from './pages/rules.js'
import * as skills from './pages/skills.js'
import * as connectors from './pages/connectors.js'
import * as packages from './pages/packages.js'
import * as about from './pages/about.js'
import * as profile from './pages/profile.js'
import * as access from './pages/access.js'
import * as learned from './pages/learned.js'
import * as channels from './pages/channels.js'
import * as budget from './pages/budget.js'
import * as usage from './pages/usage.js'

const PAGES = {
    general, model, safety, rules, skills, mcp: connectors, packages, about,
    profile, access, learned, channels, budget, usage,
}

// What the pages read, by request; kept while the window is open.
const seen = new Map()
let fresh = new Set()
let changed = null
function read(path, params) {
    const key = path + JSON.stringify(params || {})
    if (seen.has(key) && fresh.has(key)) return Promise.resolve(seen.get(key))
    fresh.add(key)
    const reading = fetchJson(path, params).then((value) => {
        const before = seen.get(key)
        if (value === null && before !== undefined && before !== null) return before
        seen.set(key, value)
        if (before !== undefined && JSON.stringify(before) !== JSON.stringify(value) && changed) changed()
        return value
    })
    return seen.has(key) ? Promise.resolve(seen.get(key)) : reading
}

let core = { values: {}, schema: {} }
let own = null
let target = null
let ctx = null
let navSearch = ''
let editorDirty = false

export function setSettingsDirty(v) {
    editorDirty = !!v
}

export async function guardSettingsUnsaved() {
    if (!editorDirty) return true
    const leave = await confirm({
        title: tt('放弃未保存的修改？', 'Discard unsaved changes?'),
        text: tt('当前文件有尚未保存的编辑，切换后修改将会丢失。', 'Your edits in the current file have not been saved yet.'),
        yes: tt('放弃修改', 'Discard'),
        danger: true,
    })
    if (leave) editorDirty = false
    return leave
}

function mergePageTail(id, c, html) {
    let extra = ''
    if (!/^\s*<div\b[^>]*\bst-problem\b/.test(html || '')) {
        extra += plugins.renderSettings(id, c)
        extra += renderUnclaimedPackageSettings(id, c)
    }
    const adv = c.advanced.length
        ? `<details class="adv"${prefs.get(`settings.advanced.${id}`, false) ? ' open' : ''}><summary>${tt('高级', 'Advanced')}<small>${tt(`${c.advanced.length} 项`, `${c.advanced.length} setting${c.advanced.length === 1 ? '' : 's'}`)}</small></summary>${c.advanced.join('')}</details>`
        : ''
    const tail = extra + adv
    if ((html || '').includes('<div data-adv-slot></div>')) {
        return html.replace('<div data-adv-slot></div>', tail)
    }
    return (html || '') + tail
}

const PLACE = {
    type: 'choice',
    scope: 'identity',
    choices: [
        { value: 'off', en: 'Not on its own', zh: '不主动' },
        { value: 'learn', en: 'Learning only', zh: '只学习' },
        { value: 'do', en: 'Learning and doing', zh: '学习也做事' },
    ],
}

function activeIdentity(app) {
    return app.identities.find((i) => i.id === (target || app.identity.id))
        || { id: app.identity.id, name: app.identity.name }
}

function context(app, id) {
    const who = activeIdentity(app)
    const split = (name) => { const at = name.indexOf('.'); return [name.slice(0, at), name.slice(at + 1)] }
    const spec = (name) => {
        const [section, key] = split(name)
        if (section === 'spaces') return PLACE
        return (own && own.schema && own.schema[name]) || (core.schema[section] || {})[key] || {}
    }
    const mine = (name) => spec(name).scope === 'identity'
    const seenKeys = new Set()
    const value = (name) => {
        seenKeys.add(name)
        const [section, key] = split(name)
        if (section === 'spaces') return ((own || {}).spaces || {})[key.replace(/\.proactive$/, '')]
        if (mine(name) && own && own.values && name in own.values) return own.values[name]
        const v = (core.values[section] || {})[key]
        return v !== undefined ? v : spec(name).default
    }
    const c = {
        app, section: id, id: who.id, name: who.name || who.id, many: app.identities.length > 1, pane: $('.pg-settings .pane'),
        get: read, spec, value, core: () => core, own: () => own,
        seen: seenKeys,
        claim(name) { seenKeys.add(name) },
        setting(name, options = {}) {
            seenKeys.add(name)
            const s = spec(name)
            if (s.shown === false) return ''
            if (Array.isArray(s.surfaces) && s.surfaces.length && !s.surfaces.includes('app')) return ''
            const html = settingRow({ name, spec: s, value: value(name), ...options, tag: options.tag ?? '' })
            if (!s.advanced || options.inline) return html
            c.advanced.push(html)
            return ''
        },
        group(title, names) {
            const rows = names.map((name) => c.setting(name)).join('')
            return rows ? `<div class="lg">${esc(title)}</div>${rows}` : ''
        },
        advanced: [],
        setDirty: setSettingsDirty,
        guardUnsaved: guardSettingsUnsaved,
        invalidateCache(prefix = '') {
            for (const key of [...seen.keys()]) {
                if (!prefix || key.startsWith(prefix)) {
                    seen.delete(key)
                    fresh.delete(key)
                }
            }
        },
        async save(name, v, extra = null) {
            const [section, key] = split(name)
            const r = mine(name)
                ? await post('/api/agent/settings', { identity: who.id, key: name, value: v, ...(extra && typeof extra === 'object' ? extra : {}) })
                : await post('/api/app/settings', { [section]: { [key]: v } })
            if (!r.ok) return r
            if (mine(name)) {
                if (r.data && r.data.values) { own = r.data; seen.set('/api/agent/settings' + JSON.stringify({ identity: who.id }), own) }
                if (name === 'agent.workspace_path' || name === 'agent.workspace_quota_mb') {
                    c.invalidateCache('/api/app/about')
                    app.kick?.()
                }
                if ((name === 'agent.model' || name === 'agent.reasoning_effort' || name === 'agent.model_options') && app.reloadIdentities) app.reloadIdentities()
                if (isIdentityPage(id) && !dialogOpen()) syncOptimizeSlot(c)
            } else {
                if (r.data && r.data.values) { core = { ...core, values: r.data.values }; seen.set('/api/app/settings{}', core) }
                if (app.applied) app.applied(section, key, v)
            }
            return r
        },
        async refreshBackgroundPane() {
            const pane = $('.pg-settings .pane')
            const page = PAGES[id]
            if (!pane || !page || app.section !== id) return
            const nextCtx = context(app, id)
            ctx = nextCtx
            let html
            try {
                html = mergePageTail(id, nextCtx, await page.draw(nextCtx))
            } catch {
                return
            }
            if (app.section !== id || nextCtx.id !== activeIdentity(app).id) return
            const top = pane.scrollTop
            const headEl = pane.querySelector(':scope > .lt')
            if (headEl) {
                while (headEl.nextSibling) headEl.nextSibling.remove()
                headEl.insertAdjacentHTML('afterend', html)
            } else {
                pane.innerHTML = html
            }
            pane.scrollTop = top
            wireSettings(pane, (name, v) => nextCtx.save(name, v), (name, told) => rulesDialog(nextCtx, name, told))
            const more = pane.querySelector('details.adv')
            if (more) more.ontoggle = () => prefs.set(`settings.advanced.${id}`, more.open)
            if (page.wire && !pane.querySelector(':scope > .st-problem')) page.wire(nextCtx, pane)
        },
        reload() { seen.clear(); return open(app, id) },
    }
    return c
}

function openIdentityPicker(app, anchor) {
    const who = activeIdentity(app)
    const rows = sortIdentities(app.identities, app.identity.id)
    const lang = language()
    menu(anchor, [
        { head: tt('Ghost Bot', 'Ghost Bots') },
        ...rows.map((i) => ({
            label: i.name || i.id,
            avatarHtml: renderAvatarHtml(i, { size: 22 }),
            right: i.moved ? tt('已停用', 'Retired') : (i.id === app.identity.id ? tt('当前', 'Active') : ''),
            sub: identitySubtitle(i, { lang }),
            checked: i.id === who.id,
            run: async () => {
                if (!(await guardSettingsUnsaved())) return
                target = i.id === app.identity.id ? null : i.id
                const nextPage = isIdentityPage(app.section) ? app.section : 'profile'
                open(app, nextPage)
            },
        })),
    ], {
        side: 'bottom',
        align: 'start',
        label: tt('切换 Ghost Bot', 'Switch Ghost Bot'),
        filter: rows.length > 4 ? tt('搜索 Ghost Bot…', 'Search Ghost Bots…') : '',
        footer: [
            { label: tt('新建 Ghost Bot…', 'New Ghost Bot…'), icon: 'plus', run: () => { if (app.newIdentity) app.newIdentity() } },
        ],
    })
}

export function renderNav(app, id) {
    const who = activeIdentity(app)
    const navBtn = ([sid, zh, en]) => `<button type="button" data-act="settings" data-arg="${sid}" class="${sid === id && !navSearch ? 'on' : ''}"${sid === id && !navSearch ? ' aria-current="page"' : ''}>${tt(zh, en)}</button>`
    const switcher = `<div class="id-pick-wrap">`
        + `<button type="button" class="id-pick" data-act="settings-picker" aria-haspopup="menu" aria-expanded="false">`
        + `<span class="id-av">${renderAvatarHtml(who, { size: 20 })}</span>`
        + `<span class="id-pick-name">${esc(who.name || who.id)}</span>`
        + `<span class="id-pick-chev">${icon('down', 12)}</span>`
        + `</button>`
        + `</div>`
    return `<div class="nt">${tt('设置', 'Settings')}</div>`
        + `<div class="nav-search"><input type="search" data-settings-search value="${esc(navSearch)}" placeholder="${tt('搜索设置…', 'Search settings…')}" aria-label="${tt('搜索设置', 'Search settings')}"></div>`
        + `<div class="nav-scroll">`
        + `<div class="nav-grp">${tt('本机', 'Global')}</div>`
        + GLOBAL_SECTIONS.filter(([sid]) => PAGES[sid]).map(navBtn).join('')
        + `<div class="nav-grp nav-grp-id"><span>Ghost Bot</span><button type="button" class="nav-add" data-act="settings-new-identity" title="${tt('新建 Ghost Bot', 'New Ghost Bot')}">${icon('plus', 13)}</button></div>`
        + switcher
        + IDENTITY_SECTIONS.filter(([sid]) => PAGES[sid]).map(navBtn).join('')
        + `</div>`
        + `<div class="nf"><button type="button" class="back" data-act="settings-close" data-tip="${tt('返回对话', 'Back to chat')}" data-keys="Esc">${icon('left', 15)}<span>${tt('返回', 'Back')}</span></button></div>`
}

function renderSearchPane(c, query) {
    const hits = searchSettings(core.schema, own && own.schema, query, language())
    const head = `<div class="lt"><h2>${tt('搜索结果', 'Search results')}</h2><span class="fv">${tt(`${hits.length} 项`, `${hits.length} match${hits.length === 1 ? '' : 'es'}`)}</span></div>`
    if (!hits.length) return head + empty(tt(`没有找到与“${query}”相关的设置`, `No settings match "${query}"`))
    const groups = new Map()
    for (const h of hits) {
        if (!groups.has(h.page)) groups.set(h.page, [])
        groups.get(h.page).push(h)
    }
    let body = ''
    for (const [pageId, items] of groups) {
        const scopeTag = isIdentityPage(pageId) ? ` · ${esc(c.name)}` : ''
        body += `<div class="lg"><span>${esc(sectionName(pageId))}${scopeTag}</span><button type="button" class="lb" data-act="settings-jump" data-arg="${esc(pageId)}">${tt('打开页面', 'Open page')}</button></div>`
        body += items.map((h) => c.setting(h.name, { inline: true })).join('')
    }
    return head + body
}

function wireNav(app) {
    const nav = $('.pg-settings nav')
    if (!nav) return
    const q = nav.querySelector('[data-settings-search]')
    if (q) {
        q.oninput = () => {
            navSearch = q.value
            const pos = q.selectionStart
            renderCurrentSearch(app)
            const cur = $('.pg-settings [data-settings-search]')
            if (cur && cur !== document.activeElement) { cur.focus(); try { cur.setSelectionRange(pos, pos) } catch {} }
        }
        q.onkeydown = (e) => {
            if (e.key === 'Escape' && navSearch) {
                e.preventDefault(); e.stopPropagation()
                navSearch = ''
                q.value = ''
                open(app, app.section || 'general')
            }
        }
    }
}

function renderCurrentSearch(app) {
    const pane = $('.pg-settings .pane')
    if (!pane || !ctx) return
    const q = navSearch.trim()
    if (!q) { open(app, app.section || 'general'); return }
    pane.classList.remove('is-split')
    pane.innerHTML = renderSearchPane(ctx, q)
    wireSettings(pane, (name, v) => ctx.save(name, v), (name, told) => rulesDialog(ctx, name, told))
}

export function renderUnclaimedPackageSettings(pageId, c, schemaOverride = null, ownSchemaOverride = null) {
    const schema = schemaOverride || (core && core.schema) || {}
    const ownSchema = ownSchemaOverride || (own && own.schema) || {}
    const lang = language()
    const bySection = new Map()
    const titleBySection = new Map()
    const collect = (section, key, spec) => {
        if (!spec || spec.shown === false || spec.page !== pageId) return
        if (Array.isArray(spec.surfaces) && spec.surfaces.length && !spec.surfaces.includes('app')) return
        const full = `${section}.${key}`
        if (c.seen.has(full)) return
        if (!bySection.has(section)) bySection.set(section, [])
        if (!bySection.get(section).includes(full)) bySection.get(section).push(full)
        if (!titleBySection.has(section) && spec.section_title) titleBySection.set(section, spec.section_title)
    }
    for (const [section, keys] of Object.entries(schema)) {
        if (!keys || typeof keys !== 'object') continue
        for (const [key, spec] of Object.entries(keys)) collect(section, key, spec)
    }
    for (const [full, spec] of Object.entries(ownSchema)) {
        const dot = full.indexOf('.')
        if (dot <= 0) continue
        const section = full.slice(0, dot)
        if (section === 'spaces') continue
        collect(section, full.slice(dot + 1), spec)
    }
    let out = ''
    for (const [section, names] of bySection) {
        if (!names.length) continue
        const secTitle = titleBySection.get(section)
        const fallback = section.replace(/[_-]+/g, ' ').replace(/^\w/, (ch) => ch.toUpperCase())
        const heading = secTitle ? ((lang === 'zh' ? secTitle.zh || secTitle.en : secTitle.en || secTitle.zh) || fallback) : fallback
        out += c.group(heading, names)
    }
    return out
}

export async function open(app, rawId, again = false, opts = null) {
    const id = resolveSection(rawId)
    if (!again && editorDirty && !(await guardSettingsUnsaved())) return
    if (target && !app.identities.some((i) => i.id === target)) target = null
    app.section = id
    const s = $('.pg-settings')
    const inNav = !s.classList.contains('open') || (s.querySelector('nav').contains(document.activeElement) && !document.activeElement.matches('input'))
    const nav = s.querySelector('nav')
    const searchFocused = document.activeElement && document.activeElement.matches('[data-settings-search]')
    if (!searchFocused) {
        nav.innerHTML = renderNav(app, id)
        wireNav(app)
    }

    const entry = $('.pg-foot .set'), side = $('.pg-side')
    if (entry && side && entry.getClientRects().length && !s.classList.contains('open')) {
        const sidePadBottom = parseFloat(getComputedStyle(side).paddingBottom) || 10
        const rise = Math.max(0, Math.round(side.getBoundingClientRect().bottom - sidePadBottom - entry.getBoundingClientRect().bottom))
        s.style.setProperty('--back-rise', `${rise}px`)
    }

    const pane = s.querySelector('.pane')
    const page = PAGES[id]
    if (page && page.onOpen && opts) page.onOpen(opts)
    pane.classList.toggle('is-split', Boolean(page && page.split && !navSearch.trim()))
    const who = activeIdentity(app)
    const scopePill = page.identity
        ? `<button type="button" class="id-pill" data-act="settings-picker"><span class="id-av">${renderAvatarHtml(who, { size: 18 })}</span><span class="id-pill-name">${esc(who.name || who.id)}</span>${icon('down', 11)}</button>`
        : ''
    const optSlot = page.identity ? `<span class="lt-opt" data-opt-slot></span>` : ''
    const head = () => `<div class="lt"><h2>${esc(sectionName(id))}</h2>${scopePill}${optSlot}</div>`
    const markKey = `${id}/${who.id}`
    if (!s.classList.contains('open') || pane.dataset.page !== markKey) {
        if (!navSearch.trim()) { pane.innerHTML = head() + loading(); pane.scrollTop = 0 }
    }
    pane.dataset.page = markKey
    s.classList.add('open')
    const activeBtn = s.querySelector('nav button.on')
    if (activeBtn && typeof activeBtn.scrollIntoView === 'function') {
        activeBtn.scrollIntoView({ block: 'nearest', inline: 'nearest' })
    }
    if (inNav && !again && activeBtn) {
        activeBtn.focus({ preventScroll: true })
    }

    if (!again) fresh = new Set()
    changed = again ? null : () => { if (app.section === id && !editorDirty && !pane.contains(document.activeElement) && !dialogOpen() && !menuOpen() && !navSearch.trim()) open(app, id, true) }
    const [settings, mine] = await Promise.all([read('/api/app/settings'), read('/api/agent/settings', { identity: who.id })])
    if (app.section !== id || pane.dataset.page !== markKey) return
    core = settings || { values: {}, schema: {} }
    own = mine
    ctx = context(app, id)

    if (navSearch.trim()) {
        renderCurrentSearch(app)
        return
    }

    let html
    if (!Object.keys(core.schema || {}).length) {
        seen.delete('/api/app/settings{}')
        html = problem(failed.get('/api/app/settings') || {}, { title: tt('无法加载设置', 'Failed to load settings'), retry: 'settings' })
    } else {
        try {
            html = mergePageTail(id, ctx, await page.draw(ctx))
        } catch (error) {
            console.error(error)
            html = problem({ error: String((error && error.message) || error) }, { title: tt('页面渲染失败', 'Failed to render page'), retry: 'settings' })
        }
    }
    if (app.section !== id || pane.dataset.page !== markKey) return
    const at = pane.contains(document.activeElement) ? document.activeElement : null
    const sign = at ? [at.dataset.act, at.dataset.arg, (at.closest('[data-name]') || {}).dataset?.name, at.id] : null
    const top = pane.scrollTop
    pane.classList.toggle('is-split', Boolean(page && page.split && !/^\s*<div\b[^>]*\bst-problem\b/.test(html || '')))
    pane.innerHTML = head() + html
    pane.scrollTop = top
    wireSettings(pane, (name, v) => ctx.save(name, v), (name, told) => rulesDialog(ctx, name, told))
    const more = pane.querySelector('details.adv')
    if (more) more.ontoggle = () => prefs.set(`settings.advanced.${id}`, more.open)
    if (page.wire && !pane.querySelector(':scope > .st-problem')) page.wire(ctx, pane)
    if (page.identity && !pane.querySelector(':scope > .st-problem')) syncOptimizeSlot(ctx)
    if (sign) {
        const back = $$('[data-act], .sr[data-name] .ctl > *, [id]', pane).find((n) => (sign[0] && n.dataset.act === sign[0] && n.dataset.arg === sign[1])
            || (sign[2] && n.closest('[data-name]') && n.closest('[data-name]').dataset.name === sign[2]) || (sign[3] && n.id === sign[3]))
        if (back) back.focus({ preventScroll: true })
    }
}

export function closeSettings(app, { force = false } = {}) {
    if (!force && editorDirty) {
        guardSettingsUnsaved().then((ok) => { if (ok) closeSettings(app, { force: true }) })
        return false
    }
    editorDirty = false
    const s = $('.pg-settings'), was = s.classList.contains('open')
    navSearch = ''
    app.section = null; s.classList.remove('open')
    if (was && (s.contains(document.activeElement) || document.activeElement === document.body)) {
        const back = $('.pg-foot .set')
        if (back) back.focus()
    }
    return true
}

export function syncIdentityChrome(app) {
    const s = $('.pg-settings')
    if (!s || !s.classList.contains('open')) return
    const who = activeIdentity(app)
    const label = who.name || who.id
    const pickAv = s.querySelector('nav .id-pick .id-av')
    if (pickAv) pickAv.innerHTML = renderAvatarHtml(who, { size: 20 })
    const pickName = s.querySelector('nav .id-pick .id-pick-name')
    if (pickName) pickName.textContent = label
    const pillAv = s.querySelector('.pane .id-pill .id-av')
    if (pillAv) pillAv.innerHTML = renderAvatarHtml(who, { size: 18 })
    const pillName = s.querySelector('.pane .id-pill .id-pill-name')
    if (pillName) pillName.textContent = label
}

export async function openFor(app, rawId, identityId, opts = null) {
    if (editorDirty && !(await guardSettingsUnsaved())) return
    target = identityId && identityId !== app.identity.id ? identityId : null
    seen.clear()
    return open(app, rawId, false, opts)
}

export function invalidateCache() { seen.clear(); fresh = new Set() }
export function follow() { target = null; invalidateCache() }
export const current = () => ctx

export function actions(app) {
    on('settings', (n) => {
        navSearch = ''
        return open(app, n.dataset.arg || app.section || 'general')
    })
    on('settings-jump', (n) => {
        navSearch = ''
        return open(app, n.dataset.arg || 'general')
    })
    on('settings-close', () => closeSettings(app))
    on('settings-picker', (n) => openIdentityPicker(app, n))
    on('settings-target', async (n) => {
        if (!(await guardSettingsUnsaved())) return
        target = n.dataset.arg === app.identity.id ? null : n.dataset.arg
        const nextPage = isIdentityPage(app.section) ? app.section : 'profile'
        return open(app, nextPage)
    })
    on('settings-new-identity', () => {
        if (app.newIdentity) app.newIdentity()
    })
    on('settings-optimize', () => {
        if (ctx) return openOptimizeModal(ctx)
    })
    for (const page of Object.values(PAGES)) if (page.actions) page.actions(app)
}
