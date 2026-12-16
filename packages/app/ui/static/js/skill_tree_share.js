// Pure Skill-Tree Share & Import panel templates and option builders (sibling to skill_tree_history.js).
import { esc, tt } from './i18n.js'
import { selectTriggerHtml } from './ui.js'
import { icon } from './icons.js'
import { displayNodeLabel } from './skill_tree.js'

// Shared sentinel & timing constants (SSOT across skill_tree_share.js & customizations.js)
export const SCOPE_ALL = '__all__' // Sentinel: export/import all custom subtrees rather than one named root
export const MOUNT_ORIGINAL = '__orig__' // Sentinel: keep each imported root under its original parent plane/branch
export const AUTO_PREVIEW_PREFIXES = ['st1:', 'https://gist.github.com/', 'gist:'] // Paste prefixes triggering instant preview
export const IMPACT_PULSE_MS = 2000 // Calm alternating light/dim preview cadence (disabled under reduced-motion)
export const PASTE_PREVIEW_DELAY_MS = 30 // One-tick settle delay so textarea.value reflects pasted text before parsing
const SHARE_PREVIEW_MAX_CHARS = 96 // Truncate copied st1: share code / URL preview line in the Share drawer

function countLabel(n, zhUnit, enOne, enMany) {
    return tt(`${n} ${zhUnit}`, `${n} ${n === 1 ? enOne : enMany}`)
}

function nodeKindName(kind) {
    if (kind === 'selector') return tt('选择组合 (Selector ?)', 'Selector (?)')
    if (kind === 'sequence') return tt('顺序组合 (Sequence →)', 'Sequence (→)')
    if (kind === 'parallel') return tt('并行组合 (Parallel ⇉)', 'Parallel (⇉)')
    return tt('叶节点', 'Leaf')
}

export const IMPORT_STRATEGY_OPTIONS = () => [
    { value: 'skip', label: tt('冲突时保留当前', 'Keep current on conflict') },
    { value: 'rename', label: tt('重命名保留双方', 'Keep both (rename)') },
    { value: 'theirs', label: tt('使用导入覆盖', 'Overwrite with incoming') },
]

export function subtreeHasCustom(node) {
    if (!node) return false
    if (node.name !== 'root' && node.invariant !== 'hard' && !node.core) return true
    return (node.children || []).some((ch) => subtreeHasCustom(ch))
}

export function cleanBundleForExport(bundle) {
    if (!bundle || typeof bundle !== 'object') return bundle
    const out = { ...bundle }
    delete out.share_code
    delete out.share_code_too_large
    return out
}

export function shareScopeOptions(curNode) {
    const canSubtree = !!(curNode && curNode.name && curNode.name !== 'root' && subtreeHasCustom(curNode))
    return [
        ...(canSubtree ? [{ value: curNode.name, label: `${tt('选中子树', 'Selected subtree')} · ${displayNodeLabel(curNode, 2)}` }] : []),
        { value: SCOPE_ALL, label: tt('全部自定义技能树', 'All custom skill tree') },
    ]
}

export function importSourceRootOptions(preview) {
    const avail = Array.isArray(preview?.available_roots) ? preview.available_roots : []
    return [
        { value: SCOPE_ALL, label: tt('全部来源子树', 'All source subtrees') },
        ...avail.map((r) => ({ value: r.name, label: `${r.name} (${r.count})` })),
    ]
}

export function importTargetOptions(situations) {
    return [
        { value: MOUNT_ORIGINAL, label: tt('保持原父节点', 'Keep original parent') },
        ...(situations || []).map((s) => ({ value: s.name, label: `${displayNodeLabel(s, 2)} (${s.name})` })),
    ]
}

