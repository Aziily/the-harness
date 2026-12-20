// Global UI/UX consistency regression tests (Principle 5: single source of truth).
// Guards against reintroducing fragmented raw <select> model pickers, duplicate vendor/via
// labels like "Cursor · Cursor", redundant unresolved `default` entries, raw document.body
// popover mounts outside overlayHost(), and CSS specificity bugs in .dlg-grid2.
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const uiRoot = path.resolve(__dirname, '..')
const read = (rel) => fs.readFileSync(path.join(uiRoot, rel), 'utf8')

// Minimal browser global stubs so api.js / i18n.js / models.js import cleanly in Node.
if (!globalThis.location) globalThis.location = { search: '', origin: 'http://localhost' }
if (!globalThis.document) globalThis.document = { documentElement: { lang: 'en' } }
if (!globalThis.navigator) Object.defineProperty(globalThis, 'navigator', { value: { language: 'en' }, configurable: true })

const {
    providerDisplay, bySource, sourceLabel, filterCatalogModels, resolveDefaultEntry, resolveChatModel,
    resolveEffectiveEffort, resolveEffectiveModelOptions, modelSummaryHtml,
} = await import('./models.js')
const { settingRow, wireSettings } = await import('./fields.js')
const { usd, formatDuration, setLanguage } = await import('./i18n.js')
setLanguage('en')

test('settings show optional localized hints without falling back to the config reference', async () => {
    const spec = { type: 'int', about: { en: 'the-harness usage --budget', zh: 'the-harness usage' }, description: 'reference' }
    const render = () => settingRow({ name: 'agent.daily_budget', spec, value: 5 })
    assert.doesNotMatch(render(), /the-harness|reference|<small>/)
    spec.hint = { en: 'Resets at midnight', zh: '午夜重置' }
    try {
        for (const lang of ['en', 'zh']) {
            setLanguage(lang)
            assert.ok(render().includes(`<small>${spec.hint[lang]}</small>`))
            assert.doesNotMatch(render(), /the-harness|reference/)
            const { draw } = await import('./pages/learned.js')
            const html = await draw({ get: async () => ({}), spec: () => spec, setting: () => '', value: () => '' })
            assert.ok(html.includes(`<small>${spec.hint[lang]}</small>`))
            assert.doesNotMatch(html, /the-harness|reference/)
        }
    } finally {
        setLanguage('en')
    }
})

test('Profile renders the shared quota field and localized format placeholders', async (t) => {
    const profile = await import('./pages/profile.js')
    t.mock.method(globalThis, 'fetch', async () => ({ ok: true, json: async () => ({}) }))
    t.after(() => setLanguage('en'))
    const name = 'agent.workspace_quota_mb'
    const spec = { type: 'int', title: { en: 'Storage', zh: '存储' }, bounds: [0, 4096],
        placeholder: { en: '0 means no limit', zh: '0 表示不限' } }
    for (const lang of ['en', 'zh']) {
        setLanguage(lang)
        const html = await profile.draw({
            id: 'default', name: 'default', app: { identity: { id: 'default' } },
            get: async () => ({}), value: () => '',
            setting: (key, options) => key === name ? settingRow({ name, spec, value: 0, ...options }) : '',
        })
        assert.ok(html.includes(`>${spec.title[lang]}</b>`))
        assert.ok(html.includes(`placeholder="${spec.placeholder[lang]}"`))
        assert.ok(!html.includes(`<small>${spec.placeholder[lang]}</small>`))
        assert.match(html, /<input type="number"[^>]*step="128"[^>]*min="0" max="4096"[^>]*value="0"/)
        const row = settingRow({ name: 'instructions.files', spec: { type: 'text', placeholder: spec.placeholder }, value: '' })
        assert.ok(row.includes(`placeholder="${spec.placeholder[lang]}"`))
        assert.doesNotMatch(row, /<small>/)
    }
})

test('Clearing a resettable quota restores the inherited limit and zero remains explicit', async () => {
    const name = 'agent.workspace_quota_mb', saved = []
    const input = {
        value: '1024', dataset: {}, validity: {}, hasAttribute: (key) => key === 'data-resettable',
        setAttribute() {}, removeAttribute() {},
    }
    const row = { dataset: { name, type: 'int' }, querySelector: (s) => s.includes('input') ? input : null }
    wireSettings({ querySelectorAll: () => [row] }, async (key, value) => {
        saved.push([key, value])
        return { ok: value !== 9999, data: { values: { [name]: value ?? 1024 } } }
    })
    const change = async (v) => { input.value = v; input.onchange(); await Promise.resolve() }
    await change('0')
    assert.equal(input.value, '0')
    await change('')
    assert.equal(String(input.value), '1024')
    await change('9999')
    assert.equal(String(input.value), '1024')
    input.validity.badInput = true
    await change('')
    assert.deepEqual(saved, [[name, 0], [name, null], [name, 9999]])
})

