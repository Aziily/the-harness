// First-principles Atomic Behavior Tree visualization engine:
//   - Strict mathematical typing (3 Combinator circles: Selector/Sequence/Parallel;
//     6 Leaf squircles: inject/skill/wake/nothing/stop/remind; unary guard/cooldown modifiers)
//   - Bijective visual encoding: shape/glyph encodes node type, monochrome at rest,
//     color strictly reserved for live Tick / Simulate signal state
//   - 4 zero-overlap isomorphic layout projections: up (bottom-up growth), radial, down, right
//   - Anchor-preserving pan/zoom viewport (fold/unfold locks node pixel without resetting zoom)
//   - Dynamic AST probe synthesis (deriveProbeFromWhen / collectTreeProbes) for zero-hardcoding Simulate
import { esc, tt, treeNodeLabel } from './i18n.js'

export const TREE_LAYOUTS = ['radial', 'up', 'down', 'right']

const ATOM_ICONS = {
    selector: '<path class="st-glyph" d="M -2.5 -3 A 2.5 2.5 0 1 1 1.2 -0.8 C 0.4 -0.4 0 0.2 0 1 V 1.6" /><circle class="st-glyph-dot" cx="0" cy="4.4" r="0.9" />',
    sequence: '<path class="st-glyph" d="M -5.5 0 H 5.5 M 1.5 -4 L 5.5 0 L 1.5 4" />',
    parallel: '<path class="st-glyph" d="M -4 -4 H 5.5 M -4 0 H 5.5 M -4 4 H 5.5" /><path class="st-glyph" d="M -6.2 -5.2 V 5.2" opacity="0.45" />',
    inject: '<path class="st-glyph" d="M 0 -6 L -6 -2.6 L 0 0.8 L 6 -2.6 Z M -6 0.9 L 0 4.3 L 6 0.9" /><path class="st-glyph" d="M -6 4.2 L 0 7.2 L 6 4.2" opacity="0.55" />',
    skill: '<path class="st-glyph" d="M -3.5 -4.5 L 5 0 L -3.5 4.5 Z" />',
    wake: '<path class="st-glyph" d="M 0 -6.4 L 1.6 -1.6 L 6.4 0 L 1.6 1.6 L 0 6.4 L -1.6 1.6 L -6.4 0 L -1.6 -1.6 Z" />',
    nothing: '<circle class="st-glyph" cx="0" cy="0" r="5.6" /><path class="st-glyph" d="M -3.9 -3.9 L 3.9 3.9" />',
    stop: '<rect class="st-glyph" x="-4" y="-4" width="8" height="8" rx="1.6" />',
    remind: '<path class="st-glyph" d="M 4.8 2.5 H -4.8 L -3.6 0.6 V -1.6 A 3.6 3.6 0 1 1 3.6 -1.6 V 0.6 Z M -1.4 4.8 A 1.5 1.5 0 0 0 1.4 4.8" />',
}

function walkTree(nodes, fn, parent = null, depth = 0, branchRoot = null) {
    for (const node of nodes || []) {
        const nextBranch = depth === 0
            ? (node.name || 'root')
            : (depth === 1 ? (node.name || 'custom') : branchRoot)
        fn(node, parent, depth, nextBranch)
        if (node.children && node.children.length) {
            walkTree(node.children, fn, node, depth + 1, nextBranch)
        }
    }
}

// Classify any Behavior Tree node strictly by its mathematical sort (zero hardcoded domain buckets).
export function classifyAtom(node) {
    if (!node) return { atom: 'nothing', isComposite: false, ordered: false }
    const kids = Array.isArray(node.children) ? node.children : []
    const hasDo = !!(node.do && typeof node.do === 'object' && Object.keys(node.do).length > 0)
    const kind = String(node.kind || '').toLowerCase()
    const isComposite = (kind === 'selector' || kind === 'sequence' || kind === 'parallel')
        || (!hasDo && (kids.length > 0 || !!node._collapsed || Number(node._rawChildCount || 0) > 0 || node.name === 'root'))

    if (isComposite) {
        const comb = kind === 'parallel' || kind === 'sequence' || kind === 'selector' ? kind : 'selector'
        return { atom: comb, isComposite: true, ordered: comb === 'selector' || comb === 'sequence' }
    }
    const d = node.do && typeof node.do === 'object' ? node.do : {}
    if ('stop' in d) return { atom: 'stop', isComposite: false, ordered: false }
    if ('remind' in d || 'notify' in d) return { atom: 'remind', isComposite: false, ordered: false }
    if ('inject' in d) return { atom: 'inject', isComposite: false, ordered: false }
    if ('skill' in d) return { atom: 'skill', isComposite: false, ordered: false }
    if ('nothing' in d) return { atom: 'nothing', isComposite: false, ordered: false }
    if ('wake' in d) return { atom: 'wake', isComposite: false, ordered: false }
    return { atom: 'nothing', isComposite: false, ordered: false }
}

function resourceBadgeOf(node) {
    const d = node && node.do && typeof node.do === 'object' ? node.do : null
    if (!d) return ''
    if (d.inject && typeof d.inject === 'object') {
        const mems = Array.isArray(d.inject.memory) ? d.inject.memory : []
        if (mems.length > 0) return `+${mems.length}`
        const provs = Array.isArray(d.inject.providers) ? d.inject.providers : []
        if (provs.length > 0) return `+${provs.length}`
    }
    if (typeof d.skill === 'string' && d.skill.trim()) return 'prog'
    return ''
}

function hasGuardCondition(node) {
    const w = node && node.when
    if (!w || typeof w !== 'object') return false
    if (w.always === true && Object.keys(w).length === 1) return false
    return Object.keys(w).length > 0
}

// Deterministic structural short label (never dumps long "condition -> answer" `about` prose onto canvas or rows).
export function displayNodeLabel(node, depth = 2) {
    if (!node) return ''
    const title = typeof node.title === 'string' ? node.title.trim() : ''
    if (title) return title

    const lbl = node.label
    if (lbl && typeof lbl === 'object') {
        const picked = treeNodeLabel(node)
        if (picked) return picked
    }

    const about = String(node.about || '').trim()
    if (about && about.length <= 20 && !about.includes('->') && !about.includes('→')) {
        return about
    }

    const raw = String(node.name || '').trim()
    if (!raw) return truncateLabel(about, 18)

    // For quiet/nothing leaves bound to a single event, show the event cleanly.
    const cls = classifyAtom(node)
    if (cls.atom === 'nothing' && node.when && typeof node.when === 'object' && typeof node.when.event === 'string' && !node.when.event.includes('*')) {
        const ev = node.when.event.replace(/\./g, ' ')
        if (ev.length <= 20) return ev
    }

    const cleaned = raw
        .replace(/^(?:ctx_|ignore_|mute_)/, '')
        .replace(/(?:_harness_policy|_skill|_spec)$/, '')
        .replace(/_/g, ' ')
        .trim()
    return cleaned || raw.replace(/_/g, ' ')
}

export function nodeTone(node) {
    const cls = classifyAtom(node)
    if (node && node.name === 'root') return 'root'
    if (cls.isComposite) return cls.atom
    return cls.atom
}

export function nodeTier(node, depth, hasChildren) {
    if (depth === 0) return 'root'
    if (depth === 1) return 'trunk'
    if (hasChildren) return 'branch'
    if (node && node.custom) return 'custom'
    return 'leaf'
}

export function nodeRadius(tier, uses = 0, isComposite = false) {
    if (tier === 'root') return 23
    if (isComposite) return 21
    return 20
}

