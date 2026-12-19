import assert from 'node:assert/strict'
import test from 'node:test'
import { historyCommits, snapshotDimensions } from './skill_tree_history.js'

globalThis.document ??= { documentElement: { lang: 'en' } }
globalThis.localStorage ??= { getItem: () => null, setItem() {}, removeItem() {} }

const { setLanguage } = await import('./i18n.js')
setLanguage('en')

const {
    TREE_LAYOUTS,
    classifyAtom,
    computeTreeLayout,
    computeUpwardLayout,
    computeAnchoredViewport,
    computeTreeSummary,
    formatAgentStateChips,
    ancestorSetOf,
    displayNodeLabel,
    deriveProbeFromWhen,
    collectTreeProbes,
    defaultCollapsedSet,
    projectSkillTree,
    renderSkillTreeSvg,
} = await import('./skill_tree.js')

const sampleTree = [
    {
        name: 'root',
        kind: 'parallel',
        invariant: 'hard',
        core: true,
        custom: false,
        enabled: true,
        label: { zh: '行为树根', en: 'Behavior tree root' },
        children: [
            {
                name: 'safety',
                kind: 'selector',
                invariant: 'hard',
                core: true,
                custom: false,
                enabled: true,
                label: { zh: '安全门控', en: 'Safety guardrails' },
                children: [
                    { name: 'desktop_yield', kind: 'leaf', invariant: 'hard', core: true, custom: false, enabled: true, uses: 12, when: { all: [{ fact: 'working_in', has: 'desktop' }, { fact: 'owner_active', is: true }] }, do: { stop: true } },
                    { name: 'approval_waiting', kind: 'leaf', invariant: 'hard', core: true, custom: false, enabled: true, uses: 4, when: { event: 'approval.waiting' }, do: { remind: 'ok' } },
                ],
            },
            {
                name: 'context_assembly',
                kind: 'parallel',
                invariant: 'soft',
                core: false,
                custom: false,
                enabled: true,
                label: { zh: '上下文装配', en: 'Context assembly' },
                children: [
                    { name: 'ctx_ship_pr', kind: 'leaf', invariant: 'soft', custom: true, enabled: true, uses: 156, lit: true, when: { action: 'ship_pr' }, do: { inject: { memory: ['rule_a', 'rule_b'] } } },
                    { name: 'ctx_develop_ui', kind: 'leaf', invariant: 'soft', custom: true, enabled: true, uses: 20, when: { action: 'develop_ui' }, do: { inject: { memory: ['ui'] } } },
                ],
            },
            {
                name: 'dispatch',
                kind: 'selector',
                invariant: 'hard',
                core: true,
                custom: false,
                enabled: true,
                label: { zh: '事件分发', en: 'Event dispatch' },
                children: [
                    { name: 'ignore_folder_noise', kind: 'leaf', invariant: 'soft', custom: true, enabled: true, uses: 138, when: { event: 'folder.changed', place: 'harness-policy' }, do: { nothing: true } },
                    { name: 'daily_git_sync_skill', kind: 'leaf', invariant: 'soft', custom: true, enabled: true, uses: 6, about: 'daily harness-policy git sync calendar block due -> run git_sync_and_cleanup at zero model cost', decorator: { cooldown: 3600 }, when: { event: 'calendar.due', match: { by: 'agent', id: 'c20ffcd02' } }, do: { skill: 'git_sync_and_cleanup' } },
                    { name: 'muted_leaf', kind: 'leaf', invariant: 'soft', custom: true, enabled: false, uses: 0, do: { wake: true } },
                ],
            },
        ],
    },
]

