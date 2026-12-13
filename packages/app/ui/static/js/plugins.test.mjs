// Contract tests for generic desktop UI plugin loader (plugins.js) and settings SSOT parity.
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const uiRoot = path.resolve(__dirname, '..')
const read = (rel) => fs.readFileSync(path.join(uiRoot, rel), 'utf8')

if (!globalThis.location) globalThis.location = { search: '', origin: 'http://localhost' }
if (!globalThis.document) globalThis.document = { documentElement: { lang: 'en' } }
if (!globalThis.navigator) Object.defineProperty(globalThis, 'navigator', { value: { language: 'en' }, configurable: true })

const plugins = await import('./plugins.js')
const settings = await import('./settings.js')
const { searchSettings } = await import('./settings_logic.js')

function withStorage() {
    const store = new Map()
    const prev = globalThis.localStorage
    globalThis.localStorage = {
        getItem: (k) => (store.has(k) ? store.get(k) : null),
        setItem: (k, v) => { store.set(k, String(v)) },
        removeItem: (k) => { store.delete(k) },
    }
    return {
        store,
        restore() {
            plugins.resetForTests()
            if (prev === undefined) delete globalThis.localStorage
            else globalThis.localStorage = prev
        },
    }
}

test('core desktop UI files stay completely generic and wire SSOT cache invalidation and surfaces filtering', () => {
    const hostFiles = ['index.html', 'js/plugins.js', 'js/ui.js', 'js/app.js', 'js/composer.js', 'js/settings.js', 'js/pages/general.js']
    for (const rel of hostFiles) {
        const src = read(rel)
        assert.doesNotMatch(src, /hb-boot-overlay|boot_animation|boot_sound|boot-preview|\/static\/app\/boot\.css/, `${rel} must remain generic`)
    }
    assert.match(read('js/ui.js'), /\[data-modal-overlay\]/)
    assert.match(read('js/pages/packages.js'), /reloadSettings/)
    const appJs = read('js/app.js')
    assert.match(appJs, /settings\.invalidateCache\(\)/)
    assert.match(appJs, /composer\.invalidateSlashCommands\(\)/)
    assert.match(appJs, /app\.chatCommands = /)
    assert.ok(
        appJs.indexOf("if (section === 'general' && key === 'language') setLanguage(value)") < appJs.indexOf('plugins.notifySettingApplied(section, key, value)'),
        'setLanguage must apply before notifying plugins',
    )
    assert.match(read('js/customizations.js'), /s\.surfaces\.includes\('app'\)/)
    const settingsJs = read('js/settings.js')
    assert.doesNotMatch(settingsJs, /declared_page/, 'settings.js must route solely on canonical spec.page SSOT')
    assert.match(settingsJs, /st-problem/, 'settings.js must not append unclaimed settings under a full-page problem state')
    const composerJs = read('js/composer.js')
    assert.match(composerJs, /for \(const spec of plugins\.slashCatalog\(app\)\)/, 'composer.js must merge client-only plugin slash commands into slashCommands')
})