export function renderSharePanelHtml(shareState, curNode) {
    const scopeOpts = shareScopeOptions(curNode)
    const curScope = scopeOpts.find((o) => o.value === shareState.scope) || scopeOpts[0]
    const b = shareState.bundle
    const hasNodes = Boolean(b && (b.nodes || []).length > 0)
    const useLink = Boolean(shareState.asLink || b?.share_code_too_large || (hasNodes && !b?.share_code))
    const summaryHtml = shareState.loading
        ? `<div class="bt-op-status">${tt('正在脱敏导出…', 'Scrubbing…')}</div>`
        : shareState.error
            ? `<div class="bt-op-status c-failed">✕ ${esc(shareState.error)}</div>`
            : b
                ? `<div class="bt-op-summary">
                    <span class="bt-op-badge add">${countLabel((b.nodes || []).length, '个节点', 'node', 'nodes')}</span>
                    <span class="bt-op-badge skill">${countLabel((b.skills || []).length, '个技能', 'skill', 'skills')}</span>
                    <span class="bt-op-badge">${tt(`排除 ${(b.scrubbed?.hard_invariants_excluded || []).length} L4`, `${(b.scrubbed?.hard_invariants_excluded || []).length} L4 excluded`)}</span>
                   </div>`
                : `<div class="bt-op-empty">${tt('无可分享的自定义节点', 'No custom nodes to share')}</div>`
    return `<div class="bt-op-panel" data-bt-op-panel="share">
        <div class="bt-op-head">
            <h3>${icon('share', 14)}${tt('分享技能树', 'Share skill tree')}</h3>
            <button type="button" class="b quiet" data-bt-op-close>${tt('返回', 'Back')}</button>
        </div>
        <div class="bt-op-scroll">
            <div class="bt-op-fields">
                <label><span>${tt('分享对象', 'Subtree scope')}</span>${selectTriggerHtml({ cls: 'field', value: curScope.value, label: curScope.label, attrs: 'data-sh-scope' })}</label>
                <label class="bt-sim-check"><input type="checkbox" data-sh-skills${shareState.includeSkills ? ' checked' : ''}>${tt('附带关联技能', 'Include skills')}</label>
                <label class="bt-sim-check"><input type="checkbox" data-sh-link${useLink ? ' checked' : ''}${b?.share_code_too_large ? ' disabled' : ''}>${tt('生成在线链接 (Gist)', 'Online link (Gist)')}</label>
            </div>
            ${summaryHtml}
            ${shareState.sharedValue ? `<div class="bt-op-row"><div class="bt-op-meta mono">${esc(shareState.sharedValue.length > SHARE_PREVIEW_MAX_CHARS ? `${shareState.sharedValue.slice(0, SHARE_PREVIEW_MAX_CHARS)}…` : shareState.sharedValue)}</div></div>` : ''}
            ${shareState.statusText ? `<div class="bt-op-meta">${esc(shareState.statusText)}</div>` : ''}
        </div>
        <div class="bt-op-foot">
            <button type="button" class="b" data-sh-dl${hasNodes ? '' : ' disabled'}>${tt('导出文件', 'Export file')}</button>
            <button type="button" class="b pri" data-sh-primary${hasNodes && !shareState.sharing ? '' : ' disabled'}>${shareState.sharing ? tt('生成中…', 'Sharing…') : tt('复制分享', 'Copy share')}</button>
        </div>
    </div>`
}

function conflictReasonText(n) {
    if (n.conflict_reason === 'trigger') return tt('同触发', 'Trigger')
    if (n.conflict_reason === 'duplicate') return tt('重复', 'Dup')
    return tt('同名', 'ID')
}

const NODE_KIND_GLYPH = { selector: '?', sequence: '→', parallel: '⇉', leaf: '•' }

function clipText(text, max = 68) {
    const s = String(text || '').trim()
    return s.length > max ? `${s.slice(0, max - 1)}…` : s
}

function formatWhenBrief(when) {
    if (!when || typeof when !== 'object') return ''
    if (when.always === true) return tt('总是触发', 'always')
    if (typeof when.event === 'string') {
        const match = when.match && typeof when.match === 'object'
            ? Object.entries(when.match).map(([k, v]) => `${k}=${v}`).join(', ')
            : ''
        return match ? `event: ${when.event} (${clipText(match, 34)})` : `event: ${when.event}`
    }
    if (Array.isArray(when.all)) {
        const parts = when.all.map((clause) => {
            if (!clause || typeof clause !== 'object') return ''
            if (clause.event) return `event:${clause.event}`
            if (clause.action) return `action:${Array.isArray(clause.action) ? clause.action.join('|') : clause.action}`
            if (clause.fact) return `${clause.fact}=${clause.is ?? clause.lte ?? clause.gte ?? '*'}`
            return ''
        }).filter(Boolean)
        if (parts.length) return clipText(parts.join(' & '), 68)
    }
    return clipText(JSON.stringify(when), 68)
}