test('classifyAtom maps every node strictly by mathematical sort (3 combinators + 6 leaves)', () => {
    assert.deepEqual(classifyAtom({ name: 'root', kind: 'parallel', children: [] }), { atom: 'parallel', isComposite: true, ordered: false })
    assert.deepEqual(classifyAtom({ name: 's', kind: 'selector', children: [] }), { atom: 'selector', isComposite: true, ordered: true })
    assert.deepEqual(classifyAtom({ name: 'q', kind: 'sequence', children: [] }), { atom: 'sequence', isComposite: true, ordered: true })
    assert.deepEqual(classifyAtom({ name: 'a', kind: 'leaf', do: { inject: { memory: ['x'] } } }), { atom: 'inject', isComposite: false, ordered: false })
    assert.deepEqual(classifyAtom({ name: 'b', kind: 'leaf', do: { skill: 'sync' } }), { atom: 'skill', isComposite: false, ordered: false })
    assert.deepEqual(classifyAtom({ name: 'c', kind: 'leaf', do: { wake: true } }), { atom: 'wake', isComposite: false, ordered: false })
    assert.deepEqual(classifyAtom({ name: 'd', kind: 'leaf', do: { nothing: true } }), { atom: 'nothing', isComposite: false, ordered: false })
    assert.deepEqual(classifyAtom({ name: 'e', kind: 'leaf', do: { stop: true } }), { atom: 'stop', isComposite: false, ordered: false })
    assert.deepEqual(classifyAtom({ name: 'f', kind: 'leaf', do: { remind: 'hi' } }), { atom: 'remind', isComposite: false, ordered: false })
})

test('computeTreeLayout supports all 4 isomorphic layouts with zero overlaps even at 79 expanded nodes', () => {
    // Build a realistic 79-node tree
    const bigTree = [{
        name: 'root',
        kind: 'parallel',
        children: [
            { name: 'b0', kind: 'selector', children: Array.from({ length: 4 }, (_, i) => ({ name: `s_${i}`, kind: 'leaf', do: { stop: true } })) },
            {
                name: 'b1',
                kind: 'parallel',
                children: [
                    ...Array.from({ length: 14 }, (_, i) => ({ name: `c_${i}`, kind: 'leaf', do: { inject: { memory: ['m'] } } })),
                    ...Array.from({ length: 6 }, (_, i) => ({
                        name: `cg_${i}`,
                        kind: 'parallel',
                        custom: true,
                        children: [
                            { name: `cg_${i}_1`, kind: 'leaf', custom: true, do: { inject: { memory: ['a'] } } },
                            { name: `cg_${i}_2`, kind: 'leaf', custom: true, do: { inject: { memory: ['b'] } } },
                        ],
                    })),
                ],
            },
            {
                name: 'b2',
                kind: 'selector',
                children: [
                    ...Array.from({ length: 8 }, (_, i) => ({ name: `d_${i}`, kind: 'leaf', do: { wake: true } })),
                    {
                        name: 'd_sub',
                        kind: 'selector',
                        children: Array.from({ length: 24 }, (_, i) => ({ name: `dr_${i}`, kind: 'leaf', custom: true, do: { nothing: true } })),
                    },
                ],
            },
            { name: 'b3', kind: 'parallel', children: Array.from({ length: 5 }, (_, i) => ({ name: `m_${i}`, kind: 'leaf', do: { skill: `s${i}` } })) },
        ],
    }]

    for (const mode of TREE_LAYOUTS) {
        const layout = computeTreeLayout(bigTree, { layout: mode })
        assert.equal(layout.layoutMode, mode)
        assert.equal(layout.nodes.length, 79)
        assert.equal(layout.edges.length, 78)

        // Verify orientation invariants
        const root = layout.byName.get('root')
        const leaf = layout.byName.get('s_0')
        if (mode === 'up') assert.ok(root.y > leaf.y, 'upward: root sits below leaf')
        if (mode === 'down') assert.ok(root.y < leaf.y, 'downward: root sits above leaf')
        if (mode === 'right') assert.ok(root.x < leaf.x, 'rightward: root sits left of leaf')

        // Every pair of nodes maintains non-overlapping center distance
        for (let i = 0; i < layout.nodes.length; i++) {
            for (let j = i + 1; j < layout.nodes.length; j++) {
                const a = layout.nodes[i], b = layout.nodes[j]
                const dist = Math.hypot(a.x - b.x, a.y - b.y)
                assert.ok(dist >= a.r + b.r + 4, `${mode}: nodes ${a.name} and ${b.name} overlap (dist=${dist.toFixed(1)})`)
            }
        }
        // All edges are cubic Beziers
        for (const edge of layout.edges) {
            assert.match(edge.d, /^M [\d.]+ [\d.]+ C [\d.]+ [\d.]+, [\d.]+ [\d.]+, [\d.]+ [\d.]+$/)
        }
    }

    // Default layout is radial (first entry in TREE_LAYOUTS)
    assert.equal(TREE_LAYOUTS[0], 'radial')
    assert.equal(computeTreeLayout(sampleTree).layoutMode, 'radial')

    // High-fanout directional layouts wrap across multiple depth rows with compact aspect ratio,
    // while Radial preserves clean concentric per-depth rings with generous non-overlapping spacing
    const upBig = computeTreeLayout(bigTree, { layout: 'up' })
    const upYs = new Set(Array.from({ length: 12 }, (_, i) => upBig.byName.get(`c_${i}`).y))
    assert.ok(upYs.size >= 2, `expected >= 2 wrapped Y rows in upward layout, got ${upYs.size}`)
    assert.ok(upBig.width < 3500, `contour-packed upward layout should stay compact (got width=${upBig.width})`)

    const rightBig = computeTreeLayout(bigTree, { layout: 'right' })
    const rightXs = new Set(Array.from({ length: 12 }, (_, i) => rightBig.byName.get(`c_${i}`).x))
    assert.ok(rightXs.size >= 2, `expected >= 2 wrapped X columns in rightward layout, got ${rightXs.size}`)

    const radBig = computeTreeLayout(bigTree, { layout: 'radial' })
    const radCenter = radBig.rootCenter
    const radRadii = new Set(Array.from({ length: 12 }, (_, i) => {
        const n = radBig.byName.get(`c_${i}`)
        return Math.round(Math.hypot(n.x - radCenter.x, n.y - radCenter.y))
    }))
    assert.equal(radRadii.size, 1, `expected clean single concentric ring per depth in radial layout, got ${radRadii.size}`)

    // Empty tree fallback
    const emptyL = computeUpwardLayout([])
    assert.equal(emptyL.nodes.length, 0)
    assert.equal(emptyL.viewBox, '0 0 960 540')
})

