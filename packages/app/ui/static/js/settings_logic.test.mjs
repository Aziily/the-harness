import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { dirname, resolve } from 'node:path'

import {
    GLOBAL_PAGES,
    IDENTITY_PAGES,
    ALL_PAGE_IDS,
    resolveSection,
    isIdentityPage,
    sortIdentities,
    filterIdentities,
    identitySubtitle,
    slugifyIdentityId,
    modelVariantTags,
    searchSettings,
    filterUsageRows,
    normalizeOptimizeRecommendation,
    mergeOptimizeModalItems,
    reconcileOptimizeSessionItems,
    shortenHomePath,
} from './settings_logic.js'

const here = dirname(fileURLToPath(import.meta.url))
const repoRoot = resolve(here, '../../../../..')

test('SSOT: JS page IDs match backend src/harness/settings.py CATALOG_PAGES', () => {
    const py = readFileSync(resolve(repoRoot, 'src/harness/settings.py'), 'utf8')
    const block = py.match(/CATALOG_PAGES\s*=\s*\(([\s\S]*?)\n\)/)
    assert.ok(block, 'CATALOG_PAGES must exist in src/harness/settings.py')
    const ids = [...block[1].matchAll(/\{"id":\s*"([^"]+)",\s*"scope":\s*"([^"]+)"/g)]
        .map((m) => ({ id: m[1], scope: m[2] }))
    const pyGlobal = ids.filter((x) => x.scope === 'global').map((x) => x.id)
    const pyIdentity = ids.filter((x) => x.scope === 'identity').map((x) => x.id)
    assert.deepEqual(GLOBAL_PAGES, pyGlobal)
    assert.deepEqual(IDENTITY_PAGES, pyIdentity)
    assert.deepEqual(ALL_PAGE_IDS, [...pyGlobal, ...pyIdentity])
})

test('resolveSection resolves legacy aliases cleanly', () => {
    assert.equal(resolveSection('permissions'), 'safety')
    assert.equal(resolveSection('computer'), 'safety')
    assert.equal(resolveSection('packages'), 'packages')
    assert.equal(resolveSection('integrations'), 'mcp')
    assert.equal(resolveSection('connectors'), 'mcp')
    assert.equal(resolveSection('mcp'), 'mcp')
    assert.equal(resolveSection('instructions'), 'rules')
    assert.equal(resolveSection('rules'), 'rules')
    assert.equal(resolveSection('skills'), 'skills')
    assert.equal(resolveSection('memory'), 'learned')
    assert.equal(resolveSection('personalization'), 'profile')
    assert.equal(resolveSection('data'), 'profile')
    assert.equal(resolveSection('access'), 'access')
    assert.equal(resolveSection('capabilities'), 'access')
    assert.equal(resolveSection('tools'), 'access')
    assert.equal(resolveSection('unknown_page'), 'general')
    assert.equal(isIdentityPage('usage'), true)
    assert.equal(isIdentityPage('profile'), true)
    assert.equal(isIdentityPage('access'), true)
    assert.equal(isIdentityPage('learned'), true)
    assert.equal(isIdentityPage('channels'), true)
    assert.equal(isIdentityPage('model'), false)
    assert.equal(isIdentityPage('rules'), false)
    assert.equal(isIdentityPage('skills'), false)
    assert.equal(isIdentityPage('mcp'), false)
    assert.equal(isIdentityPage('packages'), false)
    assert.equal(isIdentityPage('about'), false)
})

test('sortIdentities puts active first, then recently active, then alphabetical', () => {
    const ids = [
        { id: 'grok', name: 'grok', last_active: 100 },
        { id: 'claude', name: 'claude', last_active: 500 },
        { id: 'default', name: 'default', last_active: 50 },
        { id: 'gemini', name: 'gemini', last_active: 200, current: true },
    ]
    const sorted = sortIdentities(ids, 'gemini')
    assert.deepEqual(sorted.map((x) => x.id), ['gemini', 'claude', 'grok', 'default'])
})

test('filterIdentities matches name, id, or model while preserving canonical order', () => {
    const ids = [
        { id: 'alpha', name: 'Code Reviewer', model: 'claude-opus', last_active: 10 },
        { id: 'beta', name: 'Researcher', model: 'gemini-4', last_active: 50, current: true },
    ]
    assert.deepEqual(filterIdentities(ids, 'opus', 'beta').map((x) => x.id), ['alpha'])
    assert.deepEqual(filterIdentities(ids, 'beta', 'beta').map((x) => x.id), ['beta'])
    assert.deepEqual(filterIdentities(ids, '', 'beta').map((x) => x.id), ['beta', 'alpha'])
})

test('modelVariantTags disambiguates bracketed model variants in en and zh', () => {
    assert.equal(modelVariantTags('grok-4.7', 'en'), '')
    assert.equal(modelVariantTags('grok-4.7[context=256k,reasoning effort=high,fast=true]', 'en'), '256k · high effort · Fast')
    assert.equal(modelVariantTags('grok-4.7[context=256k,reasoning effort=high,fast=true]', 'zh'), '256k · 高思考 · 快速')
})

test('searchSettings searches bilingual titles, keys, and options while skipping hidden keys', () => {
    const schema = {
        general: {
            theme: { title: { en: 'Appearance', zh: '外观' }, about: { en: 'light or dark', zh: '亮暗' }, page: 'general', scope: 'global', shown: true },
        },
        model: {
            think_while_acting: { title: { en: 'Deprecated', zh: '废弃' }, page: 'model', scope: 'global', shown: false },
        },
    }
    const own = {
        'agent.daily_budget': { title: { en: 'Daily limit (US$)', zh: '每日额度（美元）' }, page: 'budget', scope: 'identity', shown: true },
    }
    const zhHits = searchSettings(schema, own, '额度', 'zh')
    assert.equal(zhHits.length, 1)
    assert.equal(zhHits[0].name, 'agent.daily_budget')
    assert.equal(zhHits[0].page, 'budget')
    assert.equal(searchSettings(schema, own, 'deprecated', 'en').length, 0)
})

test('settings search includes hints, placeholders and the full reference', () => {
    const spec = { title: { en: 'Web search' }, about: { en: 'TAVILY_API_KEY' }, hint: { en: 'Choose a provider', zh: '选择提供商' }, placeholder: { en: 'Provider name', zh: '服务商名称' } }
    const schema = { search: { provider: spec } }
    for (const [query, lang] of [['TAVILY_API_KEY', 'en'], ['Choose a', 'en'], ['选择提供商', 'zh'], ['服务商名称', 'zh']]) {
        assert.equal(searchSettings(schema, {}, query, lang)[0]?.name, 'search.provider')
    }
})

test('filterUsageRows supports search, sorting, hideDeleted, and Top-N pagination', () => {
    const rows = Array.from({ length: 15 }, (_, idx) => ({
        chat: `c-${idx}`,
        title: idx === 0 ? 'Alpha chat' : `Chat ${idx}`,
        calls: idx + 1,
        cost_usd: idx === 1 ? 5.0 : 0.0,
        seconds: (idx + 1) * 10,
        last: 1000 + idx,
        there: idx !== 14,
    }))
    const page1 = filterUsageRows(rows, { sortBy: 'calls', hideDeleted: true, limit: 10 })
    assert.equal(page1.total, 14)
    assert.equal(page1.rows.length, 10)
    assert.equal(page1.more, 4)
    assert.equal(page1.rows[0].chat, 'c-13')

    const byCost = filterUsageRows(rows, { sortBy: 'cost_usd', limit: 5 })
    assert.equal(byCost.rows[0].chat, 'c-1')

    const searched = filterUsageRows(rows, { query: 'alpha', limit: 10 })
    assert.equal(searched.total, 1)
    assert.equal(searched.rows[0].chat, 'c-0')
})

test('slugifyIdentityId creates clean valid ids', () => {
    assert.equal(slugifyIdentityId('My Code Agent!'), 'my-code-agent')
    assert.equal(slugifyIdentityId('  ---Test_01--- '), 'test_01')
})

test('identitySubtitle unifies places count and today cost for every identity without leaking model hash', () => {
    const hash = 'f543bed437cadee0df864cd46273732d5d3689ab0123456789abcdef01234567'
    const claude = { id: 'claude', name: 'claude', model: hash, model_name: 'Claude Opus 4.6', places_count: 2, today_cost_usd: 0.15 }
    const grok = { id: 'grok', name: 'grok', places_count: 1, today_cost_usd: 0.0025 }
    const empty = { id: 'default', name: 'default' }

    assert.equal(identitySubtitle(claude, { lang: 'zh' }), 'claude · 2 个环境 · $0.15 今天')
    assert.equal(identitySubtitle(claude, { lang: 'en' }), 'claude · 2 places · $0.15 today')
    assert.equal(identitySubtitle(grok, { lang: 'en' }), 'grok · 1 place · $0.0025 today')
    assert.equal(identitySubtitle(empty, { lang: 'zh' }), 'default · 0 个环境 · $0.00 今天')
    assert.ok(!identitySubtitle(claude, { lang: 'zh' }).includes('f543bed'))

    const acp = { id: 'gemini', name: 'gemini', places_count: 4, budget_available: false, today_cost_usd: null }
    assert.equal(identitySubtitle(acp, { lang: 'zh' }), 'gemini · 4 个环境')
    assert.equal(identitySubtitle(acp, { lang: 'en' }), 'gemini · 4 places')
    assert.equal(identitySubtitle({ id: 'acp2', places_count: 1, today_cost_usd: null }, { lang: 'en' }), 'acp2 · 1 place')

    const retired = { id: 'deepseek', name: 'DeepSeek', moved: true, places_count: 2, today_cost_usd: 0.42 }
    assert.equal(identitySubtitle(retired, { lang: 'zh' }), 'deepseek · 已停用')
    assert.equal(identitySubtitle(retired, { lang: 'en' }), 'deepseek · Retired')
})

test('sortIdentities places active non-retired identities ahead of retired ones', () => {
    const ids = [
        { id: 'deepseek', name: 'DeepSeek', moved: true, last_active: 999 },
        { id: 'alpha', name: 'Alpha', last_active: 10 },
        { id: 'neon', name: 'Neon', last_active: 50, current: true },
    ]
    assert.deepEqual(sortIdentities(ids, 'neon').map((x) => x.id), ['neon', 'alpha', 'deepseek'])
})

test('filterIdentities matches resolved model_name in addition to id and name', () => {
    const hash = 'f543bed437cadee0df864cd46273732d5d3689ab0123456789abcdef01234567'
    const ids = [
        { id: 'claude', name: 'claude', model: hash, model_name: 'Claude Opus 4.6', last_active: 10 },
        { id: 'gemini', name: 'gemini', model: '', model_name: '', last_active: 20, current: true },
    ]
    assert.deepEqual(filterIdentities(ids, 'opus', 'gemini').map((x) => x.id), ['claude'])
})

test('SSOT: both app.js and settings.js Ghost Bot menus use identitySubtitle', () => {
    const appJs = readFileSync(resolve(here, 'app.js'), 'utf8')
    const settingsJs = readFileSync(resolve(here, 'settings.js'), 'utf8')
    assert.ok(appJs.includes('identitySubtitle('), 'app.js must use identitySubtitle')
    assert.ok(settingsJs.includes('identitySubtitle('), 'settings.js must use identitySubtitle')
    assert.ok(!appJs.includes('[i.id, i.model'), 'app.js must not render raw i.model in Ghost Bot menu')
    assert.ok(!settingsJs.includes('[i.id, i.model'), 'settings.js must not render raw i.model in Settings Ghost Bot picker')
})

test('SSOT: Ghost Bot Optimize recommendations come from Python backend /api/agent/optimize, not desktop JS rules', () => {
    const logicJs = readFileSync(resolve(here, 'settings_logic.js'), 'utf8')
    const optJs = readFileSync(resolve(here, 'optimize.js'), 'utf8')
    assert.ok(optJs.includes('/api/agent/optimize'), 'optimize.js must consume /api/agent/optimize SSOT endpoint')
    assert.ok(!logicJs.includes('buildOptimizeRecommendations'), 'settings_logic.js must not duplicate Python recommendation rules')
    assert.ok(!logicJs.includes('pickLightweightReviewModel'), 'settings_logic.js must not duplicate lightweight model selection rules')
    assert.ok(!logicJs.includes('deriveRecommendedBotName'), 'settings_logic.js must not duplicate SOUL.md display name extraction')
    assert.ok(!logicJs.includes('LIGHT_MODEL_RE'), 'settings_logic.js must not duplicate model tier regexes')
    assert.ok(!optJs.includes('/api/agent/learned'), 'optimize.js must not re-aggregate raw endpoints client-side')
})

test('normalizeOptimizeRecommendation normalizes snake_case SSOT payloads from /api/agent/optimize', () => {
    const row = normalizeOptimizeRecommendation({
        key: 'agent.daily_budget',
        action_kind: 'accept',
        icon: 'shield',
        title: 'Daily limit (US$)',
        current_value: 0,
        recommended_value: 2,
        from_label: 'Unlimited',
        to_label: '$2.00',
    })
    assert.deepEqual(row, {
        key: 'agent.daily_budget',
        actionKind: 'accept',
        icon: 'shield',
        title: 'Daily limit (US$)',
        currentValue: 0,
        recommendedValue: 2,
        fromLabel: 'Unlimited',
        toLabel: '$2.00',
    })
})

test('mergeOptimizeModalItems handles SSOT snake_case items, dismiss fingerprints, undo retention, and manual-edit pruning', () => {
    const schema = {
        'agent.daily_budget': { title: { en: 'Daily limit (US$)', zh: '每日额度（美元）' } },
        'agent.proactive': { title: { en: 'Autonomous mode', zh: '自主运行模式' } },
    }
    const recommendations = [
        { key: 'agent.daily_budget', action_kind: 'accept', icon: 'shield', title: 'Daily limit (US$)', current_value: 0, recommended_value: 2, from_label: 'Unlimited', to_label: '$2.00' },
        { key: 'agent.proactive', action_kind: 'accept', icon: 'bolt', title: 'Autonomous mode', current_value: 'on', recommended_value: 'learn_only', from_label: 'On', to_label: 'Only to learn' },
    ]
    const dismissed = { 'agent.daily_budget': 2 }
    const applied = {
        'agent.stale_hours': { hadOwn: false, prevOwn: null, appliedValue: 6, fromLabel: '0h', toLabel: '6h', icon: 'clock', title: 'Stale hours' },
        'agent.reserve': { hadOwn: true, prevOwn: 0, appliedValue: 0.5, fromLabel: '$0.00', toLabel: '$0.50', icon: 'sliders', title: 'Reserve' },
    }
    // User manually changed agent.reserve from 0.5 -> 1.5 outside the modal, while agent.stale_hours stayed at 6
    const values = {
        'agent.daily_budget': 0,
        'agent.proactive': 'on',
        'agent.stale_hours': 6,
        'agent.reserve': 1.5,
    }
    const merged = mergeOptimizeModalItems({ recommendations, dismissed, applied, values, schema, lang: 'en' })
    assert.equal(merged.pendingCount, 1)
    assert.equal(merged.dismissedCount, 1)
    assert.deepEqual(merged.items.map((x) => [x.key, x.state]), [
        ['agent.proactive', 'pending'],
        ['agent.stale_hours', 'accepted'],
    ])
    assert.equal(merged.items[0].recommendedValue, 'learn_only')
    assert.equal(merged.items[0].fromLabel, 'On')
    assert.equal(merged.items[0].toLabel, 'Only to learn')
    assert.equal(merged.items[1].hadOwn, false)
    assert.equal(merged.items[1].prevOwn, null)
    assert.ok('agent.stale_hours' in merged.cleanedApplied)
    assert.ok(!('agent.reserve' in merged.cleanedApplied), 'stale applied entry after manual edit must be pruned')
})

test('reconcileOptimizeSessionItems prunes invalidated dependent pending rows without inserting mid-click surprises', () => {
    const session = [
        { key: 'learning.review_model', state: 'pending', recommendedValue: 'm-haiku', fromLabel: 'Opus', toLabel: 'Haiku' },
        { key: 'agent.reserve', state: 'pending', recommendedValue: 0.5, fromLabel: '$0.00', toLabel: '$0.50' },
        { key: 'agent.daily_budget', state: 'pending', recommendedValue: 2, fromLabel: 'Unlimited', toLabel: '$2.00' },
    ]
    // After undoing daily_budget back to 0, agent.reserve is no longer in fresh items; a new key shouldn't jump in either.
    const fresh = [
        { key: 'learning.review_model', state: 'pending', recommendedValue: 'm-haiku', fromLabel: 'Opus', toLabel: 'Haiku' },
        { key: 'agent.daily_budget', state: 'pending', recommendedValue: 2, fromLabel: 'Unlimited', toLabel: '$2.00' },
        { key: 'agent.stale_hours', state: 'pending', recommendedValue: 6, fromLabel: '0h', toLabel: '6h' },
    ]
    const next = reconcileOptimizeSessionItems(session, fresh)
    assert.deepEqual(next.map((x) => x.key), ['learning.review_model', 'agent.daily_budget'])
})

test('shortenHomePath and reconcileOptimizeSessionItems support rename, move, and pick_project session updates', () => {
    assert.equal(shortenHomePath('/Users/alex/.harness/workspaces/Nova', '/Users/alex'), '~/.harness/workspaces/Nova')
    assert.equal(shortenHomePath('/tmp/custom/workspaces/Nova', '/Users/alex'), '/tmp/custom/workspaces/Nova')

    const updatedSession = reconcileOptimizeSessionItems(
        [
            { key: 'identity.name', actionKind: 'rename', state: 'accepted', fromLabel: 'default', toLabel: 'Nova', recommendedValue: 'Nova', hadOwn: true, prevOwn: 'default' },
            { key: 'agent.workspace_path', actionKind: 'move', state: 'pending', fromLabel: '~/.harness/agents/default/workspace', toLabel: '~/.harness/workspaces/default', recommendedValue: '/Users/alex/.harness/workspaces/default' },
            { key: 'places.folder', actionKind: 'pick_project', state: 'accepted', fromLabel: '未连接', toLabel: '~/code/app', recommendedValue: 'folder-1', hadOwn: true, prevOwn: null },
            { key: 'agent.proactive', actionKind: 'accept', state: 'pending', fromLabel: '打开', toLabel: '只为学习', recommendedValue: 'learn_only' },
        ],
        [
            { key: 'identity.name', actionKind: 'rename', state: 'accepted', fromLabel: 'default', toLabel: 'Nova', recommendedValue: 'Nova', hadOwn: true, prevOwn: 'default' },
            { key: 'agent.workspace_path', actionKind: 'move', state: 'pending', fromLabel: '~/.harness/agents/default/workspace', toLabel: '~/.harness/workspaces/Nova', recommendedValue: '/Users/alex/.harness/workspaces/Nova' },
            { key: 'places.folder', actionKind: 'pick_project', state: 'accepted', fromLabel: '未连接', toLabel: '~/code/app', recommendedValue: 'folder-1', hadOwn: true, prevOwn: null },
        ],
    )
    assert.deepEqual(updatedSession.map((x) => x.key), ['identity.name', 'agent.workspace_path', 'places.folder'])
    assert.equal(updatedSession[1].toLabel, '~/.harness/workspaces/Nova')
})