function formatDoBrief(doObj) {
    if (!doObj || typeof doObj !== 'object') return ''
    if (typeof doObj.skill === 'string') return `${tt('运行技能', 'Run skill')} · ${doObj.skill}`
    if (doObj.inject && typeof doObj.inject === 'object') {
        const sk = Array.isArray(doObj.inject.skills) && doObj.inject.skills.length ? doObj.inject.skills.join(', ') : ''
        const tx = doObj.inject.text ? clipText(doObj.inject.text, 36) : ''
        return `${tt('注入上下文', 'Inject')} · ${[sk, tx].filter(Boolean).join(' · ') || tt('上下文', 'context')}`
    }
    if (doObj.stop && doObj.remind) return `${tt('停止并提醒', 'Stop & remind')} · ${clipText(doObj.remind, 40)}`
    if (doObj.stop) return tt('停止当前任务', 'Stop task')
    if (doObj.remind) return `${tt('提醒', 'Remind')} · ${clipText(doObj.remind, 44)}`
    if (doObj.nothing) return tt('静默忽略', 'Do nothing')
    if (doObj.wake) return tt('唤醒 Ghost Bot', 'Wake Ghost Bot')
    return clipText(JSON.stringify(doObj), 60)
}

function buildSubtreeForest(nodes) {
    const byName = new Map()
    const entries = (nodes || []).map((n) => {
        const item = { node: n, children: [], descCount: 0 }
        byName.set(n.name, item)
        if (n.final_name && n.final_name !== n.name) byName.set(n.final_name, item)
        return item
    })
    const roots = []
    for (const item of entries) {
        const par = item.node.resolved_parent ? byName.get(item.node.resolved_parent) : null
        if (par && par !== item) par.children.push(item)
        else roots.push(item)
    }
    const countDesc = (it) => {
        let total = 0
        for (const ch of it.children) total += 1 + countDesc(ch)
        it.descCount = total
        return total
    }
    roots.forEach(countDesc)
    return roots
}

function renderStrategyButtons(kind, name, st, renameLabel) {
    return `<div class="bt-op-res">
        <button type="button" class="b${st === 'skip' ? ' pri' : ' quiet'}" aria-pressed="${st === 'skip'}" data-imp-item-strat="skip" data-imp-kind="${kind}" data-imp-name="${esc(name)}">${tt('保留', 'Keep')}</button>
        <button type="button" class="b${st === 'rename' ? ' pri' : ' quiet'}" aria-pressed="${st === 'rename'}" data-imp-item-strat="rename" data-imp-kind="${kind}" data-imp-name="${esc(name)}">${renameLabel}</button>
        <button type="button" class="b${st === 'theirs' ? ' pri' : ' quiet'}" aria-pressed="${st === 'theirs'}" data-imp-item-strat="theirs" data-imp-kind="${kind}" data-imp-name="${esc(name)}">${tt('覆盖', 'Overwrite')}</button>
    </div>`
}