test('computeAnchoredViewport locks expanded node screen pixel with zero zoom drift in 1:1 CSS pixels', () => {
    const collapsed = new Set(['dispatch'])
    const projBefore = projectSkillTree(sampleTree, { focusMode: 'all', collapsed })
    const layoutBefore = computeTreeLayout(projBefore.nodes, { layout: 'radial' })
    const projAfter = projectSkillTree(sampleTree, { focusMode: 'all', collapsed: new Set() })
    const layoutAfter = computeTreeLayout(projAfter.nodes, { layout: 'radial' })

    const prevState = { scale: 1.15, tx: -40, ty: 25 }
    const nextState = computeAnchoredViewport(layoutBefore, layoutAfter, prevState, 'dispatch')
    assert.ok(nextState)

    const toScreen = (l, st, name) => {
        const item = l.byName.get(name)
        return {
            sx: st.tx + item.x * st.scale,
            sy: st.ty + item.y * st.scale,
            screenZoom: st.scale,
        }
    }
    const beforePt = toScreen(layoutBefore, prevState, 'dispatch')
    const afterPt = toScreen(layoutAfter, nextState, 'dispatch')
    assert.ok(Math.abs(afterPt.sx - beforePt.sx) < 0.01, `anchor X drifted: ${beforePt.sx} -> ${afterPt.sx}`)
    assert.ok(Math.abs(afterPt.sy - beforePt.sy) < 0.01, `anchor Y drifted: ${beforePt.sy} -> ${afterPt.sy}`)
    assert.equal(afterPt.screenZoom, prevState.scale, 'visual screen zoom must not drift on expand')
})

test('displayNodeLabel derives crisp short titles without dumping long about prose or hardcoding domain planes', () => {
    setLanguage('en')
    // Respects explicit engine i18n label when present
    assert.equal(displayNodeLabel({ name: 'safety', label: { zh: '安全门控', en: 'Safety guardrails' } }, 1), 'Safety guardrails')
    // Respects explicit user title
    assert.equal(displayNodeLabel({ name: 'daily_git_sync_skill', title: '每日同步', about: 'very long sentence -> action' }, 2), '每日同步')
    // Never dumps long "condition -> answer" `about` prose onto canvas/list rows
    assert.equal(
        displayNodeLabel({
            name: 'daily_git_sync_skill',
            kind: 'leaf',
            about: 'daily harness-policy git sync calendar block due -> run git_sync_and_cleanup at zero model cost',
            do: { skill: 'git_sync_and_cleanup' },
        }, 2),
        'daily git sync',
    )
    assert.equal(
        displayNodeLabel({
            name: 'ship_pr_harness_policy',
            kind: 'leaf',
            about: 'harness-policy -> mount git/PR rules, verify cmds, and 29 long invariant documents',
            do: { inject: { memory: ['a'] } },
        }, 2),
        'ship pr',
    )
    assert.equal(displayNodeLabel({ name: 'ctx_ship_pr', about: 'ship_pr -> stack rules' }, 2), 'ship pr')
})