export function formatAgentStateChips(agentState) {
    if (!agentState || typeof agentState !== 'object') return []
    const chips = []
    const health = agentState.health && typeof agentState.health === 'object' ? agentState.health : null
    const maint = agentState.maintenance && typeof agentState.maintenance === 'object' ? agentState.maintenance : null
    const body = agentState.body && typeof agentState.body === 'object' ? agentState.body : null
    const world = agentState.world && typeof agentState.world === 'object' ? agentState.world : null

    const valuable = Number(maint?.valuable_wakes ?? health?.valuable_wakes ?? 0)
    const wasted = Number(maint?.wasted_wakes ?? health?.wasted_wakes ?? 0)
    const ctxGap = Number(maint?.context_gap_wakes ?? health?.context_gap_wakes ?? 0)
    const judged = valuable + wasted + ctxGap
    const wakeRatio = typeof health?.wake_value_ratio === 'number'
        ? health.wake_value_ratio
        : (typeof maint?.wake_value_ratio === 'number' ? maint.wake_value_ratio : null)
    if (judged > 0 && wakeRatio !== null) {
        const pct = Math.round(wakeRatio * 100)
        chips.push(tt(`有效唤醒 ${pct}% (${valuable}/${judged})`, `Valuable wakes ${pct}% (${valuable}/${judged})`))
    } else if (wakeRatio !== null) {
        const pct = Math.round(wakeRatio * 100)
        chips.push(tt(`有效唤醒 ${pct}%`, `Valuable wakes ${pct}%`))
    }

    if (typeof health?.zero_llm_ratio === 'number') {
        const pct = Math.round(health.zero_llm_ratio * 100)
        chips.push(tt(`免模型 ${pct}%`, `0-LLM ${pct}%`))
    }

    if (maint && (
        maint.blank_maintenance_runs !== undefined
        || maint.oneshot_solidified !== undefined
        || maint.counterexample_splits !== undefined
    )) {
        const blank = Number(maint.blank_maintenance_runs || 0)
        const solid = Number(maint.oneshot_solidified || 0)
        const splits = Number(maint.counterexample_splits || 0)
        chips.push(tt(`白模 ${blank} · 固化 ${solid} · 拆细 ${splits}`, `Blank ${blank} · Solidified ${solid} · Splits ${splits}`))
    }

    if (body) {
        const bParts = [body.mood, body.activity, body.gesture].map((v) => String(v || '').trim()).filter(Boolean)
        if (bParts.length) {
            chips.push(tt(`身体 ${bParts.slice(0, 2).join(' · ')}`, `Body ${bParts.slice(0, 2).join(' · ')}`))
        }
    }

    if (world) {
        const ver = world.version ?? world.tick ?? world.seq
        const entCount = typeof world.entity_count === 'number'
            ? world.entity_count
            : (typeof world.entities_count === 'number'
                ? world.entities_count
                : (Array.isArray(world.entities)
                    ? world.entities.length
                    : (world.entities && typeof world.entities === 'object' ? Object.keys(world.entities).length : null)))
        const colCount = typeof world.collisions_count === 'number'
            ? world.collisions_count
            : (Array.isArray(world.recent_collisions)
                ? world.recent_collisions.length
                : (Array.isArray(world.collisions) ? world.collisions.length : null))
        const wPartsZh = []
        const wPartsEn = []
        if (ver !== undefined && ver !== null) {
            wPartsZh.push(`v${ver}`)
            wPartsEn.push(`v${ver}`)
        }
        if (entCount !== null) {
            wPartsZh.push(`${entCount} 实体`)
            wPartsEn.push(`${entCount} entities`)
        }
        if (colCount !== null) {
            wPartsZh.push(`${colCount} 碰撞`)
            wPartsEn.push(`${colCount} collisions`)
        }
        if (wPartsZh.length) {
            chips.push(tt(`世界 ${wPartsZh.join(' · ')}`, `World ${wPartsEn.join(' · ')}`))
        }
    }

    return chips
}

export function computeTreeSummary(nodes, apiSummary = null, git = null) {
    const commits = git && typeof git.total_commits === 'number'
        ? git.total_commits
        : (git && Array.isArray(git.log) ? git.log.length : 0)
    if (apiSummary && typeof apiSummary === 'object' && typeof apiSummary.total === 'number') {
        return {
            total: Number(apiSummary.total || 0),
            enabled: Number(apiSummary.enabled || 0),
            custom: Number(apiSummary.custom || 0),
            hard: Number(apiSummary.hard || 0),
            leaves: Number(apiSummary.leaves || 0),
            active_lit: Number(apiSummary.active_lit || 0),
            total_uses: Number(apiSummary.total_uses || 0),
            commits,
        }
    }
    const out = { total: 0, enabled: 0, custom: 0, hard: 0, leaves: 0, active_lit: 0, total_uses: 0, commits }
    walkTree(nodes, (n) => {
        const kids = Array.isArray(n.children) ? n.children : []
        const isLeaf = n.kind === 'leaf' || (kids.length === 0 && !!n.do)
        out.total += 1
        if (n.enabled !== false) out.enabled += 1
        if (n.custom) out.custom += 1
        if (n.invariant === 'hard' || n.core) out.hard += 1
        if (isLeaf) out.leaves += 1
        if (n.lit) out.active_lit += 1
        out.total_uses += Number(n.uses || 0)
    })
    return out
}

export function ancestorSetOf(nodes, targetName) {
    const set = new Set()
    if (!targetName) return set
    const dfs = (list, trail) => {
        for (const n of list || []) {
            const next = [...trail, n.name]
            if (n.name === targetName) {
                for (const id of next) set.add(id)
                return true
            }
            if (n.children && n.children.length && dfs(n.children, next)) return true
        }
        return false
    }
    dfs(nodes, [])
    return set
}

// Synthesize a minimal dry-run simulation probe directly from any node's `when` AST (zero hardcoded scenarios).
export function deriveProbeFromWhen(when, baseFacts = {}) {
    const out = { event: null, action_desc: null, facts: { ...baseFacts } }
    const apply = (cond) => {
        if (!cond || typeof cond !== 'object' || cond.always) return
        if (Array.isArray(cond.all)) {
            for (const c of cond.all) apply(c)
            return
        }
        if (Array.isArray(cond.any) && cond.any.length) {
            apply(cond.any[0])
            return
        }
        if (cond.not && typeof cond.not === 'object') {
            if (cond.not.fact && typeof cond.not.is === 'boolean') {
                out.facts[cond.not.fact] = !cond.not.is
            }
            return
        }
        if (typeof cond.event === 'string' && cond.event.trim()) {
            const kind = cond.event === '*' ? 'owner.message' : cond.event.trim()
            const ev = out.event || { kind }
            ev.kind = kind
            if (typeof cond.place === 'string' && cond.place.trim()) ev.place = cond.place.trim()
            if (cond.match && typeof cond.match === 'object') {
                for (const [k, v] of Object.entries(cond.match)) ev[k] = v
            }
            out.event = ev
        }
        if (cond.action) {
            const act = Array.isArray(cond.action) ? cond.action[0] : cond.action
            if (typeof act === 'string' && act.trim()) {
                out.action_desc = { kind: act.trim(), name: act.trim() }
            }
        }
        if (typeof cond.fact === 'string' && cond.fact.trim()) {
            const key = cond.fact.trim()
            if ('is' in cond) out.facts[key] = cond.is
            else if (Array.isArray(cond.in) && cond.in.length) out.facts[key] = cond.in[0]
            else if ('gte' in cond) out.facts[key] = Number(cond.gte)
            else if ('gt' in cond) out.facts[key] = Number(cond.gt) + 1
            else if ('lte' in cond) out.facts[key] = Number(cond.lte)
            else if ('lt' in cond || 'below' in cond) out.facts[key] = Number(cond.lt ?? cond.below) - 1
            else if ('has' in cond) out.facts[key] = [cond.has]
            else out.facts[key] = true
        }
    }
    apply(when)
    return {
        event: out.event,
        action_desc: out.action_desc,
        facts: Object.keys(out.facts).length ? out.facts : null,
    }
}

// Extract unique real event/action probes directly from the live tree AST.
export function collectTreeProbes(treeNodes) {
    const seen = new Set()
    const probes = []
    walkTree(treeNodes, (node) => {
        if (!hasGuardCondition(node)) return
        const p = deriveProbeFromWhen(node.when)
        const evKind = p.event?.kind || ''
        const evPlace = p.event?.place || ''
        const actKind = p.action_desc?.kind || ''
        if (!evKind && !actKind) return
        const key = `${evKind}|${evPlace}|${actKind}`
        if (seen.has(key)) return
        seen.add(key)
        const label = evKind
            ? (evPlace ? `${evKind} · ${evPlace}` : evKind)
            : `action: ${actKind}`
        probes.push({
            key,
            label,
            event: evKind,
            place: evPlace,
            addressed: Boolean(p.event?.addressed),
            action_desc: p.action_desc,
            facts: p.facts,
        })
    })
    return probes
}

function analyzeSubtrees(nodes) {
    const stats = new Map()
    const visit = (node) => {
        const kids = Array.isArray(node.children) ? node.children : []
        let descTotal = 0
        let descCustom = 0
        let descUses = 0
        for (const c of kids) {
            const cs = visit(c)
            descTotal += 1 + cs.descTotal
            descCustom += (c.custom ? 1 : 0) + cs.descCustom
            descUses += Number(c.uses || 0) + cs.descUses
        }
        const info = {
            descTotal,
            descCustom,
            descUses,
            hasCustom: !!node.custom || descCustom > 0,
            childCount: kids.length,
        }
        stats.set(node.name, info)
        return info
    }
    for (const r of nodes || []) visit(r)
    return stats
}