function renderNodeDetailBody(n, { childCount = 0, showConflictBtns = false } = {}) {
    const kindTxt = nodeKindName(n.kind)
    const whenTxt = formatWhenBrief(n.when)
    const doTxt = formatDoBrief(n.do)
    const conflictTarget = n.conflict_with && n.conflict_reason
        ? (n.conflict_reason === 'name'
            ? tt(`同名 · ${n.conflict_with}`, `Same ID · ${n.conflict_with}`)
            : n.conflict_reason === 'duplicate'
                ? tt(`重复 · ${n.conflict_with}`, `Duplicate · ${n.conflict_with}`)
                : tt(`同触发 · ${n.conflict_with}`, `Same trigger · ${n.conflict_with}`))
        : ''
    const btns = showConflictBtns && n.status === 'conflict'
        ? renderStrategyButtons('node', n.name, n.strategy, n.conflict_reason === 'name' ? tt('重命名', 'Rename') : tt('并存', 'Keep both'))
        : ''
    return `<div class="bt-op-detail">
        <div class="bt-op-kv-meta">
            ${n.resolved_parent ? `<span>↗ ${esc(n.resolved_parent)}</span>` : ''}
            <span>${esc(kindTxt)}</span>
            ${childCount > 0 ? `<span>${countLabel(childCount, '个子节点', 'child', 'children')}</span>` : ''}
        </div>
        ${conflictTarget ? `<div class="bt-op-kv is-warn"><b>${tt('冲突', 'Conflict')}</b><span>${esc(conflictTarget)}</span></div>` : ''}
        ${n.about ? `<div class="bt-op-kv"><b>${tt('说明', 'About')}</b><span>${esc(n.about)}</span></div>` : ''}
        ${whenTxt ? `<div class="bt-op-kv"><b>${tt('条件', 'When')}</b><span class="mono">${esc(whenTxt)}</span></div>` : ''}
        ${doTxt ? `<div class="bt-op-kv"><b>${tt('动作', 'Do')}</b><span>${esc(doTxt)}</span></div>` : ''}
        ${btns}
    </div>`
}

function renderConflictItem(n, activeNode) {
    const isExcl = n.status === 'excluded'
    const isOpen = activeNode === n.name
    const stratNote = isExcl ? ''
        : n.strategy === 'rename' ? ` · ${n.conflict_reason === 'name' ? tt('重命名', 'rename') : tt('并存', 'both')}`
        : n.strategy === 'theirs' ? ` · ${tt('覆盖', 'overwrite')}`
        : ` · ${tt('保留', 'keep')}`
    const badgeLabel = isExcl ? tt('不导入', 'skip') : `${conflictReasonText(n)}${stratNote}`
    const glyph = NODE_KIND_GLYPH[n.kind] || '•'
    return `<div class="bt-op-item is-conflict${isOpen ? ' is-open' : ''}${isExcl ? ' is-excluded' : ''}">
        <div class="bt-op-item-head">
            <input type="checkbox" class="bt-op-chk" data-imp-toggle="${esc(n.name)}"${isExcl ? '' : ' checked'} aria-label="${esc(n.final_name)}">
            <button type="button" class="bt-op-item-btn" data-imp-expand="${esc(n.name)}" data-imp-focus="${esc(n.final_name)}" aria-expanded="${isOpen}">
                <span class="bt-op-kind" aria-hidden="true">${glyph}</span>
                <span class="bt-op-name">${esc(n.final_name)}</span>
                <span class="bt-op-badge ${isExcl ? '' : 'conflict'}">${esc(badgeLabel)}</span>
                <span class="bt-op-chev" aria-hidden="true">${isOpen ? '▾' : '▸'}</span>
            </button>
        </div>
        ${isOpen ? renderNodeDetailBody(n, { showConflictBtns: true }) : ''}
    </div>`
}