test('deriveProbeFromWhen & collectTreeProbes synthesize dynamic dry-run probes from any tree AST', () => {
    const p1 = deriveProbeFromWhen({ all: [{ fact: 'working_in', has: 'desktop' }, { fact: 'owner_active', is: true }] })
    assert.equal(p1.event, null)
    assert.deepEqual(p1.facts, { working_in: ['desktop'], owner_active: true })

    const p2 = deriveProbeFromWhen({ event: 'calendar.due', match: { by: 'agent', id: 'c20ffcd02' } })
    assert.deepEqual(p2.event, { kind: 'calendar.due', by: 'agent', id: 'c20ffcd02' })

    const p3 = deriveProbeFromWhen({ all: [{ fact: 'chat_place', is: 'harness-policy' }, { action: 'ship_pr' }] })
    assert.deepEqual(p3.action_desc, { kind: 'ship_pr', name: 'ship_pr' })
    assert.deepEqual(p3.facts, { chat_place: 'harness-policy' })

    const probes = collectTreeProbes(sampleTree)
    assert.ok(probes.some((p) => p.event === 'folder.changed' && p.place === 'harness-policy'))
    assert.ok(probes.some((p) => p.action_desc?.kind === 'ship_pr'))
    assert.ok(probes.some((p) => p.event === 'calendar.due'))
})

test('computeTreeSummary prefers API summary and accurately falls back when absent', () => {
    const fallback = computeTreeSummary(sampleTree, null, { total_commits: 42 })
    assert.equal(fallback.total, 11)
    assert.equal(fallback.enabled, 10)
    assert.equal(fallback.custom, 5)
    assert.equal(fallback.hard, 5)
    assert.equal(fallback.leaves, 7)
    assert.equal(fallback.active_lit, 1)
    assert.equal(fallback.total_uses, 12 + 4 + 156 + 20 + 138 + 6)
    assert.equal(fallback.commits, 42)

    const fromApi = computeTreeSummary(sampleTree, { total: 79, enabled: 78, custom: 32, hard: 14, leaves: 60, active_lit: 3, total_uses: 999 }, { total_commits: 148 })
    assert.equal(fromApi.total, 79)
    assert.equal(fromApi.custom, 32)
    assert.equal(fromApi.commits, 148)
})

test('renderSkillTreeSvg encodes combinators as circles, leaves as squircles, order indices only on ordered combinators, tick highlights, and escapes XSS', () => {
    const xssTree = [
        {
            name: 'root',
            kind: 'parallel',
            children: [
                { name: 'evil_<img src=x onerror=alert(1)>', kind: 'leaf', custom: true, uses: 5, do: { nothing: true } },
            ],
        },
    ]
    const xssSvg = renderSkillTreeSvg(computeUpwardLayout(xssTree))
    assert.doesNotMatch(xssSvg, /<img src=x/)
    assert.match(xssSvg, /&lt;img src=x/)

    const layout = computeUpwardLayout(sampleTree)
    // Order numerals exist ONLY on ordered combinators (selector/sequence), NEVER on parallel
    const dispatchEdges = layout.edges.filter((e) => e.from === 'dispatch')
    assert.deepEqual(dispatchEdges.map((e) => e.order), [1, 2, 3])
    const parallelEdges = layout.edges.filter((e) => e.from === 'context_assembly')
    assert.deepEqual(parallelEdges.map((e) => e.order), [null, null])

    const ancestors = ancestorSetOf(sampleTree, 'ctx_ship_pr')
    assert.deepEqual([...ancestors], ['root', 'context_assembly', 'ctx_ship_pr'])

    const svg = renderSkillTreeSvg(layout, {
        selectedName: 'ctx_ship_pr',
        ancestors,
        simPathSet: new Set(['root', 'dispatch', 'ignore_folder_noise']),
        simHitName: 'ignore_folder_noise',
        simCtxSet: new Set(['ctx_ship_pr']),
        query: 'ship',
    })
    // Combinator uses <circle class="st-core">, Leaf uses <rect class="st-core">
    assert.match(svg, /data-bt-sel="dispatch"[^>]*>[\s\S]*?<circle class="st-core"/)
    assert.match(svg, /data-bt-sel="ctx_ship_pr"[^>]*>[\s\S]*?<rect class="st-core"/)
    // Unary guard diamond, cooldown badge, and resource slot badge
    assert.match(svg, /class="st-gate"/)
    assert.match(svg, /class="st-cool"/)
    assert.match(svg, /class="st-res"[\s\S]*?\+2/)
    assert.match(svg, /class="st-res"[\s\S]*?prog/)
    // Simulation signal highlights & dimming
    assert.match(svg, /class="st-node[^"]*on[^"]*sim-ctx[^"]*q-hit"[^>]*data-bt-sel="ctx_ship_pr"/)
    assert.match(svg, /class="st-node[^"]*sim-path[^"]*sim-hit[^"]*"[^>]*data-bt-sel="ignore_folder_noise"/)
    assert.match(svg, /class="st-edge[^"]*sim-path[^"]*"[^>]*data-edge="dispatch:ignore_folder_noise"/)
    assert.match(svg, /class="st-node[^"]*sim-dim[^"]*muted"[^>]*data-bt-sel="desktop_yield"/)
})

