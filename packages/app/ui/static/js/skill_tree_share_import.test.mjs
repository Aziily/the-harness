import test from 'node:test'
import assert from 'node:assert/strict'

const store = new Map()
globalThis.localStorage = {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: (k) => store.delete(k),
}
globalThis.location = { search: '', origin: 'http://localhost', pathname: '/', hash: '' }
globalThis.window = {
    innerWidth: 1400,
    location: globalThis.location,
    addEventListener() {},
    removeEventListener() {},
    matchMedia: () => ({ matches: false }),
}

const requests = []

class MockEl {
    constructor(tag = 'div') {
        this.tagName = tag.toUpperCase()
        this.innerHTML = ''
        this.value = ''
        this.checked = false
        this.hidden = false
        this.disabled = false
        this.isConnected = true
        this.dataset = {}
        this.attributes = {}
        this.style = {}
        this.parts = {}
        this.classList = {
            _set: new Set(),
            add(...xs) { xs.forEach((x) => this._set.add(x)) },
            remove(...xs) { xs.forEach((x) => this._set.delete(x)) },
            toggle(x, on) { const next = on === undefined ? !this._set.has(x) : !!on; next ? this._set.add(x) : this._set.delete(x); return next },
            contains(x) { return this._set.has(x) },
        }
    }
    setAttribute(k, v) { this.attributes[k] = String(v) }
    removeAttribute(k) { delete this.attributes[k] }
    getAttribute(k) { return this.attributes[k] ?? null }
    appendChild(child) { return child }
    append(...xs) { return xs[0] }
    remove() {}
    querySelector(sel) { return this.parts[sel] || null }
    querySelectorAll() { return [] }
    closest() { return null }
    getBoundingClientRect() { return { width: 920, height: 540, left: 0, top: 0, right: 920, bottom: 540 } }
    setCustomValidity(m) { this.validationMessage = String(m || '') }
    reportValidity() { return !this.validationMessage }
}

const hostEl = new MockEl()
hostEl.parts['.cu-body'] = new MockEl()

globalThis.document = {
    documentElement: { lang: 'en', dataset: {}, getAttribute: () => 'en' },
    getElementById: (id) => (id === 'pg-custom' ? hostEl : null),
    querySelector: (sel) => (sel === '.pg-custom' ? hostEl : null),
    querySelectorAll: () => [],
    addEventListener() {},
    createElement: (t) => new MockEl(t),
    body: new MockEl('body'),
}

const sampleTree = [{
    name: 'root',
    about: 'Root',
    kind: 'selector',
    invariant: 'hard',
    core: true,
    enabled: true,
    children: [{
        name: 'awake_own',
        about: 'Own initiative',
        kind: 'selector',
        invariant: 'hard',
        core: true,
        enabled: true,
        children: [{
            name: 'research_ops',
            about: 'Research paper triage',
            kind: 'selector',
            custom: true,
            enabled: true,
            merge_status: 'add',
            children: [{
                name: 'paper_digest',
                about: 'Digest arXiv papers',
                kind: 'leaf',
                custom: true,
                enabled: true,
                do: { skill: 'arxiv_digest' },
                merge_status: 'add',
                children: [],
            }, {
                name: 'daily_briefing',
                about: 'Morning briefing',
                kind: 'leaf',
                custom: true,
                enabled: true,
                do: { skill: 'shared_notifier' },
                merge_status: 'conflict',
                merge_strategy: 'skip',
                children: [],
            }],
        }],
    }],
}]

const jsonResp = (payload) => ({
    ok: true,
    status: 200,
    json: async () => payload,
    text: async () => JSON.stringify(payload),
})