function renderTreeNodeItem(entry, { depth = 0, hasNext = false, ancestorRails = [], activeNode = null, openBranches = null } = {}) {
    const n = entry.node
    const isExcl = n.status === 'excluded'
    const isProt = n.status === 'protected'
    const hasKids = entry.children.length > 0
    const isBranch = hasKids || (n.kind && n.kind !== 'leaf')
    const isBranchOpen = Boolean(hasKids && openBranches && openBranches.has(n.name))
    const isDetailOpen = activeNode === n.name
    const isExpanded = isDetailOpen || isBranchOpen
    const glyph = NODE_KIND_GLYPH[n.kind] || (isBranch ? '?' : '•')
    const guides = depth > 0
        ? `<span class="bt-op-guides" aria-hidden="true">${ancestorRails.map((cont) => `<i class="bt-op-rail${cont ? '' : ' is-blank'}"></i>`).join('')}<i class="bt-op-rail ${hasNext ? 'is-mid' : 'is-elbow'}"></i></span>`
        : ''
    const cntPill = entry.descCount > 0 ? `<span class="bt-op-cnt">${entry.descCount}</span>` : ''
    const stateLabel = n.status === 'add' ? tt('新增', 'add') : n.status === 'excluded' ? tt('不导入', 'skip') : 'L4'
    const nextRails = depth > 0 ? [...ancestorRails, hasNext] : []
    const childrenHtml = isBranchOpen
        ? `<div class="bt-op-children">${entry.children.map((ch, idx) => renderTreeNodeItem(ch, {
            depth: depth + 1,
            hasNext: idx < entry.children.length - 1,
            ancestorRails: nextRails,
            activeNode,
            openBranches,
        })).join('')}</div>`
        : ''
    return `<div class="bt-op-item${isBranch ? ' is-branch' : ''}${isExpanded ? ' is-open' : ''}${isExcl ? ' is-excluded' : ''}">
        <div class="bt-op-item-head">
            ${guides}
            <input type="checkbox" class="bt-op-chk" data-imp-toggle="${esc(n.name)}"${isExcl || isProt ? '' : ' checked'}${isProt ? ' disabled' : ''} aria-label="${esc(n.final_name)}">
            <button type="button" class="bt-op-item-btn" data-imp-expand="${esc(n.name)}" data-imp-has-kids="${hasKids ? '1' : '0'}" data-imp-focus="${esc(n.final_name)}" aria-expanded="${isExpanded}">
                <span class="bt-op-kind${isBranch ? ' is-branch' : ''}" aria-hidden="true">${glyph}</span>
                <span class="bt-op-name">${esc(n.final_name)}</span>
                ${cntPill}
                <span class="bt-op-state ${n.status === 'add' ? 'add' : ''}">${esc(stateLabel)}</span>
                <span class="bt-op-chev" aria-hidden="true">${isExpanded ? '▾' : '▸'}</span>
            </button>
        </div>
        ${isDetailOpen ? renderNodeDetailBody(n, { childCount: entry.descCount }) : ''}
        ${childrenHtml}
    </div>`
}

