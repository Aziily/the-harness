// Generic desktop app UI plugin host (`ui_plugin` / `ui_plugins` on package host modules).
// Loads ES modules declared in GET /api/app/settings (`ui_plugins`), caches the active plugin
// list in localStorage so startup plugins can run `initEarly` immediately after frame(),
// scopes every registration (palette commands, /slash commands, settings renderers, actions,
// escape/key guards) per plugin, and disposes cleanly when a package is disabled or removed.
//
// Zero top-level DOM side effects so Node headless tests can import cleanly.
import { get, post } from './api.js'
import { esc, language, tt } from './i18n.js'
import { off, on, toast, overlayHost, dialog, closeDialog, confirm, menu, closeMenu } from './ui.js'
import { icon } from './icons.js'

const STORAGE_KEY = 'harness.ui.plugins.v1'

let moduleLoader = (url) => import(url)
let currentApp = null
let activeEntries = new Set()
let lastIdentitySig = null
let syncQueue = Promise.resolve()
const loaded = new Map() // entry -> { package, entry, mod, host, regs, activated, disposed, promise }

function isSafeEntry(entry) {
    if (typeof entry !== 'string' || !entry.startsWith('/static/')) return false
    const parts = entry.split('/')
    return !parts.includes('..')
}

export function setModuleLoader(fn) {
    moduleLoader = typeof fn === 'function' ? fn : ((url) => import(url))
}

function readCache() {
    if (typeof localStorage === 'undefined') return []
    try {
        const raw = localStorage.getItem(STORAGE_KEY)
        const parsed = raw ? JSON.parse(raw) : []
        return Array.isArray(parsed)
            ? parsed.filter((r) => r && typeof r.package === 'string' && isSafeEntry(r.entry))
            : []
    } catch {
        return []
    }
}

function writeCache(list) {
    if (typeof localStorage === 'undefined') return
    try {
        const clean = (Array.isArray(list) ? list : [])
            .filter((r) => r && typeof r.package === 'string' && isSafeEntry(r.entry))
            .map((r) => ({ package: r.package, entry: r.entry }))
        localStorage.setItem(STORAGE_KEY, JSON.stringify(clean))
    } catch { /* ignore */ }
}

function makeRegs() {
    return {
        actions: [],
        palette: [],
        slash: [],
        settings: [],
        escape: [],
        keyBlocker: [],
        settingApplied: [],
        identityChanged: [],
    }
}

function clearRegs(regs) {
    for (const [name, fn] of regs.actions) off(name, fn)
    regs.actions.length = 0
    regs.palette.length = 0
    regs.slash.length = 0
    regs.settings.length = 0
    regs.escape.length = 0
    regs.keyBlocker.length = 0
    regs.settingApplied.length = 0
    regs.identityChanged.length = 0
}

function makeHost(record) {
    const regs = record.regs
    const host = {
        package: record.package,
        staticBase: `/static/${record.package}`,
        get app() { return currentApp },
        get,
        post,
        tt,
        esc,
        language,
        toast,
        overlayHost,
        dialog,
        closeDialog,
        confirm,
        menu,
        closeMenu,
        icon,
        async saveSetting(section, key, value) {
            if (currentApp && typeof currentApp.saveSetting === 'function') {
                return currentApp.saveSetting(section, key, value)
            }
            const spec = currentApp && currentApp.schema && currentApp.schema[section] && currentApp.schema[section][key]
            const isIdentity = spec && spec.scope === 'identity' && currentApp && currentApp.identity && currentApp.identity.id
            const r = isIdentity
                ? await post('/api/agent/settings', { identity: currentApp.identity.id, key: `${section}.${key}`, value })
                : await post('/api/app/settings', { [section]: { [key]: value } })
            if (r && r.ok) {
                if (isIdentity && currentApp && typeof currentApp.reloadIdentities === 'function') {
                    currentApp.reloadIdentities()
                } else if (!isIdentity && currentApp && typeof currentApp.applied === 'function') {
                    currentApp.applied(section, key, value)
                }
            }
            return r
        },
        reopenSettings(pageId) {
            if (currentApp && typeof currentApp.reopenSettings === 'function') {
                currentApp.reopenSettings(pageId)
            }
        },
        registerAction(name, fn) {
            if (record.disposed || !name || typeof fn !== 'function') return
            on(name, fn)
            regs.actions.push([name, fn])
        },
        registerPaletteCommands(fn) {
            if (!record.disposed && typeof fn === 'function') regs.palette.push(fn)
        },
        registerSlashHandler(name, fn) {
            if (record.disposed) return
            const clean = String(name || '').trim().replace(/^\/+/, '').toLowerCase()
            if (clean && typeof fn === 'function') regs.slash.push({ name: clean, run: fn, handlerOnly: true })
        },
        registerSlashCommand(specOrName, maybeFn) {
            if (record.disposed) return
            if (typeof specOrName === 'string' && typeof maybeFn === 'function') {
                host.registerSlashHandler(specOrName, maybeFn)
                return
            }
            if (specOrName && specOrName.name) regs.slash.push(specOrName)
        },
        registerSettingsRenderer(fn) {
            if (!record.disposed && typeof fn === 'function') regs.settings.push(fn)
        },
        registerEscape(fn) {
            if (!record.disposed && typeof fn === 'function') regs.escape.push(fn)
        },
        registerKeyBlocker(fn) {
            if (!record.disposed && typeof fn === 'function') regs.keyBlocker.push(fn)
        },
        onSettingsApplied(fn) {
            if (!record.disposed && typeof fn === 'function') regs.settingApplied.push(fn)
        },
        onIdentityChanged(fn) {
            if (!record.disposed && typeof fn === 'function') regs.identityChanged.push(fn)
        },
    }
    return host
}