globalThis.fetch = async (url, opts = {}) => {
    const method = (opts.method || 'GET').toUpperCase()
    const body = opts.body ? JSON.parse(opts.body) : null
    requests.push({ url: String(url), method, body })
    if (String(url).startsWith('/api/agent/tree')) {
        if (method === 'GET') {
            return jsonResp({
                nodes: sampleTree,
                summary: { total: 5, custom: 3, total_uses: 12 },
                git: { available: true, branch: 'main', head: 'abc1234', clean: true, branches: ['main', 'exp'], total_commits: 2 },
            })
        }
        if (body?.action === 'export_bundle') {
            return jsonResp({
                format: 'harness.skill_tree.v1',
                source: { identity: 'nova', root_node: body.root_node || null },
                nodes: [{ name: 'research_ops' }, { name: 'paper_digest' }],
                skills: [{ name: 'arxiv_digest' }],
                scrubbed: { hard_invariants_excluded: ['root', 'awake_own'] },
                share_code: 'st1:eJzT0yMAAGTvBe8',
            })
        }
        if (body?.action === 'merge_preview') {
            return jsonResp({
                ok: true,
                source: { kind: body.source_url ? 'remote' : 'identity', identity: 'atlas', label: body.source_url || 'Atlas' },
                target_parent: body.target_parent || null,
                source_root: body.source_root || null,
                available_roots: [{ name: 'research_ops', about: 'Research paper triage', count: 3, top_level: true }],
                summary: { nodes_add: 2, nodes_conflict: 1, nodes_same: 0, nodes_protected: 0, skills_add: 1, skills_conflict: 0, total_changes: 3 },
                nodes: [
                    { name: 'research_ops', final_name: 'research_ops', status: body.exclude_nodes?.includes('research_ops') ? 'excluded' : 'add', strategy: body.exclude_nodes?.includes('research_ops') ? 'exclude' : 'add', resolved_parent: body.target_parent || 'awake_own', depth: 0 },
                    { name: 'daily_briefing', final_name: body.node_strategies?.daily_briefing === 'rename' ? 'daily_briefing_imported' : 'daily_briefing', status: body.exclude_nodes?.includes('daily_briefing') ? 'excluded' : 'conflict', strategy: body.node_strategies?.daily_briefing || 'skip', resolved_parent: 'research_ops', depth: 1 },
                ],
                skills: [{ name: 'arxiv_digest', final_name: 'arxiv_digest', status: 'add', strategy: 'add' }],
                preview_tree: sampleTree,
            })
        }
        if (body?.action === 'merge_apply') {
            return jsonResp({ ok: true, applied: { nodes_added: ['research_ops'], nodes_updated: [], nodes_renamed: [], skills_added: ['arxiv_digest'], skills_updated: [], skills_renamed: [] } })
        }
    }
    return jsonResp({})
}

const skillTree = await import('./skill_tree.js')
const customizations = await import('./customizations.js')

test('renderSkillTreeSvg overlays alternating Share and Import impact states in-place', () => {
    const layout = skillTree.computeTreeLayout(sampleTree, { layout: 'radial' })

    const shareSvg = skillTree.renderSkillTreeSvg(layout, {
        impact: { mode: 'share', phase: 'scope', shareSet: new Set(['research_ops', 'paper_digest']), anchorName: 'research_ops' },
    })
    assert.match(shareSvg, /data-st-impact="share" data-st-phase="scope"/)
    assert.match(shareSvg, /st-share-in/)
    assert.match(shareSvg, /st-share-root/)
    assert.match(shareSvg, /st-impact-anchor share/)
    assert.match(shareSvg, /st-share-out/)

    const importSvg = skillTree.renderSkillTreeSvg(layout, {
        impact: { mode: 'import', phase: 'after', anchorName: 'awake_own' },
    })
    assert.match(importSvg, /data-st-impact="import" data-st-phase="after"/)
    assert.match(importSvg, /st-imp-anchor/)
    assert.match(importSvg, /st-impact-anchor import/)
    assert.match(importSvg, /st-imp-add/)
    assert.match(importSvg, /st-imp-conflict/)
    assert.match(importSvg, /st-imp-pill is-add/)
})