export function renderImportPanelHtml(app, importState, { situations = [] }) {
    const otherTrees = (app.identities || []).filter((i) => i.id !== app.identity.id && !i.moved)
    if (importState.sourceMode === 'identity' && (!importState.sourceIdentity || !otherTrees.some((i) => i.id === importState.sourceIdentity))) {
        importState.sourceIdentity = otherTrees[0]?.id || ''
    }
    const stratOpts = IMPORT_STRATEGY_OPTIONS()
    const curStrat = stratOpts.find((o) => o.value === importState.defaultStrategy) || stratOpts[0]

    let sourceCtrl = ''
    if (importState.sourceMode === 'identity') {
        const curId = otherTrees.find((i) => i.id === importState.sourceIdentity) || otherTrees[0]
        sourceCtrl = curId
            ? `<div class="bt-op-field"><span>${tt('来源树', 'Source tree')}</span>
                <div class="bt-op-inline">
                    ${selectTriggerHtml({ cls: 'field', value: curId.id, label: curId.name || curId.id, attrs: 'data-imp-src-id' })}
                    <button type="button" class="b quiet" data-imp-load>${tt('预览', 'Preview')}</button>
                </div>
               </div>`
            : `<div class="bt-op-empty">${tt('暂无其他本地技能树', 'No other local trees')}</div>`
    } else {
        sourceCtrl = `<div class="bt-op-field"><span>${tt('分享内容或文件', 'Share code, link, JSON, or file')}</span>
            <textarea class="field mono bt-op-drop" rows="3" data-imp-smart placeholder="st1:… / https://gist.github.com/… / github:owner/repo" spellcheck="false" aria-label="${esc(tt('分享内容或文件', 'Share code, link, JSON, or file'))}">${esc(importState.smartInput)}</textarea>
            <div class="bt-op-inline">
                <label class="b bt-file-btn" tabindex="0" role="button">
                    <input type="file" accept=".json,.skilltree.json" data-imp-file hidden>
                    ${icon('file', 13)}<span>${esc(importState.fileName || tt('选择文件', 'Choose file'))}</span>
                </label>
                <button type="button" class="b quiet" data-imp-load>${tt('预览', 'Preview')}</button>
            </div>
        </div>`
    }

    const p = importState.preview
    const srcRootOpts = importSourceRootOptions(p)
    const curSrcRoot = srcRootOpts.find((o) => o.value === importState.sourceRoot) || srcRootOpts[0]
    const targetOpts = importTargetOptions(situations)
    const curTarget = targetOpts.find((o) => o.value === importState.targetParent) || targetOpts[0]
    const visibleNodes = (p?.nodes || []).filter((n) => n.status !== 'same')
    const conflictNodes = visibleNodes.filter((n) => n.status === 'conflict' || (n.status === 'excluded' && Boolean(n.conflict_reason)))
    const conflictSkills = (p?.skills || []).filter((s) => s.status === 'conflict')
    const otherNodes = visibleNodes.filter((n) => !conflictNodes.includes(n))
    const subtreeForest = buildSubtreeForest(otherNodes)
    const activeNode = importState.activeNode || null
    const openBranches = importState.openBranches instanceof Set ? importState.openBranches : null
    const optsDigest = [
        importState.sourceRoot !== SCOPE_ALL ? curSrcRoot.label : '',
        importState.targetParent !== MOUNT_ORIGINAL ? curTarget.label : tt('原父节点', 'Orig parent'),
        curStrat.value === 'skip' ? tt('保留当前', 'Keep') : curStrat.value === 'rename' ? tt('重命名', 'Rename') : tt('覆盖', 'Overwrite'),
        !importState.enableImported ? tt('先停用', 'Disabled') : '',
    ].filter(Boolean).join(' · ')
    const optsHtml = p
        ? `<details class="bt-op-opts" data-imp-opts${importState.optsOpen ? ' open' : ''}>
            <summary><span>${tt('导入选项', 'Options')}</span><small>${esc(optsDigest)}</small></summary>
            <div class="bt-op-opts-body">
                ${srcRootOpts.length > 2 ? `<label><span>${tt('来源子树', 'Source subtree')}</span>${selectTriggerHtml({ cls: 'field', value: curSrcRoot.value, label: curSrcRoot.label, attrs: 'data-imp-src-root' })}</label>` : ''}
                <label><span>${tt('挂载到节点', 'Mount under')}</span>${selectTriggerHtml({ cls: 'field', value: curTarget.value, label: curTarget.label, attrs: 'data-imp-target' })}</label>
                <label><span>${tt('默认冲突策略', 'Conflict strategy')}</span>${selectTriggerHtml({ cls: 'field', value: curStrat.value, label: curStrat.label, attrs: 'data-imp-strat' })}</label>
                <label class="bt-sim-check"><input type="checkbox" data-imp-disabled${importState.enableImported ? '' : ' checked'}>${tt('导入后先停用', 'Import disabled')}</label>
            </div>
           </details>`
        : ''

    const summaryHtml = importState.loading
        ? `<div class="bt-op-status">${tt('正在生成预览…', 'Previewing…')}</div>`
        : importState.error
            ? `<div class="bt-op-status c-failed">✕ ${esc(importState.error)}</div>`
            : p
                ? `<div class="bt-op-summary">
                    <span class="bt-op-badge add">+${countLabel(p.summary.nodes_add, '节点', 'node', 'nodes')}</span>
                    ${p.summary.nodes_conflict ? `<span class="bt-op-badge conflict">~${countLabel(p.summary.nodes_conflict, '冲突', 'conflict', 'conflicts')}</span>` : ''}
                    ${p.summary.nodes_excluded ? `<span class="bt-op-badge">${p.summary.nodes_excluded} ${tt('不导入', 'skip')}</span>` : ''}
                    ${p.summary.skills_add ? `<span class="bt-op-badge skill">+${countLabel(p.summary.skills_add, '技能', 'skill', 'skills')}</span>` : ''}
                    ${p.summary.skills_conflict ? `<span class="bt-op-badge conflict">~${countLabel(p.summary.skills_conflict, '技能冲突', 'skill conflict', 'skill conflicts')}</span>` : ''}
                    ${p.summary.nodes_protected ? `<span class="bt-op-badge">${p.summary.nodes_protected} L4</span>` : ''}
                   </div>
                   ${conflictNodes.length ? `<div class="bt-op-sec-head">${tt(`需要处理 (${conflictNodes.length})`, `Conflicts (${conflictNodes.length})`)}</div>
                   <div class="bt-op-list-box">${conflictNodes.map((n) => renderConflictItem(n, activeNode)).join('')}</div>` : ''}
                   ${conflictSkills.length ? `<div class="bt-op-sec-head">${tt(`技能冲突 (${conflictSkills.length})`, `Skill conflicts (${conflictSkills.length})`)}</div>
                   <div class="bt-op-list-box">${conflictSkills.map((sk) => `<div class="bt-op-item is-conflict is-open">
                       <div class="bt-op-item-head"><span class="bt-op-name">${esc(sk.final_name || sk.name)}</span><span class="bt-op-badge conflict">${esc(sk.strategy === 'rename' ? tt('重命名', 'rename') : sk.strategy === 'theirs' ? tt('覆盖', 'overwrite') : tt('保留', 'keep'))}</span></div>
                       <div class="bt-op-detail">${renderStrategyButtons('skill', sk.name, sk.strategy, tt('重命名', 'Rename'))}</div>
                   </div>`).join('')}</div>` : ''}
                   ${subtreeForest.length ? `<div class="bt-op-sec-head">${tt(`待导入子树 (${otherNodes.length})`, `Subtrees (${otherNodes.length})`)}</div>
                   <div class="bt-op-list-box">${subtreeForest.map((entry) => renderTreeNodeItem(entry, { depth: 0, activeNode, openBranches })).join('')}</div>` : ''}`
                : ''

    const canApply = Boolean(p && p.summary && p.summary.total_changes > 0 && !importState.applying)
    return `<div class="bt-op-panel" data-bt-op-panel="import">
        <div class="bt-op-head">
            <h3>${icon('merge', 14)}${tt('导入技能树', 'Import skill tree')}</h3>
            <button type="button" class="b quiet" data-bt-op-close>${tt('返回', 'Back')}</button>
        </div>
        <div class="bt-op-scroll">
            <div class="bt-view-sw" role="group" aria-label="${esc(tt('导入来源', 'Import source'))}">
                <button type="button" class="${importState.sourceMode === 'identity' ? 'on' : ''}" aria-pressed="${importState.sourceMode === 'identity'}" data-imp-mode="identity">${tt('其他树', 'Other tree')}</button>
                <button type="button" class="${importState.sourceMode === 'input' ? 'on' : ''}" aria-pressed="${importState.sourceMode === 'input'}" data-imp-mode="input">${tt('分享导入', 'Share / File')}</button>
            </div>
            <div class="bt-op-fields">
                ${sourceCtrl}
                ${optsHtml}
            </div>
            ${summaryHtml}
        </div>
        <div class="bt-op-foot">
            <button type="button" class="b quiet" data-bt-op-close>${tt('取消', 'Cancel')}</button>
            <button type="button" class="b pri" data-imp-apply${canApply ? '' : ' disabled'}>${tt('应用导入', 'Apply import')}</button>
        </div>
    </div>`
}

