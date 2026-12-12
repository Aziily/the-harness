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
                git: { available: true, branch: 'main', head: 'abc1234', clean: true, branches: ['main'], total_commits: 2 },
            })
        }
        if (body?.action === 'export_bundle') {
            return jsonResp({
                format: 'harness.skill_tree.v1',
                source: { identity: 'nova', root_node: body.root_node || null },
                nodes: [{ name: 'research_ops' }, { name: 'paper_digest' }],
                skills: [{ name: 'arxiv_digest' }],
                scrubbed: { hard_invariants_excluded: ['root', 'awake_own'] },
            })
        }
        if (body?.action === 'list_share_ids') {
            return jsonResp({ ok: true, items: [] })
        }
        if (body?.action === 'merge_preview') {
            return jsonResp({
                ok: true,
                source: { kind: 'identity', identity: 'atlas', label: 'Atlas' },
                summary: { nodes_add: 2, nodes_conflict: 1, nodes_same: 0, nodes_protected: 0, skills_add: 1, skills_conflict: 0, total_changes: 3 },
                nodes: [
                    { name: 'research_ops', final_name: 'research_ops', status: 'add', strategy: 'add', resolved_parent: 'awake_own' },
                    { name: 'daily_briefing', final_name: body.node_strategies?.daily_briefing === 'rename' ? 'daily_briefing_imported' : 'daily_briefing', status: 'conflict', strategy: body.node_strategies?.daily_briefing || 'skip', resolved_parent: 'research_ops' },
                ],
                skills: [{ name: 'arxiv_digest', final_name: 'arxiv_digest', status: 'add', strategy: 'add' }],
                preview_tree: sampleTree,
            })
        }
        if (body?.action === 'merge_apply') {
            return jsonResp({ ok: true, applied: { nodes_added: ['research_ops'], nodes_updated: [], nodes_renamed: [], skills_added: ['arxiv_digest'], skills_updated: [], skills_renamed: [] } })
        }
        if (body?.action === 'compress_candidates') {
            return jsonResp({ ok: true, candidates: [{ root_node: 'research_ops', about: 'Research paper triage', total_nodes: 3, nodes_saved: 2, referenced_skills: ['arxiv_digest'] }], compressed: [] })
        }
        if (body?.action === 'compress_preview') {
            return jsonResp({ ok: true, before_count: 3, after_count: 1, nodes_saved: 2, skill_name: 'research_ops_bundle', folded_nodes: ['research_ops', 'paper_digest', 'daily_briefing'], composed_when: { event: 'feed.arxiv' }, skill_md: '# research_ops_bundle' })
        }
        if (body?.action === 'compress_apply') {
            return jsonResp({ ok: true, compressed: { node: 'research_ops', before_count: 3, after_count: 1 } })
        }
    }
    return jsonResp({})
}

const skillTree = await import('./skill_tree.js')
const customizations = await import('./customizations.js')

test('renderSkillTreeSvg overlays alternating Share, Import, and Compress impact states in-place', () => {
    const layout = skillTree.computeTreeLayout(sampleTree, { layout: 'radial' })

    const shareSvg = skillTree.renderSkillTreeSvg(layout, {
        impact: { mode: 'share', phase: 'scope', shareSet: new Set(['research_ops', 'paper_digest']) },
    })
    assert.match(shareSvg, /data-st-impact="share" data-st-phase="scope"/)
    assert.match(shareSvg, /st-share-in/)
    assert.match(shareSvg, /st-share-out/)

    const importSvg = skillTree.renderSkillTreeSvg(layout, {
        impact: { mode: 'import', phase: 'after' },
    })
    assert.match(importSvg, /data-st-impact="import" data-st-phase="after"/)
    assert.match(importSvg, /st-imp-add/)
    assert.match(importSvg, /st-imp-conflict/)
    assert.match(importSvg, /st-imp-pill is-add/)

    const compressSvg = skillTree.renderSkillTreeSvg(layout, {
        impact: {
            mode: 'compress',
            phase: 'before',
            foldRoot: 'research_ops',
            foldSet: new Set(['research_ops', 'paper_digest', 'daily_briefing']),
            beforeCount: 3,
        },
    })
    assert.match(compressSvg, /data-st-impact="compress" data-st-phase="before"/)
    assert.match(compressSvg, /st-fold-target/)
    assert.match(compressSvg, /st-fold-child/)
    assert.match(compressSvg, /--fold-dx:/)
    assert.match(compressSvg, /--fold-dy:/)
    assert.match(compressSvg, /st-node-inner/)
    assert.match(compressSvg, /st-fold-edge/)
})

test('Behavior Tree runs Share, Import, and Compress in-place inside drawer and syncs across views', async () => {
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
    assert.match(body.innerHTML, /data-bt-compress/)

    // Import opens inside right drawer and overlays live SVG canvas without noisy preview toggle buttons
    await click('[data-bt-import]')
    await new Promise((r) => setTimeout(r, 15))
    assert.match(detail.innerHTML, /data-bt-op-panel="import"/)
    assert.match(canvasHost.innerHTML, /data-st-impact="import"/)
    assert.match(impactBar.innerHTML, /data-imp-apply/)
    assert.doesNotMatch(impactBar.innerHTML, /data-mg-anim-toggle|data-mg-phase-set/)

    // Override conflict strategy -> re-previews, then apply import
    await click('[data-imp-item-strat]', { impItemStrat: 'rename', impKind: 'node', impName: 'daily_briefing' })
    await new Promise((r) => setTimeout(r, 15))
    const prev2 = requests.filter((r) => r.body?.action === 'merge_preview').at(-1)
    assert.equal(prev2.body.node_strategies.daily_briefing, 'rename')

    await click('[data-imp-apply]')
    const applyReq = requests.find((r) => r.body?.action === 'merge_apply')
    assert.ok(applyReq)
    assert.equal(applyReq.body.source_identity, 'atlas')

    // Compress scans candidates, previews morph vectors on SVG canvas, and applies
    await click('[data-bt-compress]')
    await new Promise((r) => setTimeout(r, 15))
    assert.match(detail.innerHTML, /data-bt-op-panel="compress"/)
    assert.match(canvasHost.innerHTML, /data-st-impact="compress"/)
    assert.match(impactBar.innerHTML, /data-cmp-apply/)

    // Switching to Outline (list) view keeps the horizontal mind-map canvas visible and synchronized
    await click('[data-bt-view]', { btView: 'list' })
    assert.match(body.innerHTML, /class="bt-shell mode-list"/)
    assert.match(body.innerHTML, /<div class="bt-stage">/)
    assert.match(canvasHost.innerHTML, /data-st-impact="compress"/)
    assert.equal(explorer.dataset.stImpact, 'compress')

    // Switching identities cleanly resets active tree operation state without leaking previews
    const otherApp = {
        ...app,
        identity: { id: 'atlas', name: 'Atlas' },
    }
    await customizations.open(otherApp, 'tree')
    assert.doesNotMatch(canvasHost.innerHTML, /data-st-impact=/)
    assert.equal(explorer.dataset.stImpact, undefined)

    // Switch back to canvas view and verify closing drawer exits preview cleanly
    await customizations.open(app, 'tree')
    await click('[data-bt-view]', { btView: 'canvas' })
    await click('[data-bt-compress]')
    await new Promise((r) => setTimeout(r, 15))
    assert.match(canvasHost.innerHTML, /data-st-impact="compress"/)
    await click('[data-bt-drawer-close]')
    assert.doesNotMatch(canvasHost.innerHTML, /data-st-impact=/)
})