export function defaultCollapsedSet(rawNodes, opts = {}) {
    const focusMode = opts.focusMode || 'all'
    const budget = Number(opts.budget ?? 18)
    const collapsed = new Set()
    const roots = Array.isArray(rawNodes) ? rawNodes : []
    if (!roots.length) return collapsed

    const stats = analyzeSubtrees(roots)
    const anyCustom = roots.some((r) => stats.get(r.name)?.hasCustom)
    const learnedOnly = focusMode === 'learned' && anyCustom

    const keptKidsOf = (node, depth) => {
        const kids = Array.isArray(node.children) ? node.children : []
        if (!learnedOnly) return kids
        if (depth === 0) return kids
        return kids.filter((c) => stats.get(c.name)?.hasCustom)
    }

    let uncollapsedCount = 0
    const countVis = (node, depth) => {
        uncollapsedCount += 1
        for (const c of keptKidsOf(node, depth)) countVis(c, depth + 1)
    }
    for (const r of roots) countVis(r, 0)
    if (uncollapsedCount <= budget) return collapsed

    const candidates = []
    const mark = (node, depth, sibCount) => {
        const kids = keptKidsOf(node, depth)
        if (!kids.length) return
        if (depth >= 2) {
            if (sibCount === 1 && depth === 2 && kids.length <= 4) {
                candidates.push({ node, kids, depth })
            } else {
                collapsed.add(node.name)
                return
            }
        }
        for (const c of kids) mark(c, depth + 1, kids.length)
    }
    for (const r of roots) mark(r, 0, roots.length)

    for (const cand of candidates) {
        for (const c of cand.kids) {
            if (keptKidsOf(c, cand.depth + 1).length > 0) collapsed.add(c.name)
        }
    }
    return collapsed
}

export function projectSkillTree(rawNodes, opts = {}) {
    const roots = Array.isArray(rawNodes) ? rawNodes : []
    const focusMode = opts.focusMode || 'all'
    const collapsed = opts.collapsed instanceof Set ? opts.collapsed : new Set()
    const expandedCore = opts.expandedCore instanceof Set ? opts.expandedCore : new Set()
    const forceVisible = opts.forceVisible instanceof Set ? opts.forceVisible : new Set()
    const keepVisible = opts.keepVisible instanceof Set ? opts.keepVisible : new Set()
    const query = String(opts.query || '').trim().toLowerCase()

    const stats = analyzeSubtrees(roots)
    const anyCustom = roots.some((r) => stats.get(r.name)?.hasCustom)
    const learnedOnly = focusMode === 'learned' && anyCustom

    const queryReveal = new Set()
    if (query) {
        const markQ = (node) => {
            const lbl = node.label && typeof node.label === 'object' ? `${node.label.zh || ''} ${node.label.en || ''}` : ''
            const selfHit = `${node.name} ${node.about || ''} ${lbl} ${displayNodeLabel(node, 2)}`.toLowerCase().includes(query)
            let kidHit = false
            for (const c of node.children || []) {
                if (markQ(c)) kidHit = true
            }
            if (selfHit || kidHit) {
                queryReveal.add(node.name)
                return true
            }
            return false
        }
        for (const r of roots) markQ(r)
    }

    const forceReveal = new Set(forceVisible)
    for (const name of forceVisible) {
        for (const anc of ancestorSetOf(roots, name)) forceReveal.add(anc)
    }
    const keepReveal = new Set(keepVisible)
    for (const name of keepVisible) {
        for (const anc of ancestorSetOf(roots, name)) keepReveal.add(anc)
    }

    const projectNode = (node, depth) => {
        const rawKids = Array.isArray(node.children) ? node.children : []
        const st = stats.get(node.name) || { descTotal: 0, descCustom: 0, descUses: 0, hasCustom: !!node.custom }
        const coreOpenedHere = expandedCore.has(node.name)

        let keptKids = rawKids
        let hiddenCoreCount = 0
        if (learnedOnly && depth >= 1 && !coreOpenedHere) {
            keptKids = []
            for (const c of rawKids) {
                const cst = stats.get(c.name)
                const keep = !!(cst?.hasCustom || forceReveal.has(c.name) || keepReveal.has(c.name) || queryReveal.has(c.name))
                if (keep) keptKids.push(c)
                else hiddenCoreCount += 1 + (cst ? cst.descTotal : 0)
            }
        }

        const autoOpen = (query && queryReveal.has(node.name))
            || (forceReveal.has(node.name) && rawKids.some((c) => forceReveal.has(c.name)))
        const isCollapsed = keptKids.length > 0 && collapsed.has(node.name) && !autoOpen

        let hiddenCollapsedCount = 0
        let hiddenCollapsedCustom = 0
        let children = []
        if (isCollapsed) {
            for (const c of keptKids) {
                const cst = stats.get(c.name)
                hiddenCollapsedCount += 1 + (cst ? cst.descTotal : 0)
                hiddenCollapsedCustom += (c.custom ? 1 : 0) + (cst ? cst.descCustom : 0)
            }
        } else {
            children = keptKids.map((c) => projectNode(c, depth + 1))
        }

        const isSkeleton = learnedOnly && !node.custom
        return {
            ...node,
            children,
            _rawChildCount: rawKids.length,
            _keptChildCount: keptKids.length,
            _collapsed: isCollapsed,
            _hiddenCount: hiddenCollapsedCount,
            _hiddenCustomCount: hiddenCollapsedCustom,
            _hiddenCoreCount: hiddenCoreCount,
            _coreExpanded: coreOpenedHere && learnedOnly && depth >= 1 && rawKids.some((c) => !stats.get(c.name)?.hasCustom),
            _skeleton: isSkeleton,
            _subtreeUses: Number(node.uses || 0) + st.descUses,
        }
    }

    return {
        nodes: roots.map((r) => projectNode(r, 0)),
        learnedActive: learnedOnly,
        hasCustom: anyCustom,
    }
}

export function truncateLabel(text, maxLen = 18) {
    const raw = String(text || '').trim()
    if (!raw) return ''
    if (raw.length <= maxLen) return raw
    return `${raw.slice(0, Math.max(1, maxLen - 1))}…`
}

function buildItemMeta(node, depth, x, y, nextBranch) {
    const kids = Array.isArray(node.children) ? node.children : []
    const cls = classifyAtom(node)
    const isComposite = cls.isComposite
    const tier = nodeTier(node, depth, isComposite)
    const uses = Number(node.uses || 0)
    const displayUses = node._collapsed ? Number(node._subtreeUses || uses) : uses
    const r = nodeRadius(tier, displayUses, isComposite)
    return {
        name: node.name,
        node,
        label: displayNodeLabel(node, depth),
        atom: cls.atom,
        isComposite,
        ordered: cls.ordered,
        hasGuard: hasGuardCondition(node),
        hasCooldown: Boolean(node.decorator && typeof node.decorator === 'object' && node.decorator.cooldown),
        resBadge: resourceBadgeOf(node),
        x: Math.round(x * 10) / 10,
        y: Math.round(y * 10) / 10,
        depth,
        r,
        tier,
        tone: nodeTone(node),
        branchRoot: nextBranch,
        isCustom: !!node.custom,
        isHard: node.invariant === 'hard' || !!node.core,
        isLeaf: !isComposite,
        isCollapsed: !!node._collapsed,
        isSkeleton: !!node._skeleton,
        hiddenCount: Number(node._hiddenCount || 0),
        hiddenCustomCount: Number(node._hiddenCustomCount || 0),
        hiddenCoreCount: Number(node._hiddenCoreCount || 0),
        coreExpanded: !!node._coreExpanded,
        canFold: depth >= 1 && (kids.length > 0 || !!node._collapsed),
        enabled: node.enabled !== false,
        lit: !!node.lit,
        uses: displayUses,
        done: Number(node.done || 0),
        failed: Number(node.failed || 0),
        childrenCount: kids.length,
    }
}