export function renderImpactBarHtml(treeOpMode, shareState, importState) {
    if (treeOpMode === 'share' && shareState.bundle) {
        const n = (shareState.bundle.nodes || []).length
        const s = (shareState.bundle.skills || []).length
        return `<i class="st-imp-dot share"></i>
            <span class="st-imp-text">${tt('分享范围：', 'Sharing ')}${countLabel(n, '节点', 'node', 'nodes')} · ${countLabel(s, '技能', 'skill', 'skills')}</span>`
    }
    if (treeOpMode === 'import' && importState.preview) {
        const sm = importState.preview.summary || {}
        const mounted = importState.targetParent && importState.targetParent !== MOUNT_ORIGINAL ? importState.targetParent : ''
        return `<i class="st-imp-dot import"></i>
            <span class="st-imp-text">${mounted ? `${tt('挂载', 'Mount')}: ${esc(mounted)} · ` : ''}+${countLabel(sm.nodes_add || 0, '节点', 'node', 'nodes')}${sm.nodes_conflict ? ` · ~${countLabel(sm.nodes_conflict, '冲突', 'conflict', 'conflicts')}` : ''}${sm.nodes_excluded ? ` · ${sm.nodes_excluded} ${tt('不导入', 'skip')}` : ''}</span>
            ${mounted ? `<button type="button" class="b quiet" data-imp-reset-mount>${tt('恢复原父节点', 'Reset mount')}</button>` : ''}`
    }
    return ''
}