test('providerDisplay never duplicates identical vendor and via (e.g. Cursor · Cursor)', () => {
    const cursor = providerDisplay('acp:cursor')
    assert.equal(cursor.title, 'Cursor')
    assert.equal(cursor.badge, '')
    assert.equal(sourceLabel({ provider: 'acp:cursor', source: 'Cursor' }), 'Cursor')

    const claude = providerDisplay('acp:claude-acp')
    assert.equal(claude.title, 'Anthropic · Claude Code')
    assert.equal(claude.badge, 'Claude Code')
})

test('bySource hides redundant unresolved default entries when provider has named models', () => {
    const entries = [
        { id: 'c-def', provider: 'acp:claude-acp', source: 'Claude Code', model: 'default', name: 'Claude Code' },
        { id: 'c-opus', provider: 'acp:claude-acp', source: 'Claude Code', model: 'opus', model_name: 'Opus 5.5' },
        { id: 'cur-def', provider: 'acp:cursor', source: 'Cursor', model: 'default', name: 'Cursor' },
        { id: 'cur-grok', provider: 'acp:cursor', source: 'Cursor', model: 'grok-4.7', model_name: 'Grok 4.7' },
        { id: 'only-def', provider: 'acp:codex-acp', source: 'Codex CLI', model: 'default', name: 'Codex CLI' },
    ]
    const groups = bySource(entries, { activeId: 'c-opus', defaultId: 'c-opus' })
    const claude = groups.find((g) => g.provider === 'acp:claude-acp')
    const cursor = groups.find((g) => g.provider === 'acp:cursor')
    const codex = groups.find((g) => g.provider === 'acp:codex-acp')

    assert.deepEqual(claude.models.map((m) => m.id), ['c-opus'])
    assert.deepEqual(cursor.models.map((m) => m.id), ['cur-grok'])
    assert.equal(cursor.badge, '')
    // Provider with ONLY a default entry keeps it so the provider remains selectable
    assert.deepEqual(codex.models.map((m) => m.id), ['only-def'])

    // If an unresolved default IS the active/default selection, it stays visible
    const keepActive = bySource(entries, { activeId: 'cur-def' })
    assert.deepEqual(keepActive.find((g) => g.provider === 'acp:cursor').models.map((m) => m.id), ['cur-grok', 'cur-def'])
})