test('plugins.js supports initEarly from cache, SSOT registerSlashHandler + chatCommands alias resolution, overlayHost, scope-aware saveSetting, and clean disposal', async () => {
    const env = withStorage()
    try {
        const events = []
        let blocking = false
        let capturedHost = null
        const demoMod = {
            initEarly(host) {
                events.push(['initEarly', host.package, host.staticBase])
            },
            async activate(host) {
                capturedHost = host
                events.push(['activate', host.package])
                host.registerPaletteCommands(() => [{ title: 'Demo action', run: () => {} }])
                // SSOT: bind only the handler name; aliases & bilingual metadata come from app.chatCommands
                host.registerSlashHandler('demo', async (arg) => {
                    events.push(['slash', arg])
                    return true
                })
                host.registerSettingsRenderer((pageId, ctx) => {
                    if (pageId !== 'general') return ''
                    ctx.claim('demo.flag')
                    return '<div class="demo-row">ok</div>'
                })
                host.registerEscape(() => {
                    if (!blocking) return false
                    blocking = false
                    events.push(['escape'])
                    return true
                })
                host.registerKeyBlocker(() => blocking)
                host.onSettingsApplied((s, k, v) => events.push(['applied', s, k, v]))
                host.onIdentityChanged((id) => events.push(['identity', id && id.id, id && id.name]))
            },
            async sync(host) {
                events.push(['sync', host.package])
            },
            dispose() {
                events.push(['dispose'])
            },
        }

        plugins.setModuleLoader(async (url) => {
            assert.equal(url, '/static/demo-pkg/plugin.mjs')
            return demoMod
        })

        // Pre-seed cache to verify cold-start initEarly runs before sync()
        globalThis.localStorage.setItem('harness.ui.plugins.v1', JSON.stringify([
            { package: 'demo-pkg', entry: '/static/demo-pkg/plugin.mjs' },
        ]))
        const app = {
            values: {},
            schema: {
                demo: {
                    flag: { scope: 'global', type: 'bool' },
                    persona_pref: { scope: 'identity', type: 'text' },
                },
            },
            uiPlugins: [{ package: 'demo-pkg', entry: '/static/demo-pkg/plugin.mjs' }],
            chatCommands: [
                {
                    package: 'demo-pkg',
                    name: 'demo',
                    aliases: ['dm'],
                    description_en: 'Run demo',
                    description_zh: '运行示例',
                },
            ],
            identity: { id: 'g1', name: 'Ghost' },
            async saveSetting(section, key, value) {
                events.push(['saveSetting', section, key, value])
                return { ok: true }
            },
        }

        await plugins.initEarly(app)
        assert.deepEqual(events, [['initEarly', 'demo-pkg', '/static/demo-pkg']])

        await plugins.sync(app)
        assert.deepEqual(events[1], ['activate', 'demo-pkg'])

        // Shared Top-Layer and UI primitives are exposed on host
        assert.equal(typeof capturedHost.overlayHost, 'function')
        assert.equal(typeof capturedHost.dialog, 'function')
        assert.equal(typeof capturedHost.confirm, 'function')
        assert.equal(typeof capturedHost.menu, 'function')
        assert.equal(typeof capturedHost.icon, 'function')

        // saveSetting delegates cleanly to app.saveSetting
        await capturedHost.saveSetting('demo', 'persona_pref', 'calm')
        assert.deepEqual(events.at(-1), ['saveSetting', 'demo', 'persona_pref', 'calm'])

        // Subsequent sync invokes mod.sync (never double-activates)
        await plugins.sync(app)
        assert.deepEqual(events.at(-1), ['sync', 'demo-pkg'])

        // Palette, SSOT slashCatalog + alias resolution from app.chatCommands, settings renderer, escape, key blocker
        assert.equal(plugins.paletteCommands().length, 1)
        const cat = plugins.slashCatalog(app)
        assert.equal(cat.length, 1)
        assert.equal(cat[0].name, 'demo')
        assert.deepEqual(cat[0].aliases, ['dm'])
        assert.equal(await plugins.runSlash('dm', 'hello'), true)
        assert.deepEqual(events.at(-1), ['slash', 'hello'])

        const claimed = new Set()
        const html = plugins.renderSettings('general', { claim: (n) => claimed.add(n) })
        assert.equal(html, '<div class="demo-row">ok</div>')
        assert.equal(claimed.has('demo.flag'), true)
        assert.equal(plugins.renderSettings('safety', { claim: () => {} }), '')

        assert.equal(plugins.isBlockingKeys(), false)
        assert.equal(plugins.handleEscape(), false)
        blocking = true
        assert.equal(plugins.isBlockingKeys(), true)
        assert.equal(plugins.handleEscape(), true)
        assert.equal(plugins.isBlockingKeys(), false)

        plugins.notifySettingApplied('demo', 'flag', true)
        plugins.notifyIdentityChanged({ id: 'g2', name: 'Nova' })
        // Duplicate notification with identical (id, name) is deduplicated
        plugins.notifyIdentityChanged({ id: 'g2', name: 'Nova' })
        assert.ok(events.some((e) => e[0] === 'applied' && e[1] === 'demo' && e[2] === 'flag' && e[3] === true))
        assert.equal(events.filter((e) => e[0] === 'identity' && e[1] === 'g2').length, 1)

        // Disabling/removing package disposes module and clears all scoped registrations
        app.uiPlugins = []
        app.chatCommands = []
        await plugins.sync(app)
        assert.deepEqual(events.at(-1), ['dispose'])
        assert.deepEqual(plugins.paletteCommands(), [])
        assert.deepEqual(plugins.slashCatalog(app), [])
        assert.equal(await plugins.runSlash('demo', 'x'), false)
        assert.equal(plugins.renderSettings('general', { claim: () => {} }), '')
    } finally {
        env.restore()
    }
})