test('projectSkillTree applies Learned figure-ground separation, DOITree collapse, and Simulate reveal', () => {
    const largeTree = [
        {
            name: 'root',
            kind: 'parallel',
            children: [
                {
                    name: 'safety',
                    kind: 'selector',
                    children: [
                        { name: 's1', kind: 'leaf', custom: false, do: { stop: true } },
                        { name: 's2', kind: 'leaf', custom: false, do: { remind: 'a' } },
                    ],
                },
                {
                    name: 'context_assembly',
                    kind: 'parallel',
                    children: [
                        ...Array.from({ length: 10 }, (_, i) => ({
                            name: `builtin_ctx_${i}`,
                            kind: 'leaf',
                            custom: false,
                            do: { inject: { text: 'x' } },
                        })),
                        ...Array.from({ length: 6 }, (_, i) => ({
                            name: `ctx_skill_${i}`,
                            kind: 'parallel',
                            custom: true,
                            children: [
                                { name: `ctx_skill_${i}_a`, kind: 'leaf', custom: true, uses: 5, do: { inject: { memory: ['a'] } } },
                                { name: `ctx_skill_${i}_b`, kind: 'leaf', custom: true, uses: 3, do: { inject: { memory: ['b'] } } },
                            ],
                        })),
                    ],
                },
                {
                    name: 'dispatch',
                    kind: 'selector',
                    children: [
                        { name: 'owner_message', kind: 'leaf', custom: false, do: { wake: true } },
                        {
                            name: 'awake_own',
                            kind: 'selector',
                            custom: false,
                            children: [
                                { name: 'daily_sync', kind: 'leaf', custom: true, uses: 4, do: { skill: 'sync' } },
                                {
                                    name: 'paced_own',
                                    kind: 'selector',
                                    custom: false,
                                    children: [
                                        { name: 'ignore_noise', kind: 'leaf', custom: true, uses: 12, do: { nothing: true } },
                                    ],
                                },
                            ],
                        },
                    ],
                },
            ],
        },
    ]

    assert.equal(defaultCollapsedSet(sampleTree, { focusMode: 'all' }).size, 0)

    const collapsed = defaultCollapsedSet(largeTree, { focusMode: 'learned' })
    assert.ok(collapsed.has('ctx_skill_0'))
    assert.ok(collapsed.has('paced_own'))
    assert.ok(!collapsed.has('awake_own'))

    const proj = projectSkillTree(largeTree, { focusMode: 'learned', collapsed })
    assert.equal(proj.learnedActive, true)
    const layout = computeUpwardLayout(proj.nodes)
    assert.equal(layout.byName.has('s1'), false)
    assert.equal(layout.byName.has('builtin_ctx_0'), false)
    assert.equal(layout.byName.get('safety').hiddenCoreCount, 2)
    assert.equal(layout.byName.get('context_assembly').hiddenCoreCount, 10)
    assert.equal(layout.byName.get('ctx_skill_0').isCollapsed, true)
    assert.equal(layout.byName.get('ctx_skill_0').hiddenCount, 2)
    assert.equal(layout.byName.get('awake_own').isSkeleton, true)
    assert.equal(layout.byName.get('daily_sync').isSkeleton, false)

    const svg = renderSkillTreeSvg(layout)
    assert.match(svg, /data-bt-fold="ctx_skill_0"/)
    assert.match(svg, /data-bt-core-toggle="safety"/)
    assert.match(svg, /\+2 core/)

    const projSafetyCore = projectSkillTree(largeTree, {
        focusMode: 'learned',
        collapsed,
        expandedCore: new Set(['safety']),
    })
    const layoutSafety = computeUpwardLayout(projSafetyCore.nodes)
    assert.equal(layoutSafety.byName.has('s1'), true)
    assert.equal(layoutSafety.byName.has('builtin_ctx_0'), false)

    const projSim = projectSkillTree(largeTree, {
        focusMode: 'learned',
        collapsed,
        forceVisible: new Set(['root', 'dispatch', 'awake_own', 'paced_own', 'ignore_noise']),
    })
    const layoutSim = computeUpwardLayout(projSim.nodes)
    assert.equal(layoutSim.byName.has('ignore_noise'), true)
    const simSvg = renderSkillTreeSvg(layoutSim, {
        simPathSet: new Set(['root', 'dispatch', 'awake_own', 'paced_own', 'ignore_noise']),
        simHitName: 'ignore_noise',
    })
    assert.match(simSvg, /class="st-node[^"]*sim-hit[^"]*"[^>]*data-bt-sel="ignore_noise"/)
    assert.match(simSvg, /class="st-node[^"]*sim-dim[^"]*"[^>]*data-bt-sel="ctx_skill_0"/)
})