test('Behavior Tree runs Share and Import in-place, syncs Tree <-> List, and resets on identity switch', async () => {
    requests.length = 0
    const body = hostEl.querySelector('.cu-body')
    const explorer = new MockEl()
    const canvasHost = new MockEl()
    const impactBar = new MockEl()
    const drawer = new MockEl()
    const detail = new MockEl()
    const sim = new MockEl()
    const simToggle = new MockEl('button')
    const simForm = new MockEl('form')
    const simStrip = new MockEl()
    body.parts = {
        '[data-bt-root]': explorer,
        '[data-bt-canvas]': canvasHost,
        '[data-bt-impact-bar]': impactBar,
        '[data-bt-drawer]': drawer,
        '[data-bt-detail]': detail,
        '[data-bt-sim]': sim,
        '[data-bt-sim-toggle]': simToggle,
    }
    sim.parts = { '[data-bt-sim-form]': simForm, '[data-bt-sim-result]': simStrip }
    simForm.elements = Object.fromEntries(['preset', 'event', 'place', 'addressed', 'facts', 'run'].map((n) => [`sim_${n}`, new MockEl('input')]))

    const app = {
        identity: { id: 'nova', name: 'Nova' },
        identities: [{ id: 'nova', name: 'Nova' }, { id: 'atlas', name: 'Atlas' }],
        chat: 'main',
        isDraft: () => false,
    }
    const click = (selector, dataset = {}) => body.onclick({
        target: { closest: (key) => (key === selector ? { dataset, disabled: false, classList: { toggle() {} }, setAttribute() {} } : null) },
    })

    await customizations.open(app, 'tree')
    assert.match(body.innerHTML, /data-bt-share/)
    assert.match(body.innerHTML, /data-bt-import/)

    // Share opens in-place drawer with unified Copy Share + Online Link toggle + Export File
    await click('[data-bt-share]')
    await new Promise((r) => setTimeout(r, 15))
    assert.match(detail.innerHTML, /data-bt-op-panel="share"/)
    assert.match(detail.innerHTML, /data-sh-primary/)
    assert.match(detail.innerHTML, /data-sh-link/)
    assert.match(detail.innerHTML, /data-sh-dl/)
    assert.match(canvasHost.innerHTML, /data-st-impact="share"/)

    // Import opens in-place drawer with 2 tabs (Other tree | Share / File) + unified Preview button
    await click('[data-bt-import]')
    assert.match(detail.innerHTML, /data-bt-op-panel="import"/)
    assert.match(detail.innerHTML, /data-imp-mode="identity"/)
    assert.match(detail.innerHTML, /data-imp-mode="input"/)
    assert.doesNotMatch(detail.innerHTML, /data-imp-mode="branch"/)
    assert.match(detail.innerHTML, /data-imp-load/)
    await click('[data-imp-load]')
    await new Promise((r) => setTimeout(r, 15))
    assert.match(detail.innerHTML, /data-imp-target/)
    assert.match(detail.innerHTML, /data-imp-toggle="research_ops"/)
    assert.match(detail.innerHTML, /data-imp-apply/)
    assert.match(canvasHost.innerHTML, /data-st-impact="import"/)
    assert.match(impactBar.innerHTML, /st-imp-text/)
    assert.doesNotMatch(impactBar.innerHTML, /data-imp-apply/)

    // Switch to List (3-pane) view -> impact preview syncs naturally across views without duplicate drawer header
    await click('[data-bt-view]', { btView: 'list' })
    assert.match(body.innerHTML, /class="bt-shell mode-list"/)
    assert.match(body.innerHTML, /bt-detail-pane is-op-mode/)
    assert.match(canvasHost.innerHTML, /data-st-impact="import"/)
    assert.equal(explorer.dataset.stImpact, 'import')

    await click('[data-imp-item-strat]', { impItemStrat: 'rename', impKind: 'node', impName: 'daily_briefing' })
    await new Promise((r) => setTimeout(r, 15))
    const prev2 = requests.filter((r) => r.body?.action === 'merge_preview').at(-1)
    assert.equal(prev2.body.node_strategies.daily_briefing, 'rename')

    // Switching identity cleanly clears active operation mode without leaking preview
    await customizations.open({ ...app, identity: { id: 'atlas', name: 'Atlas' } }, 'tree')
    assert.doesNotMatch(canvasHost.innerHTML, /data-st-impact=/)
    assert.equal(explorer.dataset.stImpact, undefined)

    // Back on Nova, preview and apply import cleanly
    await customizations.open(app, 'tree')
    await click('[data-bt-import]')
    await click('[data-imp-load]')
    await new Promise((r) => setTimeout(r, 15))
    await click('[data-imp-apply]')
    const applyReq = requests.find((r) => r.body?.action === 'merge_apply')
    assert.ok(applyReq)
    assert.equal(applyReq.body.source_identity, 'atlas')
})