test('renderUnclaimedPackageSettings uses canonical spec.page for both global and identity package settings without declared_page', () => {
    const schema = {
        pkg_global: {
            timeout: {
                type: 'int',
                page: 'safety',
                section_title: { en: 'My Plugin', zh: '我的插件' },
            },
            tui_only: {
                type: 'bool',
                page: 'safety',
                surfaces: ['tui'],
            },
            already_drawn: {
                type: 'bool',
                page: 'safety',
            },
        },
        pkg_id: {
            voice: {
                type: 'text',
                scope: 'identity',
                page: 'profile',
                section_title: { en: 'Voice', zh: '语音' },
            },
        },
    }
    const drawn = []
    const makeCtx = (seenNames = []) => ({
        seen: new Set(seenNames),
        group(heading, names) {
            drawn.push([heading, names])
            return `<group title="${heading}">${names.join(',')}</group>`
        },
    })

    const safetyHtml = settings.renderUnclaimedPackageSettings('safety', makeCtx(['pkg_global.already_drawn']), schema, {})
    assert.match(safetyHtml, /pkg_global\.timeout/)
    assert.doesNotMatch(safetyHtml, /tui_only/)
    assert.doesNotMatch(safetyHtml, /already_drawn/)

    const profileHtml = settings.renderUnclaimedPackageSettings('profile', makeCtx(), schema, {})
    assert.match(profileHtml, /pkg_id\.voice/)
})

test('searchSettings hides TUI-only settings while keeping app-visible settings searchable', () => {
    const schema = {
        demo: {
            desktop_only: { title: { en: 'Desktop Only', zh: '仅桌面' }, surfaces: ['app'], page: 'general' },
            tui_only: { title: { en: 'TUI Only', zh: '仅终端' }, surfaces: ['tui'], page: 'general' },
            everywhere: { title: { en: 'Everywhere', zh: '全局' }, page: 'general' },
        },
    }
    const hits = searchSettings(schema, null, 'demo.', 'en').map((h) => h.name)
    assert.deepEqual(hits, ['demo.desktop_only', 'demo.everywhere'])
})

test('plugins.js serializes concurrent sync(), ignores post-dispose registrations, seeds initial identity, and rejects non-static entries', async () => {
    const env = withStorage()
    try {
        const order = []
        let releaseActivate = null
        let capturedHost = null
        const loadedUrls = []
        plugins.setModuleLoader(async (url) => {
            loadedUrls.push(url)
            return {
                async activate(host) {
                    capturedHost = host
                    order.push('activate:start')
                    host.onIdentityChanged((id) => order.push(`identity:${id && id.id}`))
                    await new Promise((resolve) => { releaseActivate = resolve })
                    order.push('activate:end')
                },
                async sync() {
                    order.push('sync')
                },
                dispose() {
                    order.push('dispose')
                },
            }
        })

        // Untrusted localStorage entries outside /static/ or with .. must never be imported
        globalThis.localStorage.setItem('harness.ui.plugins.v1', JSON.stringify([
            { package: 'evil', entry: 'https://example.invalid/evil.mjs' },
            { package: 'trav', entry: '/static/demo/../evil.mjs' },
        ]))
        await plugins.initEarly({ uiPlugins: [] })
        assert.deepEqual(loadedUrls, [])

        const app = {
            identity: { id: 'g1', name: 'Ghost' },
            uiPlugins: [
                { package: 'bad', entry: 'https://example.invalid/bad.mjs' },
                { package: 'demo', entry: '/static/demo/plugin.mjs' },
            ],
        }
        // Kick two overlapping sync() calls: second sync must wait until activate() completes
        const p1 = plugins.sync(app)
        const p2 = plugins.sync(app)
        await new Promise((r) => setTimeout(r, 10))
        assert.deepEqual(order, ['activate:start'])
        releaseActivate()
        await Promise.all([p1, p2])
        assert.deepEqual(order, ['activate:start', 'activate:end', 'sync'])
        assert.deepEqual(loadedUrls, ['/static/demo/plugin.mjs'])

        // Notifying the already-active initial identity is deduplicated; switching fires once
        plugins.notifyIdentityChanged({ id: 'g1', name: 'Ghost' })
        assert.equal(order.filter((x) => x.startsWith('identity:')).length, 0)
        plugins.notifyIdentityChanged({ id: 'g2', name: 'Nova' })
        assert.deepEqual(order.filter((x) => x.startsWith('identity:')), ['identity:g2'])

        // Dispose, then ensure late registrations on the stale host are ignored
        app.uiPlugins = []
        await plugins.sync(app)
        capturedHost.registerPaletteCommands(() => [{ title: 'Leaked', run: () => {} }])
        capturedHost.registerSlashCommand({ name: 'leaked', run: () => true })
        capturedHost.registerEscape(() => true)
        capturedHost.registerKeyBlocker(() => true)
        assert.deepEqual(plugins.paletteCommands(), [])
        assert.deepEqual(plugins.slashCatalog(app), [])
        assert.equal(plugins.handleEscape(), false)
        assert.equal(plugins.isBlockingKeys(), false)
    } finally {
        env.restore()
    }
})