test('radial layout enforces uniform depth-normalized radial steps across unbalanced trees', () => {
    const skewedTree = [{
        name: 'root',
        kind: 'parallel',
        children: [
            { name: 'safety', kind: 'selector', children: Array.from({ length: 4 }, (_, i) => ({ name: `sf_${i}`, kind: 'leaf', do: { stop: true } })) },
            {
                name: 'context_assembly',
                kind: 'parallel',
                children: [
                    ...Array.from({ length: 13 }, (_, i) => ({ name: `ctx_${i}`, kind: 'leaf', do: { inject: { memory: ['m'] } } })),
                    ...Array.from({ length: 7 }, (_, i) => ({
                        name: `grp_${i}`,
                        kind: 'parallel',
                        custom: true,
                        children: [
                            { name: `grp_${i}_a`, kind: 'leaf', custom: true, do: { inject: { memory: ['a'] } } },
                            { name: `grp_${i}_b`, kind: 'leaf', custom: true, do: { inject: { memory: ['b'] } } },
                        ],
                    })),
                ],
            },
            {
                name: 'dispatch',
                kind: 'selector',
                children: [
                    ...Array.from({ length: 4 }, (_, i) => ({ name: `dl_${i}`, kind: 'leaf', do: { wake: true } })),
                    {
                        name: 'awake_own',
                        kind: 'selector',
                        children: [
                            ...Array.from({ length: 9 }, (_, i) => ({ name: `aw_${i}`, kind: 'leaf', do: { wake: true } })),
                            {
                                name: 'paced_own',
                                kind: 'selector',
                                children: Array.from({ length: 8 }, (_, i) => ({ name: `pc_${i}`, kind: 'leaf', do: { nothing: true } })),
                            },
                        ],
                    },
                ],
            },
            {
                name: 'self_maintenance',
                kind: 'parallel',
                children: [
                    { name: 'compact', kind: 'leaf', do: { skill: 'compact' } },
                    {
                        name: 'consolidate',
                        kind: 'parallel',
                        children: Array.from({ length: 3 }, (_, i) => ({ name: `mc_${i}`, kind: 'leaf', do: { skill: `s${i}` } })),
                    },
                ],
            },
        ],
    }]

    const layout = computeTreeLayout(skewedTree, { layout: 'radial' })
    const rc = layout.rootCenter
    const depthRadii = new Map()
    for (const n of layout.nodes) {
        const r = Math.hypot(n.x - rc.x, n.y - rc.y)
        if (!depthRadii.has(n.depth)) depthRadii.set(n.depth, [])
        depthRadii.get(n.depth).push(r)
    }

    const avgR = []
    for (let d = 0; d <= layout.maxDepth; d++) {
        const list = depthRadii.get(d) || [0]
        const mean = list.reduce((a, b) => a + b, 0) / list.length
        avgR.push(mean)
        for (const r of list) {
            assert.ok(Math.abs(r - mean) < 2.0, `depth ${d} nodes must share one concentric ring (got ${r} vs ${mean})`)
        }
    }

    const steps = []
    for (let d = 1; d < avgR.length; d++) steps.push(avgR[d] - avgR[d - 1])
    const minStep = Math.min(...steps)
    const maxStep = Math.max(...steps)
    assert.ok(maxStep / minStep <= 1.05, `radial ring steps must be uniform (got steps=[${steps.map((s) => s.toFixed(1)).join(', ')}], ratio=${(maxStep / minStep).toFixed(2)})`)
    assert.ok(avgR[2] < 900, `depth-2 radius must not bloat from depth-blind leaf weights (got R2=${avgR[2].toFixed(1)})`)
})