function disposeRecord(record) {
    record.disposed = true
    clearRegs(record.regs)
    if (record.mod && typeof record.mod.dispose === 'function') {
        try { record.mod.dispose() } catch { /* ignore */ }
    }
    loaded.delete(record.entry)
}

function ensureRecord(item) {
    let record = loaded.get(item.entry)
    if (record) return record
    record = {
        package: item.package,
        entry: item.entry,
        mod: null,
        regs: makeRegs(),
        host: null,
        activated: false,
        disposed: false,
        promise: null,
    }
    record.host = makeHost(record)
    record.promise = Promise.resolve()
        .then(() => moduleLoader(item.entry))
        .then((mod) => {
            if (record.disposed) {
                if (mod && typeof mod.dispose === 'function') {
                    try { mod.dispose() } catch { /* ignore */ }
                }
                return null
            }
            record.mod = mod || null
            return record
        })
        .catch(() => {
            if (!record.disposed) loaded.delete(record.entry)
            return null
        })
    loaded.set(item.entry, record)
    return record
}

export function initEarly(app) {
    currentApp = app
    const cached = readCache()
    const tasks = []
    for (const item of cached) {
        activeEntries.add(item.entry)
        const record = ensureRecord(item)
        tasks.push(record.promise.then((rec) => {
            if (!rec || rec.disposed || !rec.mod || typeof rec.mod.initEarly !== 'function') return
            try { rec.mod.initEarly(rec.host) } catch { /* ignore */ }
        }))
    }
    return Promise.all(tasks)
}

async function syncNow(app) {
    currentApp = app
    if (lastIdentitySig === null && app && app.identity && app.identity.id) {
        lastIdentitySig = `${app.identity.id || ''}\0${app.identity.name || ''}`
    }
    const list = (Array.isArray(app && app.uiPlugins) ? app.uiPlugins : [])
        .filter((item) => item && typeof item.package === 'string' && isSafeEntry(item.entry))
    writeCache(list)

    const nextEntries = new Set(list.map((item) => item.entry))
    activeEntries = nextEntries

    for (const [entry, record] of [...loaded.entries()]) {
        if (!nextEntries.has(entry)) disposeRecord(record)
    }

    const tasks = list.map(async (item) => {
        const record = ensureRecord(item)
        const rec = await record.promise
        if (!rec || rec.disposed || !activeEntries.has(rec.entry) || !rec.mod) return
        if (!rec.activated) {
            rec.activated = true
            if (typeof rec.mod.activate === 'function') {
                try { await rec.mod.activate(rec.host) } catch { /* ignore */ }
            }
            if (rec.disposed) clearRegs(rec.regs)
        } else if (typeof rec.mod.sync === 'function') {
            try { await rec.mod.sync(rec.host) } catch { /* ignore */ }
            if (rec.disposed) clearRegs(rec.regs)
        }
    })
    await Promise.all(tasks)
}

export function sync(app) {
    const run = () => syncNow(app)
    const next = syncQueue.then(run, run)
    syncQueue = next.catch(() => {})
    return next
}

export function paletteCommands() {
    const out = []
    for (const record of loaded.values()) {
        if (record.disposed) continue
        for (const fn of record.regs.palette) {
            try {
                const items = fn()
                if (Array.isArray(items)) out.push(...items)
            } catch { /* ignore */ }
        }
    }
    return out
}