function makeEdge(parentItem, childItem, layoutMode, orderIndex) {
    let d
    if (layoutMode === 'up' || layoutMode === 'down') {
        const my = Math.round(((parentItem.y + childItem.y) / 2) * 10) / 10
        d = `M ${parentItem.x} ${parentItem.y} C ${parentItem.x} ${my}, ${childItem.x} ${my}, ${childItem.x} ${childItem.y}`
    } else if (layoutMode === 'right') {
        const mx = Math.round(((parentItem.x + childItem.x) / 2) * 10) / 10
        d = `M ${parentItem.x} ${parentItem.y} C ${mx} ${parentItem.y}, ${mx} ${childItem.y}, ${childItem.x} ${childItem.y}`
    } else {
        // Radial cubic Bezier curving smoothly outward
        const c1x = Math.round((parentItem.x + (childItem.x - parentItem.x) * 0.35) * 10) / 10
        const c1y = Math.round((parentItem.y + (childItem.y - parentItem.y) * 0.35) * 10) / 10
        const c2x = Math.round((parentItem.x + (childItem.x - parentItem.x) * 0.65) * 10) / 10
        const c2y = Math.round((parentItem.y + (childItem.y - parentItem.y) * 0.65) * 10) / 10
        d = `M ${parentItem.x} ${parentItem.y} C ${c1x} ${c1y}, ${c2x} ${c2y}, ${childItem.x} ${childItem.y}`
    }
    const orderX = Math.round((parentItem.x + (childItem.x - parentItem.x) * 0.34) * 10) / 10
    const orderY = Math.round((parentItem.y + (childItem.y - parentItem.y) * 0.34 - 7) * 10) / 10
    return {
        id: `${parentItem.name}:${childItem.name}`,
        from: parentItem.name,
        to: childItem.name,
        d,
        order: parentItem.ordered && parentItem.childrenCount > 1 ? orderIndex : null,
        orderX,
        orderY,
        tone: childItem.tone,
        weight: 1.5,
        enabled: parentItem.enabled && childItem.enabled,
        lit: parentItem.lit && childItem.lit,
        isCustom: childItem.isCustom,
        isSkeleton: childItem.isSkeleton,
    }
}

// Generalized 2D Quantized Contour Packing + Multi-Row Canopy Wrapping for directional trees
// (`up`, `down`, `right`). Works in canonical (lateral u, forward v) coordinates so:
//   - Short sibling subtrees tuck cleanly underneath overhanging canopies of taller neighbors
//     (eliminating giant empty gaps under high-fanout branches)
//   - High-fanout combinators (>= 6 children) wrap into 2-3 staggered rows instead of 4000px strips
//   - Diagonal stems are sampled into the contour so neighboring subtrees never slide over edges
//   - Runs deterministically in O(N * bands) (< 1 ms) with strictly zero node/label overlaps.
function layoutDirectionalContour(roots, layoutMode, opts = {}) {
    const isRight = layoutMode === 'right'
    const dir = layoutMode === 'down' ? 1 : -1
    const padU = isRight ? (opts.rowGap || 90) : (opts.minLeafGap || 118)
    const halfU = padU / 2
    const levelV = isRight ? (opts.levelWidth || 168) : (opts.levelHeight || 126)
    const rowGapV = isRight ? 132 : 96
    const bandSize = 34
    const bandPad = isRight ? 2 : 2 // +-2 bands = +-68px forward clearance

    const stampContour = (left, right, u, v, hw, bPad = bandPad) => {
        const b0 = Math.round(v / bandSize)
        for (let b = b0 - bPad; b <= b0 + bPad; b++) {
            const lo = u - hw
            const hi = u + hw
            if (!left.has(b) || lo < left.get(b)) left.set(b, lo)
            if (!right.has(b) || hi > right.get(b)) right.set(b, hi)
        }
    }

    const buildContour = (items, edges) => {
        const left = new Map()
        const right = new Map()
        const byName = new Map()
        for (const it of items) {
            byName.set(it.node.name, it)
            stampContour(left, right, it.u, it.v, halfU, bandPad)
        }
        // Sample internal edge corridors so sibling subtrees don't slide across diagonal stems
        for (const [fn, tn] of edges) {
            const a = byName.get(fn)
            const b = byName.get(tn)
            if (!a || !b) continue
            for (const t of [0.35, 0.65]) {
                stampContour(left, right, a.u + (b.u - a.u) * t, a.v + (b.v - a.v) * t, 20, 1)
            }
        }
        return { left, right }
    }

    const packRow = (subs, extraGap = 0) => {
        if (!subs.length) return { placed: [], minU: 0, maxU: 0, maxV: 0 }
        const placed = []
        const mergedRight = new Map()
        let prevCenter = 0
        let minU = Infinity
        let maxU = -Infinity
        let maxV = 0

        for (let i = 0; i < subs.length; i++) {
            const sub = subs[i]
            let shift = 0
            if (i > 0) {
                let required = -Infinity
                for (const [b, lo] of sub.left.entries()) {
                    if (mergedRight.has(b)) {
                        const need = mergedRight.get(b) - lo + extraGap
                        if (need > required) required = need
                    }
                }
                if (required === -Infinity) {
                    required = prevCenter + padU + extraGap
                }
                shift = required
            }
            placed.push({ sub, du: shift })
            prevCenter = shift
            for (const [b, hi] of sub.right.entries()) {
                const shiftedHi = hi + shift
                if (!mergedRight.has(b) || shiftedHi > mergedRight.get(b)) {
                    mergedRight.set(b, shiftedHi)
                }
            }
            if (sub.minU + shift < minU) minU = sub.minU + shift
            if (sub.maxU + shift > maxU) maxU = sub.maxU + shift
            if (sub.maxV > maxV) maxV = sub.maxV
        }

        // Center the row cleanly around u = 0
        const mid = (minU + maxU) / 2
        for (const p of placed) p.du -= mid
        return { placed, minU: minU - mid, maxU: maxU - mid, maxV }
    }

    let maxDepth = 0
    const buildSubtree = (node, depth, branchRoot) => {
        if (depth > maxDepth) maxDepth = depth
        const nextBranch = depth === 0 ? (node.name || 'root') : (depth === 1 ? (node.name || 'custom') : branchRoot)
        const kids = Array.isArray(node.children) ? node.children : []
        const selfItem = { node, depth, u: 0, v: 0, branchRoot: nextBranch }
        if (!kids.length) {
            const items = [selfItem]
            const edges = []
            const { left, right } = buildContour(items, edges)
            return { items, edges, left, right, minU: -halfU, maxU: halfU, maxV: 0 }
        }

        const childSubs = kids.map((c) => buildSubtree(c, depth + 1, nextBranch))
        const items = [selfItem]
        const edges = []

        if (kids.length >= 6) {
            // High-fanout combinator: wrap into 2-3 balanced rows stacked forward (+v)
            const cls = classifyAtom(node)
            const rowCount = kids.length >= 14 ? 3 : 2
            const orderedSubs = cls.ordered
                ? childSubs
                : [...childSubs].sort((a, b) => a.maxV - b.maxV) // unordered parallel: shorter leaves in inner rows, taller subtrees on outer canopy

            const rows = []
            let idx = 0
            for (let r = 0; r < rowCount; r++) {
                const remain = orderedSubs.length - idx
                const take = Math.ceil(remain / (rowCount - r))
                rows.push(orderedSubs.slice(idx, idx + take))
                idx += take
            }

            let curV = levelV
            for (let r = 0; r < rows.length; r++) {
                const packed = packRow(rows[r], 4)
                const staggerU = (r % 2 === 1) ? Math.round(padU * 0.42) : 0
                for (const { sub, du } of packed.placed) {
                    const shiftU = du + staggerU
                    for (const it of sub.items) {
                        items.push({ ...it, u: it.u + shiftU, v: it.v + curV })
                    }
                    for (const e of sub.edges) edges.push(e)
                    edges.push([node.name, sub.items[0].node.name])
                }
                curV += packed.maxV + rowGapV
            }
        } else {
            // Standard combinator (1-5 children): pack laterally using exact 2D contour packing
            const packed = packRow(childSubs, 6)
            // Center parent above the span of its immediate children so stems stay symmetric
            const firstChildU = packed.placed[0].du
            const lastChildU = packed.placed[packed.placed.length - 1].du
            const centerShift = (firstChildU + lastChildU) / 2
            for (const { sub, du } of packed.placed) {
                const shiftU = du - centerShift
                for (const it of sub.items) {
                    items.push({ ...it, u: it.u + shiftU, v: it.v + levelV })
                }
                for (const e of sub.edges) edges.push(e)
                edges.push([node.name, sub.items[0].node.name])
            }
        }

        let minU = Infinity
        let maxU = -Infinity
        let maxV = 0
        for (const it of items) {
            if (it.u - halfU < minU) minU = it.u - halfU
            if (it.u + halfU > maxU) maxU = it.u + halfU
            if (it.v > maxV) maxV = it.v
        }
        const { left, right } = buildContour(items, edges)
        return { items, edges, left, right, minU, maxU, maxV }
    }

    const rootSubs = roots.map((r) => buildSubtree(r, 0, r.name || 'root'))
    const packedRoots = packRow(rootSubs, 24)
    const rawPos = new Map()
    const parentPairs = []

    for (const { sub, du } of packedRoots.placed) {
        for (const it of sub.items) {
            const u = it.u + du
            const v = it.v
            const x = isRight ? v : u
            const y = isRight ? u : dir * v
            rawPos.set(it.node.name, { node: it.node, depth: it.depth, x, y, branchRoot: it.branchRoot })
        }
        for (const e of sub.edges) parentPairs.push(e)
    }
    return { rawPos, parentPairs, maxDepth }
}