test('all GUI model pickers use unified openModelPicker/openModelConfigPopover with zero raw <select> pickers', () => {
    const modelFiles = [
        'js/bot_wizard.js',
        'js/pages/model.js',
        'js/pages/profile.js',
        'js/pages/learned.js',
    ]
    for (const rel of modelFiles) {
        const src = read(rel)
        assert.match(src, /models\.(?:openModelPicker|openModelConfigPopover)\(/, `${rel} must call unified models picker/popover`)
        assert.match(src, /models\.modelTriggerHtml\(/, `${rel} must render trigger via models.modelTriggerHtml()`)
        assert.doesNotMatch(src, /<select[^>]*data-(?:default-model|own-model|model)\b/, `${rel} must not use raw <select> for model selection`)
    }
})

test('settings identity switcher uses ui.js menu() instead of hand-rolled .id-pop', () => {
    const settingsJs = read('js/settings.js')
    assert.match(settingsJs, /openIdentityPicker/, 'settings.js must open identity switcher via menu()')
    assert.doesNotMatch(settingsJs, /id-pop/, 'settings.js must not reintroduce hand-rolled .id-pop popover')
    const appCss = read('app.css')
    assert.doesNotMatch(appCss, /\.id-pop\b/, 'app.css must not retain dead .id-pop popover styles')
})

test('popovers mount through overlayHost() instead of raw document.body.append*', () => {
    for (const rel of ['js/composer.js', 'js/statusbar.js', 'js/sidebar.js']) {
        const src = read(rel)
        assert.match(src, /overlayHost/, `${rel} must import and use overlayHost()`)
        assert.doesNotMatch(src, /(?<!overlayHost\(\)\s*\|\|\s*)document\.body\.append(?:Child)?\(/, `${rel} must mount popovers through overlayHost()`)
    }
})

test('palette.js mounts .pal-layer inside .app-body so Row-1 .pg-titlebar stays interactive', () => {
    const paletteJs = read('js/palette.js')
    assert.match(paletteJs, /\$\('\.app-body'\)/, 'palette.js must mount .pal-layer inside .app-body')
    assert.doesNotMatch(paletteJs, /^\s*\$\('\.app'\)\.append\(/m, 'palette.js must not mount .pal-layer directly on .app')
})

test('tokens.css and app.css reference zero undefined CSS custom properties', () => {
    const declared = new Set([
        '--back-rise', '--days', '--dot', '--h', '--h-terminal', '--hour',
        '--lanes', '--tl-ttft', '--w-calendar', '--w-custom', '--w-panel', '--w-side',
    ])
    for (const rel of ['archive/archive.css', 'tokens.css', 'app.css']) {
        const css = read(rel)
        for (const m of css.matchAll(/(--[A-Za-z0-9_-]+)\s*:/g)) declared.add(m[1])
    }
    const missing = []
    for (const rel of ['tokens.css', 'app.css']) {
        const css = read(rel)
        for (const m of css.matchAll(/var\(\s*(--[A-Za-z0-9_-]+)/g)) {
            if (!declared.has(m[1])) missing.push(`${rel}: ${m[1]}`)
        }
    }
    assert.deepEqual(missing, [], `undefined CSS custom properties found: ${missing.join(', ')}`)
    const appCss = read('app.css')
    assert.equal(appCss.includes('var(--chat-max-width, 820px)'), false, 'Commons rules must align --chat-max-width fallback to 760px')
})

test('.dlg .dlg-grid2 rules appear after .dlg label and reset min-width to 0', () => {
    const css = read('app.css')
    const dlgLabelIdx = css.indexOf('.dlg label {')
    const dlgGridIdx = css.indexOf('.dlg .dlg-grid2 {')
    assert.ok(dlgLabelIdx > 0 && dlgGridIdx > dlgLabelIdx, '.dlg .dlg-grid2 must appear after .dlg label in app.css')
    const slice = css.slice(dlgGridIdx, dlgGridIdx + 400)
    assert.match(slice, /min-width:\s*0/, '.dlg .dlg-grid2 label > span:first-child must reset min-width: 0')
})

test('shared usd() and formatDuration() handle sub-cent costs and localized durations', () => {
    assert.equal(usd(0.0025), '$0.0025')
    assert.equal(usd(1.5), '$1.50')
    assert.equal(usd(0), '$0.00')
    assert.equal(formatDuration(0, { calls: 3 }), '—')
    assert.match(formatDuration(125), /2/)
})

test('all GUI JS modules use zero raw <select> or <datalist>', () => {
    const jsDirs = ['js', 'js/pages']
    for (const dirRel of jsDirs) {
        const dirPath = path.join(uiRoot, dirRel)
        for (const entry of fs.readdirSync(dirPath)) {
            if (!entry.endsWith('.js')) continue
            const rel = `${dirRel}/${entry}`
            const src = read(rel)
            const codeOnly = src.replace(/\/\*[\s\S]*?\*\//g, '').replace(/^\s*\/\/.*$/gm, '')
            assert.doesNotMatch(codeOnly, /<select\b/, `${rel} must use themed ui.js selectTriggerHtml/wireSelect instead of raw <select>`)
            assert.doesNotMatch(codeOnly, /<datalist\b/, `${rel} must use searchable mountModelCombobox instead of raw <datalist>`)
        }
    }
    const onboardingJs = read('js/onboarding.js')
    assert.match(onboardingJs, /models\.mountModelCombobox\(/, 'onboarding.js must use mountModelCombobox for API model search')
    assert.doesNotMatch(onboardingJs, /if\s*\(\s*!agent\s*\)\s*return\b/, 'onboarding.js kept() must not skip catalog model switching for API providers')
    const modelPageJs = read('js/pages/model.js')
    assert.match(modelPageJs, /modelDialog\(/, 'pages/model.js must delegate Add provider to unified onboarding.modelDialog()')
})

test('unified model popover retains Browse more models and catalog search for API providers', () => {
    const modelsJs = read('js/models.js')
    assert.match(modelsJs, /filterCatalogModels\(/, 'models.js must search API provider catalogs on keyword filter')
    assert.match(modelsJs, /!isAgent\(g\.provider\)/, 'models.js must always expose Browse more models for API providers')
    const composerJs = read('js/composer.js')
    assert.match(composerJs, /models\.openModelConfigPopover\(/, 'composer.js must delegate model menu to unified models.openModelConfigPopover')
})

test('filterCatalogModels supports multi-keyword search, relevance ranking, exact detection, and limit', () => {
    const catalog = [
        { id: 'deepseek/deepseek-v4.1-flash', name: 'DeepSeek V4.1 Flash' },
        { id: 'deepseek/deepseek-r1', name: 'DeepSeek R1' },
        { id: 'anthropic/claude-sonnet-4.6', name: 'Claude Sonnet 4.6', description: 'Balanced reasoning' },
        { id: 'anthropic/claude-opus-4.6', name: 'Claude Opus 4.6', description: 'Flagship' },
        { id: 'openai/gpt-5-mini', name: 'GPT-5 Mini' },
    ]
    const all = filterCatalogModels(catalog, '', { limit: 3 })
    assert.equal(all.items.length, 3)
    assert.equal(all.total, 5)
    assert.equal(all.exact, false)

    const multi = filterCatalogModels(catalog, 'claude 4.6')
    assert.deepEqual(multi.items.map((m) => m.id), ['anthropic/claude-sonnet-4.6', 'anthropic/claude-opus-4.6'])
    assert.equal(multi.exact, false)

    const exact = filterCatalogModels(catalog, 'deepseek/deepseek-r1')
    assert.equal(exact.items[0].id, 'deepseek/deepseek-r1')
    assert.equal(exact.exact, true)

    const descHit = filterCatalogModels(catalog, 'flagship')
    assert.deepEqual(descHit.items.map((m) => m.id), ['anthropic/claude-opus-4.6'])
})

test('the composer starts with one model control and Send disabled', async () => {
    const { frameHtml } = await import('./composer.js')
    const html = frameHtml()
    assert.match(html, /data-act="model-pick"/)
    assert.doesNotMatch(html, /pg-notice|model-choose/)
    assert.match(html, /class="send"[^>]*disabled/)
})

test('composer resolves chat model with 3-tier SSOT: chat override -> identity default -> global default', () => {
    const modelsList = [
        { id: 'm-dpsk', provider: 'openrouter', model: 'deepseek/deepseek-v4.1-flash', name: 'DeepSeek V4.1 Flash' },
        { id: 'm-gem', provider: 'acp:antigravity', model: 'gemini-4-neon', name: 'Gemini 4 Neon' },
        { id: 'm-claude', provider: 'anthropic', model: 'claude-sonnet-4.6', name: 'Claude Sonnet 4.6' },
    ]
    const status = { llm: { id: 'm-dpsk', provider: 'openrouter', model: 'deepseek/deepseek-v4.1-flash', ready: true } }

    // 1. Draft / new chat under identity `gemini` (default = Gemini 4 Neon) must show Gemini 4 Neon, not global DeepSeek
    const defGem = resolveDefaultEntry(modelsList, status, 'm-gem')
    assert.equal(defGem.id, 'm-gem')
    assert.equal(resolveChatModel(modelsList, status, { chatModel: '', identityModel: 'm-gem' }).id, 'm-gem')

    // 2. Explicit per-chat override still takes precedence over identity default
    assert.equal(resolveChatModel(modelsList, status, { chatModel: 'm-claude', identityModel: 'm-gem' }).id, 'm-claude')

    // 3. Identity following global default (empty identityModel) falls back to global status.llm
    assert.equal(resolveDefaultEntry(modelsList, status, '').id, 'm-dpsk')
    assert.equal(resolveChatModel(modelsList, status, { chatModel: '', identityModel: '' }).id, 'm-dpsk')

    // 4. Contract: app.js preserves current.model on app.identity and redraws composer on reloadIdentities,
    //    and composer.js passes app into defaultEntry(app) / ready(app) everywhere.
    const appJs = read('js/app.js')
    assert.match(appJs, /model:\s*current\.model \|\| ''/)
    assert.match(appJs, /app\.reloadIdentities\s*=\s*async\s*\(\)\s*=>\s*\{[^}]*composer\.draw\(app\)/)
    const composerJs = read('js/composer.js')
    assert.match(composerJs, /models\.resolveDefaultEntry\(/)
    assert.match(composerJs, /models\.resolveChatModel\(/)
    assert.doesNotMatch(composerJs, /defaultEntry\(\s*\)/, 'composer.js must always pass app into defaultEntry(app)')
    assert.doesNotMatch(composerJs, /ready\(\s*\)/, 'composer.js must always pass app into ready(app)')
})

test('useIdentity invalidates in-flight pulls/streams with an epoch and updates app.identity before clearing app.last', () => {
    const appJs = read('js/app.js')
    assert.match(appJs, /let identityEpoch = 0/, 'app.js must track a monotonic identityEpoch')
    assert.match(appJs, /function resetIdentitySessionState\(/, 'app.js must centralize identity switch reset')
    assert.match(appJs, /if \(epoch !== identityEpoch \|\| app\.chat !== chat \|\| app\.identity\.id !== id\) return/, 'applyChatPayload and read must reject stale-epoch responses')
    assert.match(appJs, /const want = `\$\{epoch\}:\$\{id\}\/\$\{chat\}`/, 'SSE streamKey must include identityEpoch')
    assert.match(appJs, /const epoch = resetIdentitySessionState\(\{ id, name:/, 'useIdentity must update app.identity and bump identityEpoch before awaiting loadIdentity')
    assert.match(appJs, /if \(prevId && prevId !== current\.id\) resetIdentitySessionState\(next\)/, 'loadIdentity must also reset cursors on out-of-band identity change')
    assert.match(appJs, /if \(!pulling \|\| pulling\.epoch !== epoch\)/, 'pull() must not reuse an in-flight pull from a previous identity epoch')
})

test('useIdentity avoids serial waterfall and redundant identity list fetches', () => {
    const appJs = read('js/app.js')
    const resetFn = appJs.slice(appJs.indexOf('function resetIdentitySessionState('), appJs.indexOf('async function loadIdentity('))
    assert.match(resetFn, /ticking = null/, 'resetIdentitySessionState must drop any in-flight poll from the previous identity')

    const useFn = appJs.slice(appJs.indexOf('async function useIdentity('), appJs.indexOf('app.switchIdentity = useIdentity'))
    assert.match(useFn, /loadIdentity\(preloaded\)/, 'useIdentity must reuse identities returned by POST /api/agent/identity')
    assert.doesNotMatch(useFn, /await\s+slow\(/, 'useIdentity must not block switching to main chat on slow()')
    assert.match(useFn, /slow\(\{\s*skipIdentities:\s*true\s*\}\)/, 'useIdentity must skip redundant /api/agent/identities in background slow()')
    assert.match(useFn, /const listTask = refreshList\(\)[\s\S]*const chatTask = openChat\(/, 'useIdentity must start refreshList and openChat in parallel')
})

test('native browser occlusion and approval focus share ui.js overlay catalog and avoid recreating ResizeObserver', () => {
    const panelJs = read('js/panel.js')
    assert.match(panelJs, /hasOverlayOccluding\(stageRect\)/, 'panel.js must delegate occlusion check with stageRect to ui.js hasOverlayOccluding')
    assert.doesNotMatch(panelJs, /\.pg-menu|\.cmd-pop|\.cp-back|\.dlg-back|\.pg-modal/, 'panel.js must not retain dead legacy overlay selectors')
    assert.match(panelJs, /nativeStageEl !== stage/, 'panel.js must reuse nativeStageRo unless stage element changes')

    const threadJs = read('js/thread.js')
    assert.match(threadJs, /!hasOpenOverlay\(\)/, 'thread.js must use shared ui.js hasOpenOverlay() for approval focus guard')
    assert.doesNotMatch(threadJs, /querySelector\(['"]\.pg-layer\.open/, 'thread.js must not duplicate overlay selector list')
})

test('chat cursor pagination, scroll anchoring, and AbortController on identity switch', () => {
    const apiJs = read('js/api.js')
    assert.match(apiJs, /e && e\.name === 'AbortError'/, 'api.js must ignore AbortError without tripping unreachable state')

    const appJs = read('js/app.js')
    assert.match(appJs, /const INITIAL_CHAT_LIMIT = 200/, 'app.js must bound initial chat load instead of fetching all=1')
    assert.match(appJs, /identityAbort\.abort\(\)/, 'resetIdentitySessionState must abort stale identity fetches')
    assert.match(appJs, /limit:\s*INITIAL_CHAT_LIMIT,\s*slim:\s*1/, 'initial read() must use cursor page limit')
    assert.match(appJs, /app\.loadOlder\s*=/, 'app.js must expose cursor-based loadOlder() pagination')
    assert.match(appJs, /before,\s*limit:\s*INITIAL_CHAT_LIMIT/, 'loadOlder must paginate using standard before cursor')
    assert.match(appJs, /composer\.hasSources\(\)/, 'background slow() on identity switch must skip redundant model source refetch when already loaded')

    const threadJs = read('js/thread.js')
    assert.match(threadJs, /anchorPrepend/, 'thread.draw must support scroll anchoring when prepending earlier history')
    assert.match(threadJs, /feed-more-btn/, 'thread.draw must render Load earlier control when hasMore is true')
    assert.match(threadJs, /prevScrollTop \+ \(feed\.scrollHeight - prevScrollHeight\)/, 'thread.draw must preserve scroll position on prepend')
})

test('sidebar project groups and sub-chat lists share one SSOT for collapse and preview slicing', () => {
    const sidebarJs = read('js/sidebar.js')
    assert.match(sidebarJs, /export const CHAT_GROUP_PREVIEW_LIMIT = 5/, 'sidebar.js must declare shared CHAT_GROUP_PREVIEW_LIMIT')
    assert.match(sidebarJs, /export function sliceChatGroup\(/, 'sidebar.js must declare shared sliceChatGroup()')
    assert.match(sidebarJs, /function groupMoreHtml\(/, 'sidebar.js must declare shared groupMoreHtml()')
    assert.match(sidebarJs, /on\('group-more'/, 'sidebar.js must handle project and sub-chat Show more/less via one group-more action')
    assert.doesNotMatch(sidebarJs, /&&\s*!hasChildAttention/, 'sidebar.js must never block user collapse of sub-chat lists')

    const appCss = read('app.css')
    assert.match(appCss, /\.pg-group-more\b/, 'app.css must define shared .pg-group-more base styling')
    assert.doesNotMatch(
        appCss,
        /\.pg-row\.has-subs:not\(\.main-row\):hover\s+\.sub-tog[\s\S]{0,120}pointer-events:\s*none/,
        'app.css must never hide or disable .sub-tog on hover/focus of non-main parent rows',
    )
})

test('every js/pages/*.js module is reachable from settings.js or customizations.js and app.css has zero dead component select rules', () => {
    const reachable = new Set()
    const queue = []
    for (const rootRel of ['js/settings.js', 'js/customizations.js']) {
        const src = read(rootRel)
        for (const m of src.matchAll(/from\s+['"]\.\/pages\/([A-Za-z0-9_-]+\.js)['"]/g)) {
            if (!reachable.has(m[1])) {
                reachable.add(m[1])
                queue.push(m[1])
            }
        }
    }
    while (queue.length) {
        const name = queue.shift()
        const src = read(`js/pages/${name}`)
        for (const m of src.matchAll(/from\s+['"]\.\/([A-Za-z0-9_-]+\.js)['"]/g)) {
            if (!reachable.has(m[1])) {
                reachable.add(m[1])
                queue.push(m[1])
            }
        }
    }
    const onDisk = fs.readdirSync(path.join(uiRoot, 'js/pages')).filter((f) => f.endsWith('.js')).sort()
    assert.deepEqual(onDisk, [...reachable].sort(), 'js/pages/ must contain no orphan unreferenced modules')

    const appCss = read('app.css')
    assert.doesNotMatch(appCss, /\.pg-tools\s+select\b/, 'app.css must not retain dead .pg-tools select rules')
    assert.doesNotMatch(appCss, /\.sr\s+select\b/, 'app.css must not retain dead .sr select rules')
    assert.doesNotMatch(appCss, /\.dlg\s+\.opt\s+select\b/, 'app.css must not retain dead .dlg .opt select rules')
    assert.doesNotMatch(appCss, /\.pc-pop\s+select\b/, 'app.css must not retain dead .pc-pop select rules')
})

test('3-tier SSOT effort and model_options resolution matches backend precedence and isolation rules', () => {
    const grok = {
        id: 'm-grok',
        provider: 'acp:cursor',
        model: 'grok-4.7',
        name: 'Grok 4.7',
        efforts: ['low', 'medium', 'high', 'xhigh'],
        effort_default: 'high',
        options: [
            { id: 'context', name: 'Context', default: '256k', options: [{ value: '256k', name: '256K' }, { value: '500k', name: '500K' }] },
            { id: 'fast', name: 'Fast', default: 'false', options: [{ value: 'false', name: 'Off' }, { value: 'true', name: 'Fast' }] },
        ],
    }
    const claude = {
        id: 'm-claude',
        provider: 'acp:cursor',
        model: 'claude-opus-5',
        name: 'Claude Opus 5',
        efforts: ['medium', 'high'],
        options: [
            { id: 'thinking', name: 'Thinking', default: 'false', options: [{ value: 'false', name: 'Off' }, { value: 'true', name: 'On' }] },
            { id: 'context', name: 'Context', default: '300k', options: [{ value: '300k', name: '300K' }, { value: '1m', name: '1M' }] },
        ],
    }
    const plain = { id: 'm-plain', provider: 'custom', model: 'plain', efforts: [] }

    // 1. Effort 3-tier: chat -> identity -> global -> model default
    assert.equal(resolveEffectiveEffort({ modelEntry: grok, defaultEntryId: 'm-grok', globalEffort: 'xhigh' }), 'xhigh')
    assert.equal(resolveEffectiveEffort({ modelEntry: grok, defaultEntryId: 'm-grok', identityEffort: 'medium', globalEffort: 'xhigh' }), 'medium')
    assert.equal(resolveEffectiveEffort({ modelEntry: grok, defaultEntryId: 'm-grok', identityEffort: 'default', globalEffort: 'xhigh' }), 'high')
    assert.equal(resolveEffectiveEffort({ modelEntry: grok, defaultEntryId: 'm-grok', chatEffort: 'low', identityEffort: 'medium', globalEffort: 'xhigh' }), 'low')
    assert.equal(resolveEffectiveEffort({ modelEntry: grok, defaultEntryId: 'm-grok', chatEffort: 'default', identityEffort: 'xhigh', globalEffort: 'xhigh' }), 'high')
    // Chat switched to a different model does NOT inherit identity or global effort
    assert.equal(resolveEffectiveEffort({ modelEntry: claude, chatModel: 'm-claude', defaultEntryId: 'm-grok', identityEffort: 'high', globalEffort: 'high' }), 'default')
    // Model with no efforts returns empty string
    assert.equal(resolveEffectiveEffort({ modelEntry: plain, globalEffort: 'high' }), '')

    // 2. Model options 3-tier: chat overlay -> identity -> global (only if identityModel == '') -> model defaults
    assert.deepEqual(
        resolveEffectiveModelOptions({
            modelEntry: grok,
            defaultEntryId: 'm-grok',
            identityModel: '',
            globalOptions: { context: '500k', fast: 'true' },
            identityOptions: { fast: 'false' },
        }),
        { context: '500k', fast: 'false' },
    )
    // Identity with its own agent.model does NOT inherit global model_options
    assert.deepEqual(
        resolveEffectiveModelOptions({
            modelEntry: grok,
            defaultEntryId: 'm-grok',
            identityModel: 'm-grok',
            globalOptions: { context: '500k', fast: 'true' },
            identityOptions: {},
        }),
        { context: '256k', fast: 'false' },
    )
    // Chat switching to a different model does NOT inherit global or identity model_options
    assert.deepEqual(
        resolveEffectiveModelOptions({
            modelEntry: claude,
            chatModel: 'm-claude',
            defaultEntryId: 'm-grok',
            identityModel: '',
            globalOptions: { context: '1m' },
            identityOptions: { thinking: 'true' },
            chatOptions: { context: '1m' },
        }),
        { thinking: 'false', context: '1m' },
    )

    // 3. Shared modelSummaryHtml renders bolt icon for fast mode + active effort/context meta
    const summaryHtml = modelSummaryHtml(grok, { effort: 'xhigh', modelOptions: { context: '500k', fast: 'true' } })
    assert.match(summaryHtml, /mo-fast-ic/)
    assert.match(summaryHtml, /Grok 4\.7/)
    assert.match(summaryHtml, /Extra high · 500K/)
    const followHtml = modelSummaryHtml(grok, { effort: 'high', modelOptions: { context: '256k', fast: 'false' }, followDefault: true })
    assert.match(followHtml, /Follow global default \(Grok 4\.7\)/)
    assert.doesNotMatch(followHtml, /mo-fast-ic/)

    // 4. fields.js renders type=map cleanly (never [object Object])
    const mapRow = settingRow({ name: 'model.model_options', spec: { type: 'map', title: { en: 'Model options', zh: '模型选项' } }, value: { context: '500k', fast: 'true' } })
    assert.match(mapRow, /context=500k, fast=true/)
    assert.doesNotMatch(mapRow, /\[object Object\]/)

    // 5. SSOT wiring contracts: Composer, Settings › Profile, and Settings › Models ALL share ONE unified
    //    `models.openModelConfigPopover()` + `models.modelSummaryHtml()` without exploded separate rows
    const profileJs = read('js/pages/profile.js')
    assert.match(profileJs, /models\.openModelConfigPopover\(/)
    assert.match(profileJs, /models\.modelSummaryHtml\(/)
    assert.doesNotMatch(profileJs, /data-own-effort/, 'profile.js must host effort inside the unified model menu, not a separate row')
    assert.doesNotMatch(profileJs, /data-own-options/, 'profile.js must host model options inside the unified model menu, not separate rows')
    const modelJs = read('js/pages/model.js')
    assert.match(modelJs, /models\.openModelConfigPopover\(/)
    assert.match(modelJs, /models\.modelSummaryHtml\(/)
    assert.doesNotMatch(modelJs, /data-default-effort/, 'model.js must host effort inside the unified model menu, not a separate row')
    assert.doesNotMatch(modelJs, /data-default-options/, 'model.js must host model options inside the unified model menu, not separate rows')
    const composerJs = read('js/composer.js')
    assert.match(composerJs, /models\.openModelConfigPopover\(/)
    assert.match(composerJs, /models\.modelSummaryHtml\(/)
    assert.match(composerJs, /models\.resolveEffectiveEffort\(/)
    assert.match(composerJs, /models\.resolveEffectiveModelOptions\(/)
    assert.doesNotMatch(composerJs, /className = 'menu model-opts-menu'/, 'composer.js must not duplicate the model-opts-menu popover')
    const settingsJs = read('js/settings.js')
    assert.match(settingsJs, /agent\.reasoning_effort/)
    assert.match(settingsJs, /agent\.model_options/)
    const appJs = read('js/app.js')
    assert.match(appJs, /effort:\s*current\.effort \|\| ''/)
    assert.match(appJs, /model_options:\s*current\.model_options \|\| null/)
})

test('Ghost Bot Optimize modal uses shared SSOT endpoint, accessible icon-first controls, and semantic CSS tokens', () => {
    const optJs = read('js/optimize.js')
    assert.match(optJs, /\/api\/agent\/optimize/, 'optimize.js must consume shared /api/agent/optimize SSOT endpoint')
    assert.match(optJs, /ic\('check',/, 'optimize.js accept button must use ic(check) with aria-label and tooltip')
    assert.match(optJs, /ic\('close',/, 'optimize.js dismiss/close buttons must use ic(close) with aria-label and tooltip')
    assert.match(optJs, /ic\('rewind',/, 'optimize.js undo button must use ic(rewind) with aria-label and tooltip')
    assert.match(optJs, /ic\('folderPlus',/, 'optimize.js project folder connect button must use ic(folderPlus)')
    assert.match(optJs, /class="opt-move"/, 'optimize.js workspace migration must use an explicit Move button rather than a checkmark')
    assert.match(optJs, /\{\s*move:\s*true\s*\}/, 'optimize.js workspace migration and undo must pass move: true for physical folder moves')
    assert.match(optJs, /data-opt-restore[\s\S]{0,120}aria-label=/, 'optimize.js restore button must include aria-label')
    assert.doesNotMatch(optJs, /<div class="row">/, 'optimize.js must omit redundant bottom footer button bar')
    assert.doesNotMatch(optJs, /buildOptimizeRecommendations/, 'optimize.js must stay a thin renderer over Python SSOT')

    const appCss = read('app.css')
    const optStart = appCss.indexOf('/* Ghost Bot Optimize modal')
    assert.ok(optStart > 0, 'app.css must define Ghost Bot Optimize modal styles')
    const optCss = appCss.slice(optStart)
    assert.doesNotMatch(optCss, /#[0-9a-fA-F]{3,8}\b/, 'Optimize modal CSS must use semantic tokens with zero hardcoded hex colors')
})

test('unavailable global fallback is not an effective model, even if catalogued', () => {
    const fallback = { id: 'fallback', provider: 'openrouter', model: 'deepseek/deepseek-v4.1-flash', ready: false }
    const explicit = { id: 'local', provider: 'ollama', model: 'local-model' }
    const list = [fallback, explicit]
    const status = { llm: fallback }
    assert.equal(resolveDefaultEntry([], status), null)
    assert.equal(resolveDefaultEntry(list, status), null)
    assert.equal(resolveDefaultEntry(list, status, 'local'), explicit)
    assert.equal(resolveChatModel(list, status, { chatModel: 'local' }), explicit)
    assert.equal(resolveDefaultEntry(list, { llm: { ...fallback, ready: true } }), fallback)
    assert.equal(resolveDefaultEntry(list, { llm: { ...fallback, ready: undefined } }), fallback)
})