export function slashCatalog(app = currentApp) {
    const out = []
    const seen = new Set()
    const pushItem = (spec) => {
        const name = String((spec && spec.name) || '').trim().replace(/^\/+/, '').toLowerCase()
        if (!name || seen.has(name)) return
        seen.add(name)
        out.push({
            name,
            aliases: Array.isArray(spec.aliases) ? spec.aliases : [],
            kind: 'action',
            group: spec.group || 'action',
            icon: spec.icon || 'command',
            title_zh: spec.title_zh || spec.title_en || name,
            title_en: spec.title_en || spec.title_zh || name,
            description_zh: spec.description_zh || spec.description_en || '',
            description_en: spec.description_en || spec.description_zh || '',
            arg_hint_zh: spec.arg_hint_zh || spec.arg_hint_en || '',
            arg_hint_en: spec.arg_hint_en || spec.arg_hint_zh || '',
            needs_arg: Boolean(spec.needs_arg),
            keywords: spec.keywords || name,
        })
    }
    const backend = (app && Array.isArray(app.chatCommands)) ? app.chatCommands : []
    for (const spec of backend) pushItem(spec)
    for (const record of loaded.values()) {
        if (record.disposed) continue
        for (const spec of record.regs.slash) {
            if (spec.handlerOnly) continue
            pushItem(spec)
        }
    }
    return out
}

function resolveCanonicalSlash(cmd) {
    const backend = (currentApp && Array.isArray(currentApp.chatCommands)) ? currentApp.chatCommands : []
    for (const item of backend) {
        const cname = String((item && item.name) || '').trim().replace(/^\/+/, '').toLowerCase()
        const aliases = Array.isArray(item && item.aliases) ? item.aliases.map((a) => String(a).toLowerCase()) : []
        if (cname === cmd || aliases.includes(cmd)) return cname
    }
    return cmd
}

export async function runSlash(name, arg = '') {
    const raw = String(name || '').trim().replace(/^\/+/, '').toLowerCase()
    if (!raw) return false
    const canonical = resolveCanonicalSlash(raw)
    for (const record of loaded.values()) {
        if (record.disposed) continue
        for (const spec of record.regs.slash) {
            const specName = String(spec.name || '').trim().replace(/^\/+/, '').toLowerCase()
            const aliases = Array.isArray(spec.aliases) ? spec.aliases.map((a) => String(a).toLowerCase()) : []
            if (specName === raw || specName === canonical || aliases.includes(raw) || aliases.includes(canonical)) {
                if (typeof spec.run === 'function') {
                    const handled = await spec.run(arg, currentApp)
                    return handled !== false
                }
                return true
            }
        }
    }
    return false
}

export function renderSettings(pageId, ctx) {
    let html = ''
    for (const record of loaded.values()) {
        if (record.disposed) continue
        for (const fn of record.regs.settings) {
            try {
                const chunk = fn(pageId, ctx)
                if (typeof chunk === 'string' && chunk) html += chunk
            } catch { /* ignore */ }
        }
    }
    return html
}

export function handleEscape() {
    for (const record of loaded.values()) {
        if (record.disposed) continue
        for (const fn of record.regs.escape) {
            try {
                if (fn()) return true
            } catch { /* ignore */ }
        }
    }
    return false
}

export function isBlockingKeys() {
    for (const record of loaded.values()) {
        if (record.disposed) continue
        for (const fn of record.regs.keyBlocker) {
            try {
                if (fn()) return true
            } catch { /* ignore */ }
        }
    }
    return false
}

export function notifySettingApplied(section, key, value) {
    for (const record of loaded.values()) {
        if (record.disposed) continue
        for (const fn of record.regs.settingApplied) {
            try { fn(section, key, value) } catch { /* ignore */ }
        }
    }
}

export function notifyIdentityChanged(identity) {
    const sig = identity ? `${identity.id || ''}\0${identity.name || ''}` : ''
    if (sig && sig === lastIdentitySig) return
    lastIdentitySig = sig
    for (const record of loaded.values()) {
        if (record.disposed) continue
        for (const fn of record.regs.identityChanged) {
            try { fn(identity) } catch { /* ignore */ }
        }
    }
}

export function resetForTests() {
    for (const record of [...loaded.values()]) disposeRecord(record)
    activeEntries = new Set()
    lastIdentitySig = null
    syncQueue = Promise.resolve()
    currentApp = null
    moduleLoader = (url) => import(url)
}