// Unified 4-projection isomorphic layout engine: layout ∈ {'radial', 'up', 'down', 'right'}.
export function computeTreeLayout(treeNodes, opts = {}) {
    const layoutMode = TREE_LAYOUTS.includes(opts.layout) ? opts.layout : 'radial'
    const roots = Array.isArray(treeNodes) ? treeNodes : []
    if (!roots.length) {
        return {
            width: 960,
            height: 540,
            viewBox: '0 0 960 540',
            nodes: [],
            byName: new Map(),
            edges: [],
            maxDepth: 0,
            rootCenter: { x: 480, y: 270 },
            layoutMode,
        }
    }

    let rawPos = new Map()
    let parentPairs = []
    let maxDepth = 0

    if (layoutMode === 'up' || layoutMode === 'down' || layoutMode === 'right') {
        const res = layoutDirectionalContour(roots, layoutMode, opts)
        rawPos = res.rawPos
        parentPairs = res.parentPairs
        maxDepth = res.maxDepth
    } else {
        // Metric-normalized uniform-step Radial distribution:
        //   mu(v) = max( w(theta_v) / depth(v), sum_{c in ch(v)} mu(c) )
        //   deltaR* = max( minStep, (1 / 2pi) * sum_{u in ch(root)} mu(u) )
        //   r(d) = d * deltaR*
        // Guarantees strictly equal ring steps (1:1 ratio across all depths), uniform sibling
        // arc-length clearance, zero edge crossings, and zero node/label overlaps.
        const Wx = opts.radialNodeWidth || 116
        const Wy = opts.radialNodeHeight || 84
        const minStep = opts.radialMinStep || 162
        const isoW = Math.sqrt(0.5 * (Wx * Wx + Wy * Wy))
        const widthAtAngle = (ang) => {
            if (ang === undefined || ang === null) return isoW
            const s = Math.sin(ang)
            const c = Math.cos(ang)
            return Math.sqrt(Wx * Wx * s * s + Wy * Wy * c * c)
        }

        const walkDepth = (node, depth) => {
            if (depth > maxDepth) maxDepth = depth
            for (const c of Array.isArray(node.children) ? node.children : []) walkDepth(c, depth + 1)
        }
        for (const r of roots) walkDepth(r, 0)

        let angleOf = new Map()
        let muOf = new Map()
        let deltaR = minStep
        let radii = [0]

        for (let pass = 0; pass < 3; pass++) {
            muOf = new Map()
            const calcMu = (node, depth) => {
                const kids = Array.isArray(node.children) ? node.children : []
                let childSum = 0
                for (const c of kids) childSum += calcMu(c, depth + 1)
                if (depth === 0) {
                    muOf.set(node, childSum)
                    return childSum
                }
                const w = pass === 0 ? isoW : widthAtAngle(angleOf.get(node))
                const m = Math.max(w / depth, childSum)
                muOf.set(node, m)
                return m
            }
            let rootTotalMu = 0
            for (const r of roots) rootTotalMu += calcMu(r, 0)

            deltaR = Math.max(minStep, rootTotalMu / (2 * Math.PI))
            radii = [0]
            for (let d = 1; d <= maxDepth; d++) radii[d] = d * deltaR

            const nextAngle = new Map()
            const assignAngles = (node, a0, a1, depth) => {
                const kids = Array.isArray(node.children) ? node.children : []
                if (!kids.length) {
                    nextAngle.set(node, (a0 + a1) / 2)
                    return
                }
                const kidSum = Math.max(1e-6, kids.reduce((s, c) => s + (muOf.get(c) || 0), 0))
                let cur = a0
                const kidAngles = []
                for (const c of kids) {
                    const span = (a1 - a0) * ((muOf.get(c) || 0) / kidSum)
                    assignAngles(c, cur, cur + span, depth + 1)
                    kidAngles.push(nextAngle.get(c))
                    cur += span
                }
                if (depth === 0) {
                    nextAngle.set(node, (a0 + a1) / 2)
                } else {
                    const target = (kidAngles[0] + kidAngles[kidAngles.length - 1]) / 2
                    const r = radii[depth] || 1
                    const w = pass === 0 ? isoW : widthAtAngle((a0 + a1) / 2)
                    const margin = Math.min((a1 - a0) * 0.45, w / (2 * r))
                    nextAngle.set(node, Math.max(a0 + margin, Math.min(a1 - margin, target)))
                }
            }

            let initAngle = -Math.PI / 2
            const totalRoots = Math.max(1e-6, roots.reduce((s, r) => s + (muOf.get(r) || 1), 0))
            for (const r of roots) {
                const span = Math.PI * 2 * ((muOf.get(r) || 1) / totalRoots)
                assignAngles(r, initAngle, initAngle + span, 0)
                initAngle += span
            }
            angleOf = nextAngle
        }

        const place = (node, depth, branchRoot) => {
            const mid = angleOf.get(node) || 0
            const r = radii[depth] || 0
            const x = r * Math.cos(mid)
            const y = r * Math.sin(mid)
            const nextBranch = depth === 0 ? (node.name || 'root') : (depth === 1 ? (node.name || 'custom') : branchRoot)
            rawPos.set(node.name, { node, depth, x, y, branchRoot: nextBranch })
            for (const c of Array.isArray(node.children) ? node.children : []) {
                place(c, depth + 1, nextBranch)
                parentPairs.push([node.name, c.name])
            }
        }
        for (const r of roots) place(r, 0, r.name || 'root')
    }

    // Normalize coordinates into positive viewBox with clean padding
    let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity
    for (const p of rawPos.values()) {
        if (p.x < minX) minX = p.x
        if (p.x > maxX) maxX = p.x
        if (p.y < minY) minY = p.y
        if (p.y > maxY) maxY = p.y
    }
    const padX = 110
    const padY = 96
    const shiftX = padX - minX
    const shiftY = padY - minY
    const width = Math.max(720, Math.round(maxX - minX + padX * 2))
    const height = Math.max(440, Math.round(maxY - minY + padY * 2))

    const placed = []
    const byName = new Map()
    for (const p of rawPos.values()) {
        const item = buildItemMeta(p.node, p.depth, p.x + shiftX, p.y + shiftY, p.branchRoot)
        placed.push(item)
        byName.set(item.name, item)
    }

    // Build edges with sibling order indices
    const childOrder = new Map()
    const edges = []
    for (const [fromName, toName] of parentPairs) {
        const pItem = byName.get(fromName)
        const cItem = byName.get(toName)
        if (!pItem || !cItem) continue
        const idx = (childOrder.get(fromName) || 0) + 1
        childOrder.set(fromName, idx)
        edges.push(makeEdge(pItem, cItem, layoutMode, idx))
    }

    const primaryRoot = byName.get(roots[0]?.name) || placed[0]
    return {
        width,
        height,
        viewBox: `0 0 ${width} ${height}`,
        nodes: placed,
        byName,
        edges,
        maxDepth,
        rootCenter: primaryRoot ? { x: primaryRoot.x, y: primaryRoot.y } : { x: width / 2, y: height / 2 },
        layoutMode,
    }
}

export function computeUpwardLayout(treeNodes, opts = {}) {
    return computeTreeLayout(treeNodes, { ...opts, layout: 'up' })
}