test('Git history keeps validated commit IDs and deduplicates changed nodes', () => {
    const sha = 'a'.repeat(40)
    const message = '<b>subject is text</b>'
    assert.deepEqual(historyCommits([
        null,
        { sha: '--no-index' },
        { sha, message, date: '2026-12-12 09:20:00 +0000', nodes: ['root', 'root', null, '', 'removed'] },
        { sha },
    ]), [{ sha, message, date: '2026-12-12', nodes: ['root', 'removed'] }])
    assert.deepEqual(historyCommits(null), [])
})

test('Git selection reveals folded nodes and draws a ring only on extant changed nodes', () => {
    const changedNodes = new Set(['ctx_develop_ui', 'removed'])
    const { nodes } = projectSkillTree(sampleTree, {
        collapsed: new Set(['root', 'context_assembly']),
        focusMode: 'learned',
        forceVisible: changedNodes,
    })
    const layout = computeTreeLayout(nodes)
    assert.ok(layout.byName.has('ctx_develop_ui'))
    assert.ok(!layout.byName.has('removed'))
    const svg = renderSkillTreeSvg(layout, { changedNodes })
    assert.equal((svg.match(/class="st-history-ring"/g) || []).length, 1)
    assert.match(svg, /data-bt-node="ctx_develop_ui"[^>]+>\s*<title>[^<]*<\/title>\s*<circle class="st-history-ring"/)
    assert.doesNotMatch(renderSkillTreeSvg(layout), /st-history-ring/)
})

test('snapshot dimensions pad the whole projection and bound raster allocation', () => {
    assert.deepEqual(snapshotDimensions({ x: -10, y: 6, width: 200, height: 100 }), {
        viewBox: '-34 -18 248 148', width: 248, height: 148, pngWidth: 496, pngHeight: 296,
    })
    const large = snapshotDimensions({ x: 0, y: 0, width: 5000, height: 4500 })
    assert.ok(large.pngWidth <= 4096)
    assert.ok(large.pngWidth * large.pngHeight <= 8_000_000)
    assert.throws(() => snapshotDimensions({ x: 0, y: 0, width: 0, height: 50 }), /Empty snapshot/)
})

test('formatAgentStateChips renders SSOT health, maintenance, body, and optional world in en/zh', () => {
    const sampleState = {
        health: { wake_value_ratio: 0.8, zero_llm_ratio: 0.75 },
        maintenance: {
            valuable_wakes: 4,
            wasted_wakes: 1,
            context_gap_wakes: 0,
            blank_maintenance_runs: 5,
            oneshot_solidified: 2,
            counterexample_splits: 1,
        },
        body: { mood: 'calm', activity: 'idle', gesture: 'rest' },
        world: { version: 12, entities_count: 4, collisions_count: 2 },
    }
    setLanguage('en')
    const enChips = formatAgentStateChips(sampleState)
    assert.deepEqual(enChips, [
        'Valuable wakes 80% (4/5)',
        '0-LLM 75%',
        'Blank 5 · Solidified 2 · Splits 1',
        'Body calm · idle',
        'World v12 · 4 entities · 2 collisions',
    ])

    // Graceful degradation when optional `world` is absent
    const noWorld = { ...sampleState }
    delete noWorld.world
    assert.deepEqual(formatAgentStateChips(noWorld), enChips.slice(0, 4))

    setLanguage('zh')
    const zhChips = formatAgentStateChips(sampleState)
    assert.deepEqual(zhChips, [
        '有效唤醒 80% (4/5)',
        '免模型 75%',
        '白模 5 · 固化 2 · 拆细 1',
        '身体 calm · idle',
        '世界 v12 · 4 实体 · 2 碰撞',
    ])
    assert.deepEqual(formatAgentStateChips(null), [])
    setLanguage('en')
})