test('share/import UI and custom mount badge render cleanly in both EN and ZH', async () => {
    const i18n = await import('./i18n.js')
    const shareUi = await import('./skill_tree_share.js')
    const st = await import('./skill_tree.js')

    const app = { identity: { id: 'nova', name: 'Nova' }, identities: [{ id: 'nova', name: 'Nova' }, { id: 'atlas', name: 'Atlas' }] }
    const bundle = { nodes: [{ name: 'n1' }], skills: [{ name: 's1' }], scrubbed: { hard_invariants_excluded: ['l4'] } }
    const preview = {
        summary: { nodes_add: 1, nodes_conflict: 1, nodes_excluded: 0, skills_add: 1, nodes_protected: 0, total_changes: 2 },
        available_roots: [{ name: 'research_ops', count: 1 }],
        nodes: [
            { name: 'n1', final_name: 'n1', kind: 'leaf', status: 'add', resolved_parent: 'release_ops', do: { inject: {} } },
            { name: 'c1', final_name: 'c1', kind: 'leaf', status: 'conflict', strategy: 'skip', conflict_reason: 'trigger', conflict_with: 'x1', resolved_parent: 'safety' },
        ],
    }
    const layout = st.computeTreeLayout([{ name: 'root', children: [{ name: 'release_ops', custom: true, children: [{ name: 'n1', custom: true, merge_status: 'add' }] }] }])

    i18n.setLanguage('en')
    const enShare = shareUi.renderSharePanelHtml({ scope: shareUi.SCOPE_ALL, includeSkills: true, bundle }, null)
    const enImport = shareUi.renderImportPanelHtml(app, { sourceMode: 'identity', sourceIdentity: 'atlas', defaultStrategy: 'skip', sourceRoot: shareUi.SCOPE_ALL, targetParent: 'release_ops', enableImported: true, activeNode: 'n1', preview }, { situations: [{ name: 'release_ops' }] })
    const enBar = shareUi.renderImpactBarHtml('import', {}, { targetParent: 'release_ops', preview })
    const enSvg = st.renderSkillTreeSvg(layout, { impact: { mode: 'import', phase: 'after', anchorName: 'release_ops', customMount: true } })
    for (const html of [enShare, enImport, enBar, enSvg]) {
        assert.doesNotMatch(html, /[\u4e00-\u9fff]/, 'EN output must not leak Chinese characters')
    }
    assert.match(enShare, /1 node/)
    assert.match(enShare, /1 skill/)
    assert.match(enSvg, /↳ MOUNT/)

    i18n.setLanguage('zh')
    const zhImport = shareUi.renderImportPanelHtml(app, { sourceMode: 'identity', sourceIdentity: 'atlas', defaultStrategy: 'skip', sourceRoot: shareUi.SCOPE_ALL, targetParent: 'release_ops', enableImported: true, activeNode: 'n1', preview }, { situations: [{ name: 'release_ops' }] })
    const zhSvg = st.renderSkillTreeSvg(layout, { impact: { mode: 'import', phase: 'after', anchorName: 'release_ops', customMount: true } })
    assert.match(zhImport, /叶节点/)
    assert.match(zhImport, /注入上下文 · 上下文/)
    assert.match(zhSvg, /↳ 挂载点/)

    // A11y / HTML5 validity checks (Round-2):
    // 1. Source tree selector block uses <div class="bt-op-field">, not <label> wrapping multiple buttons.
    assert.doesNotMatch(enImport, /<label><span>Source tree<\/span>/)
    assert.match(enImport, /<div class="bt-op-field"><span>Source tree<\/span>/)
    // 2. Checkbox and expand trigger are sibling controls (no nested interactive elements inside <button> or role="button").
    assert.doesNotMatch(enImport, /role="button"[^>]*>[\s\S]*?<input type="checkbox"/)
    assert.match(enImport, /<input type="checkbox" class="bt-op-chk"[^>]*>\s*<button type="button" class="bt-op-item-btn" data-imp-expand=/)
})