// Compute camera transform in true 1:1 CSS pixels locking `anchorName` to its exact previous screen pixel with zero zoom drift.
export function computeAnchoredViewport(prevLayout, nextLayout, prevState, anchorName) {
    if (!prevLayout || !nextLayout || !prevState || !anchorName) return null
    const oldItem = prevLayout.byName && prevLayout.byName.get(anchorName)
    const newItem = nextLayout.byName && nextLayout.byName.get(anchorName)
    if (!oldItem || !newItem) return null

    const nextScale = Math.max(0.22, Math.min(3.0, Number(prevState.scale) || 1))
    const oldScreenX = prevState.tx + oldItem.x * nextScale
    const oldScreenY = prevState.ty + oldItem.y * nextScale

    return {
        scale: nextScale,
        tx: oldScreenX - newItem.x * nextScale,
        ty: oldScreenY - newItem.y * nextScale,
    }
}

function atomShapeSvg(item) {
    const r = item.r
    if (item.isComposite) {
        const hardRing = item.isHard ? `<circle class="st-hard-ring" cx="0" cy="0" r="${(r - 3.2).toFixed(1)}" />` : ''
        const foldRing = item.isCollapsed ? `<circle class="st-fold-ring" cx="0" cy="0" r="${(r + 4.5).toFixed(1)}" />` : ''
        return `${foldRing}<circle class="st-core" cx="0" cy="0" r="${r}" />${hardRing}`
    }
    const s = r * 2
    const hardRect = item.isHard ? `<rect class="st-hard-ring" x="${(-r + 3).toFixed(1)}" y="${(-r + 3).toFixed(1)}" width="${(s - 6).toFixed(1)}" height="${(s - 6).toFixed(1)}" rx="7.5" />` : ''
    return `<rect class="st-core" x="${(-r).toFixed(1)}" y="${(-r).toFixed(1)}" width="${s.toFixed(1)}" height="${s.toFixed(1)}" rx="10" />${hardRect}`
}

export function renderSkillTreeSvg(layout, state = {}) {
    const selectedName = state.selectedName || null
    const query = String(state.query || '').trim().toLowerCase()
    const ancestors = state.ancestors instanceof Set ? state.ancestors : new Set()
    const simPathSet = state.simPathSet instanceof Set ? state.simPathSet : new Set()
    const simHitName = state.simHitName || null
    const simCtxSet = state.simCtxSet instanceof Set ? state.simCtxSet : new Set()
    const changedNodes = state.changedNodes || new Set()
    const simHalted = !!state.simHalted
    const simActive = simPathSet.size > 0 || !!simHitName || simCtxSet.size > 0

    // Optional live impact overlay for Share / Import (in-place alternating light/dim anchored on selected node/subtree)
    const impact = state.impact && typeof state.impact === 'object' ? state.impact : null
    const impMode = impact ? String(impact.mode || '') : ''
    const impPhase = impact ? String(impact.phase || (impMode === 'share' ? 'scope' : 'after')) : ''
    const impAnchor = impact && impact.anchorName ? String(impact.anchorName) : ''
    const shareSet = impact && impact.shareSet instanceof Set ? impact.shareSet : new Set()

    const matchSet = new Set()
    if (query) {
        for (const item of layout.nodes) {
            const n = item.node || {}
            const lbl = n.label && typeof n.label === 'object' ? `${n.label.zh || ''} ${n.label.en || ''}` : ''
            if (`${item.name} ${item.label} ${n.about || ''} ${lbl}`.toLowerCase().includes(query)) {
                matchSet.add(item.name)
            }
        }
    }

    const VALID_MERGE_STATUS = new Set(['add', 'conflict', 'rename', 'excluded', 'protected', 'same'])
    const pillWidth = (txt, pad = 12, min = 42) => {
        let px = 0
        for (const ch of String(txt || '')) px += ch.charCodeAt(0) > 127 ? 10.5 : 6.6
        return Math.max(min, Math.round(px + pad))
    }

    const edgesHtml = layout.edges.map((edge) => {
        const onSelectedPath = ancestors.has(edge.from) && ancestors.has(edge.to)
        const onSimPath = simPathSet.has(edge.from) && simPathSet.has(edge.to)
        const toItem = layout.byName && layout.byName.get(edge.to)
        const isSimCtxEdge = onSimPath && toItem && (simCtxSet.has(edge.to) || toItem.atom === 'inject')
        const isSimStopEdge = onSimPath && simHalted && toItem && toItem.atom === 'stop'
        const queryActive = query.length > 0
        const queryHit = !queryActive || matchSet.has(edge.from) || matchSet.has(edge.to)
        const simDim = simActive && !onSimPath
        const isNewEdge = Boolean(toItem?.node?.preview_new)
        const rawToMs = toItem?.node?.merge_status
        const toMs = impMode === 'import' && VALID_MERGE_STATUS.has(rawToMs) ? rawToMs : ''
        const toSkipConflict = toMs === 'conflict' && toItem?.node?.merge_strategy === 'skip'
        const toMergeStatus = toMs
            ? (toSkipConflict
                ? (toItem?.node?.merge_is_existing ? '' : 'st-imp-conflict st-imp-skip')
                : `st-imp-${toMs}`)
            : ''
        const shareEdgeCls = impMode === 'share' ? (shareSet.has(edge.to) ? 'st-share-in' : 'st-share-out') : ''
        const cls = [
            'st-edge',
            edge.isSkeleton ? 'skeleton' : '',
            edge.enabled ? '' : 'dim',
            onSelectedPath && !simActive ? 'sel-path' : '',
            onSimPath ? (isSimStopEdge ? 'sim-stop' : (isSimCtxEdge ? 'sim-ctx' : 'sim-path')) : '',
            simDim ? 'sim-dim' : '',
            queryActive && !queryHit ? 'muted' : '',
            isNewEdge ? 'st-new-edge' : '',
            toMergeStatus,
            shareEdgeCls,
        ].filter(Boolean).join(' ')
        const ordHtml = edge.order !== null
            ? `<text class="st-ord${simDim ? ' sim-dim' : ''}" x="${edge.orderX}" y="${edge.orderY}" text-anchor="middle">${edge.order}</text>`
            : ''
        return `<path class="${cls}" d="${edge.d}" stroke-width="${edge.weight}" data-edge="${esc(edge.id)}" />${ordHtml}`
    }).join('')

    const nodesHtml = layout.nodes.map((item) => {
        const isSelected = selectedName === item.name
        const isOnSelPath = ancestors.has(item.name)
        const isSimHit = simHitName === item.name
        const isSimCtx = simCtxSet.has(item.name)
        const isSimPath = simPathSet.has(item.name)
        const isSimStop = (isSimHit || isSimPath) && simHalted && item.atom === 'stop'
        const isSimDim = simActive && !isSimPath && !isSimHit && !isSimCtx
        const isQueryMatch = query.length > 0 && matchSet.has(item.name)
        const isMuted = query.length > 0 && !isQueryMatch && !isSelected
        const isNewPreview = Boolean(item.node?.preview_new)
        const rawMs = item.node?.merge_status
        const ms = impMode === 'import' && VALID_MERGE_STATUS.has(rawMs) ? rawMs : ''
        const mStrat = item.node?.merge_strategy || ''
        const mIsExisting = Boolean(item.node?.merge_is_existing)
        const mReason = item.node?.merge_conflict_reason || ''
        const isConflictSkip = ms === 'conflict' && mStrat === 'skip'
        const isConflictOverwrite = ms === 'conflict' && mStrat === 'theirs'
        const isShareIn = impMode === 'share' && shareSet.has(item.name)
        const isShareRoot = impMode === 'share' && impAnchor && item.name === impAnchor
        const isImpAnchor = impMode === 'import' && impAnchor && item.name === impAnchor

        const msNodeCls = !ms
            ? (isImpAnchor ? 'st-imp-anchor' : '')
            : isConflictSkip
                ? `st-imp-conflict st-imp-skip${mIsExisting ? ' is-existing-keep' : ' is-ghost-skip'}`
                : `st-imp-${ms}`

        const cls = [
            'st-node',
            `atom-${item.atom}`,
            item.isComposite ? 'is-comp' : 'is-leaf',
            `tier-${item.tier}`,
            item.isCustom ? 'custom' : '',
            item.isHard ? 'hard' : '',
            item.isSkeleton ? 'skeleton' : '',
            item.isCollapsed ? 'collapsed' : '',
            item.lit ? 'lit' : '',
            item.enabled ? '' : 'dim',
            isSelected ? 'on' : '',
            isOnSelPath && !simActive ? 'sel-path' : '',
            isSimPath ? 'sim-path' : '',
            isSimHit ? 'sim-hit' : '',
            isSimCtx ? 'sim-ctx' : '',
            isSimStop ? 'sim-stop' : '',
            isSimDim ? 'sim-dim' : '',
            isQueryMatch ? 'q-hit' : '',
            isMuted && !changedNodes.has(item.name) ? 'muted' : '',
            isNewPreview ? 'st-new-preview' : '',
            msNodeCls,
            impMode === 'share' ? (isShareRoot ? 'st-share-in st-share-root' : (isShareIn ? 'st-share-in' : 'st-share-out')) : '',
        ].filter(Boolean).join(' ')

        const shortLabel = truncateLabel(item.label, 18)
        const hasRes = Boolean(item.resBadge)
        const labelAbove = layout.layoutMode === 'up' && item.depth > 0 && item.childrenCount === 0 && !item.hiddenCoreCount && !item.coreExpanded
        const labelY = labelAbove ? -(item.r + 14) : (item.r + (hasRes ? 25 : 18))

        // Unary guard diamond (when != always) at top-left edge of atom
        const gateSvg = item.hasGuard
            ? `<rect class="st-gate" x="${(-item.r - 3.5).toFixed(1)}" y="${(-item.r - 3.5).toFixed(1)}" width="7.5" height="7.5" rx="1.4" transform="rotate(45 ${(-item.r).toFixed(1)} ${(-item.r).toFixed(1)})" />`
            : ''

        // Unary cooldown badge at bottom-right
        const coolSvg = item.hasCooldown
            ? `<g class="st-cool" transform="translate(${(item.r - 1).toFixed(1)}, ${(item.r - 1).toFixed(1)})"><circle r="6.2" /><text x="0" y="2.8" text-anchor="middle">t</text></g>`
            : ''

        // Resource slot micro-tag below leaf (e.g. +5 memories, prog skill)
        let resSvg = ''
        if (hasRes) {
            const rw = Math.max(24, Math.round(item.resBadge.length * 6.4 + 10))
            resSvg = `<g class="st-res" transform="translate(0, ${(item.r + 2).toFixed(1)})">
                <rect x="${(-rw / 2).toFixed(1)}" y="-6.5" width="${rw}" height="13" rx="3.5" />
                <text x="0" y="3" text-anchor="middle">${esc(item.resBadge)}</text>
            </g>`
        }

        // Direct click-to-fold / unfold corner badge
        let foldBadge = ''
        if (item.isCollapsed && item.hiddenCount > 0) {
            const foldText = `${item.hiddenCount}`
            const fw = Math.max(19, Math.round(foldText.length * 6.8 + 10))
            foldBadge = `<g class="st-fold is-collapsed" data-bt-fold="${esc(item.name)}" transform="translate(${(item.r + 2).toFixed(1)}, ${(-item.r - 2).toFixed(1)})" role="button" aria-label="${esc(tt(`展开 ${item.hiddenCount} 个子节点`, `Expand ${item.hiddenCount} nodes`))}">
                <rect x="${(-fw / 2).toFixed(1)}" y="-9" width="${fw}" height="18" rx="9" />
                <text x="0" y="3.5" text-anchor="middle">${esc(foldText)}</text>
            </g>`
        } else if (item.canFold && item.childrenCount > 0) {
            foldBadge = `<g class="st-fold is-open" data-bt-fold="${esc(item.name)}" transform="translate(${(item.r + 2).toFixed(1)}, ${(-item.r - 2).toFixed(1)})" role="button" aria-label="${esc(tt('收拢分支', 'Collapse branch'))}">
                <rect x="-9" y="-9" width="18" height="18" rx="9" />
                <text x="0" y="3.5" text-anchor="middle">−</text>
            </g>`
        }

        // Core-skeleton pill in Learned mode (opens hidden builtin siblings locally in place)
        let coreBadge = ''
        if (item.hiddenCoreCount > 0 && !item.isCollapsed) {
            const coreTxt = tt(`+${item.hiddenCoreCount} 底座`, `+${item.hiddenCoreCount} core`)
            const cw = Math.max(52, Math.round(coreTxt.length * 6.8 + 14))
            coreBadge = `<g class="st-core-pill" data-bt-core-toggle="${esc(item.name)}" transform="translate(0, ${(labelY + 17).toFixed(1)})" role="button" aria-label="${esc(tt(`展开 ${item.hiddenCoreCount} 个系统底座节点`, `Show ${item.hiddenCoreCount} core nodes`))}">
                <rect x="${(-cw / 2).toFixed(1)}" y="-8.5" width="${cw}" height="17" rx="8.5" />
                <text x="0" y="3" text-anchor="middle">${esc(coreTxt)}</text>
            </g>`
        } else if (item.coreExpanded) {
            const hideTxt = tt('收起底座', 'Hide core')
            const cw = Math.max(54, Math.round(hideTxt.length * 6.8 + 14))
            coreBadge = `<g class="st-core-pill is-open" data-bt-core-toggle="${esc(item.name)}" transform="translate(0, ${(labelY + 17).toFixed(1)})" role="button" aria-label="${esc(hideTxt)}">
                <rect x="${(-cw / 2).toFixed(1)}" y="-8.5" width="${cw}" height="17" rx="8.5" />
                <text x="0" y="3" text-anchor="middle">${esc(hideTxt)}</text>
            </g>`
        }

        let newBadge = ''
        if (isNewPreview) {
            const txt = tt('+ 新建', '+ NEW')
            const bw = Math.max(34, Math.round(txt.length * 6.4 + 10))
            newBadge = `<g class="st-new-pill" transform="translate(${(item.r + bw / 2 + 3).toFixed(1)}, ${(-item.r + 2).toFixed(1)})">
                <rect x="${(-bw / 2).toFixed(1)}" y="-7" width="${bw}" height="14" rx="7" />
                <text x="0" y="3" text-anchor="middle">${esc(txt)}</text>
            </g>`
        } else if (ms && ms !== 'same') {
            const pillCls = isConflictSkip ? 'is-conflict-skip' : `is-${ms}`
            const txt = ms === 'add' ? tt('✓ 新增', '✓ ADD')
                : isConflictSkip ? (mIsExisting ? tt('保留原项', 'KEEP') : tt('冲突·跳过', 'SKIP·DIFF'))
                : isConflictOverwrite ? tt('↻ 覆盖', '↻ OVERWRITE')
                : ms === 'conflict' ? tt('~冲突', '~DIFF')
                : ms === 'rename' ? (mReason && mReason !== 'name' ? tt('✓ 并存', '✓ BOTH') : tt('✓ 重命名', '✓ RENAME'))
                : ms === 'excluded' ? tt('✕ 不导入', '✕ SKIP')
                : 'L4'
            const bw = pillWidth(txt, 14, 44)
            const pillTx = item.childrenCount > 0
                ? `0, ${(-item.r - 14).toFixed(1)}`
                : `${(item.r + bw / 2 + 3).toFixed(1)}, ${(-item.r + 2).toFixed(1)}`
            newBadge = `<g class="st-imp-pill ${esc(pillCls)}" transform="translate(${pillTx})">
                <rect x="${(-bw / 2).toFixed(1)}" y="-7" width="${bw}" height="14" rx="7" />
                <text x="0" y="3" text-anchor="middle">${esc(txt)}</text>
            </g>`
        } else if (isImpAnchor && impact?.customMount) {
            const txt = tt('↳ 挂载点', '↳ MOUNT')
            const bw = pillWidth(txt, 16, 52)
            newBadge = `<g class="st-imp-pill is-mount" transform="translate(0, ${(-item.r - 14).toFixed(1)})">
                <rect x="${(-bw / 2).toFixed(1)}" y="-7.5" width="${bw}" height="15" rx="7.5" />
                <text x="0" y="3" text-anchor="middle">${esc(txt)}</text>
            </g>`
        }

        const customDot = item.isCustom && !simActive && !isNewPreview
            ? `<circle class="st-custom-dot" cx="0" cy="${(-item.r - 5.5).toFixed(1)}" r="2.3" />`
            : ''

        const toggleHint = isConflictSkip
            ? tt('· 默认跳过冲突，点击可改重命名/并存/覆盖', '· Skipped by default; click to resolve')
            : (ms && ['add', 'conflict', 'rename', 'excluded'].includes(ms)
                ? tt('· 点击切换导入/不导入', '· Click to toggle import')
                : '')
        const titleParts = [
            item.label,
            item.name !== item.label ? `(${item.name})` : '',
            item.node?.about || '',
            item.uses ? `· ${item.uses}` : '',
            toggleHint,
        ].filter(Boolean).join(' ')

        const selAttrs = isNewPreview
            ? ' data-bt-preview-new="1" aria-hidden="true"'
            : ` data-bt-sel="${esc(item.name)}" data-bt-node="${esc(item.name)}" tabindex="0" role="button" aria-label="${esc(item.label)}"`

        return `<g class="${cls}" transform="translate(${item.x}, ${item.y})"${selAttrs}>
            <title>${esc(titleParts)}</title>
            ${changedNodes.has(item.name) ? `<circle class="st-history-ring" r="${item.r + 5}" aria-hidden="true" />` : ''}
            ${isShareRoot ? `<circle class="st-impact-anchor share" r="${item.r + 7}" aria-hidden="true" />` : ''}
            ${isImpAnchor ? `<circle class="st-impact-anchor import" r="${item.r + 7}" aria-hidden="true" />` : ''}
            ${atomShapeSvg(item)}
            ${ATOM_ICONS[item.atom] || ATOM_ICONS.nothing}
            ${gateSvg}
            ${coolSvg}
            ${customDot}
            ${newBadge}
            ${resSvg}
            ${foldBadge}
            ${coreBadge}
            <text class="st-lbl-text" x="0" y="${labelY}" text-anchor="middle">${esc(shortLabel)}</text>
        </g>`
    }).join('')

    const impAttrs = impMode ? ` data-st-impact="${esc(impMode)}" data-st-phase="${esc(impPhase)}"` : ''
    return `<svg class="st-svg" data-layout-w="${layout.width}" data-layout-h="${layout.height}"${impAttrs} xmlns="http://www.w3.org/2000/svg" role="img" aria-label="${esc(tt('生长行为树', 'Growing Behavior Tree'))}">
        <g class="st-vp" data-st-viewport>
            <g class="st-edges">${edgesHtml}</g>
            <g class="st-nodes">${nodesHtml}</g>
        </g>
    </svg>`
}

export function wireSkillTreeViewport(container, layout, opts = {}) {
    if (!container || typeof container.querySelector !== 'function') return null
    const svg = container.querySelector('.st-svg')
    const vp = container.querySelector('[data-st-viewport]')
    if (!svg || !vp) return null

    const state = { scale: 1, tx: 0, ty: 0 }
    const minScale = 0.22
    const maxScale = 3.0
    const zoomLabel = container.querySelector('[data-st-zoom-val]')

    const stageSize = () => {
        const rect = container.getBoundingClientRect ? container.getBoundingClientRect() : { width: 960, height: 560 }
        return {
            cw: Math.max(320, rect.width || 960),
            ch: Math.max(260, rect.height || 560),
        }
    }

    const apply = () => {
        vp.setAttribute('transform', `translate(${state.tx.toFixed(1)} ${state.ty.toFixed(1)}) scale(${state.scale.toFixed(3)})`)
        if (zoomLabel) zoomLabel.textContent = `${Math.round(state.scale * 100)}%`
    }

    const fit = () => {
        const { cw, ch } = stageSize()
        const fitScale = Math.min((cw - 48) / Math.max(1, layout.width), (ch - 64) / Math.max(1, layout.height))
        state.scale = Math.max(minScale, Math.min(1.0, fitScale))
        state.tx = (cw - layout.width * state.scale) / 2
        state.ty = (ch - layout.height * state.scale) / 2
        apply()
    }

    const viewportCenterSvg = () => {
        const { cw, ch } = stageSize()
        return { x: cw / 2, y: ch / 2 }
    }

    const zoomBy = (factor, anchorX = viewportCenterSvg().x, anchorY = viewportCenterSvg().y) => {
        const prev = state.scale
        const next = Math.max(minScale, Math.min(maxScale, prev * factor))
        if (Math.abs(next - prev) < 0.001) return
        const ratio = next / prev
        state.tx = anchorX - (anchorX - state.tx) * ratio
        state.ty = anchorY - (anchorY - state.ty) * ratio
        state.scale = next
        apply()
    }

    const zoomTo = (nextScale, anchorX = viewportCenterSvg().x, anchorY = viewportCenterSvg().y) => {
        const prev = state.scale
        const next = Math.max(minScale, Math.min(maxScale, nextScale))
        const ratio = next / Math.max(0.001, prev)
        state.tx = anchorX - (anchorX - state.tx) * ratio
        state.ty = anchorY - (anchorY - state.ty) * ratio
        state.scale = next
        apply()
    }

    const setState = (next) => {
        if (!next) return
        state.scale = next.scale
        state.tx = next.tx
        state.ty = next.ty
        apply()
    }

    const centerOnNode = (name) => {
        const item = layout.byName && layout.byName.get(name)
        if (!item) return
        const { cw, ch } = stageSize()
        state.scale = Math.max(state.scale, 1.0)
        state.tx = cw / 2 - item.x * state.scale
        state.ty = ch / 2 - item.y * state.scale
        apply()
    }

    let dragging = false
    let moved = false
    let startX = 0
    let startY = 0
    let origTx = 0
    let origTy = 0

    const clientToSvg = (e) => {
        const rect = svg.getBoundingClientRect ? svg.getBoundingClientRect() : { left: 0, top: 0 }
        return {
            x: e.clientX - rect.left,
            y: e.clientY - rect.top,
        }
    }

    svg.onpointerdown = (e) => {
        if (e.button !== 0) return
        if (e.target && e.target.closest && e.target.closest('[data-bt-sel], [data-bt-fold], [data-bt-core-toggle]')) return
        dragging = true
        moved = false
        startX = e.clientX
        startY = e.clientY
        origTx = state.tx
        origTy = state.ty
        container.classList.add('panning')
        if (svg.setPointerCapture) try { svg.setPointerCapture(e.pointerId) } catch {}
    }

    svg.onpointermove = (e) => {
        if (!dragging) return
        const dx = e.clientX - startX
        const dy = e.clientY - startY
        if (Math.abs(dx) > 3 || Math.abs(dy) > 3) moved = true
        state.tx = origTx + dx
        state.ty = origTy + dy
        apply()
    }

    const endDrag = () => {
        const wasClickBg = dragging && !moved
        dragging = false
        container.classList.remove('panning')
        if (wasClickBg && typeof opts.onBackgroundClick === 'function') {
            opts.onBackgroundClick()
        }
    }
    svg.onpointerup = endDrag
    svg.onpointercancel = () => { dragging = false; container.classList.remove('panning') }

    svg.ondblclick = (e) => {
        const nodeEl = e.target && e.target.closest ? e.target.closest('[data-bt-sel]') : null
        if (!nodeEl || typeof opts.onFold !== 'function') return
        const item = layout.byName && layout.byName.get(nodeEl.dataset.btSel)
        if (item && item.canFold) {
            e.stopPropagation()
            opts.onFold(item.name)
        }
    }

    svg.onwheel = (e) => {
        e.preventDefault()
        const pt = clientToSvg(e)
        zoomBy(e.deltaY < 0 ? 1.14 : 0.88, pt.x, pt.y)
    }

    svg.onkeydown = (e) => {
        if (e.key !== 'Enter' && e.key !== ' ') return
        const foldEl = e.target && e.target.closest ? e.target.closest('[data-bt-fold]') : null
        if (foldEl && typeof opts.onFold === 'function') {
            e.preventDefault()
            opts.onFold(foldEl.dataset.btFold)
            return
        }
        const nodeEl = e.target && e.target.closest ? e.target.closest('[data-bt-sel]') : null
        if (!nodeEl) return
        e.preventDefault()
        if (typeof opts.onSelect === 'function') opts.onSelect(nodeEl.dataset.btSel)
    }

    const zin = container.querySelector('[data-st-zoom-in]')
    const zout = container.querySelector('[data-st-zoom-out]')
    const zfit = container.querySelector('[data-st-zoom-fit]')
    if (zin) zin.onclick = (e) => { e.stopPropagation(); const c = viewportCenterSvg(); zoomBy(1.2, c.x, c.y) }
    if (zout) zout.onclick = (e) => { e.stopPropagation(); const c = viewportCenterSvg(); zoomBy(0.83, c.x, c.y) }
    if (zfit) zfit.onclick = (e) => { e.stopPropagation(); fit() }
    if (zoomLabel) zoomLabel.onclick = (e) => { e.stopPropagation(); const c = viewportCenterSvg(); zoomTo(1, c.x, c.y) }

    if (opts.initialState) setState(opts.initialState)
    else fit()

    return { fit, zoomBy, zoomTo, setState, centerOnNode, state, wasDragged: () => moved }
}
