// Settings › Connectors. The list is the connectors page of Claude and ChatGPT: what is
// connected, each with its state and what can be done with it, and a way to add one. Four
// kinds are listed the same way, each with add, remove and test: chat channels, MCP servers,
// external agents (ACP) and sources of skills.
//
// Channels are Hermes Desktop's Messaging set-up, with one difference that is the plan's: the
// page knows no chat service. The kinds are whatever the installed channel packages declare
// (GET /api/agent/channels → kinds), and every step of connecting an account (its fields,
// its login, its groups, binding the owner) is drawn from that declaration in the order it
// gives. With no channel package installed, the page says where channels come from.
import { esc, tt, when } from '../i18n.js'
import { get, post, failed } from '../api.js'
import { $, $$, on, dialog, closeDialog, refocus, press, confirm, said, toast, steps, row, mark, act, empty, problem, radios, toggle, ic, menu, selectTriggerHtml, wireSelect } from '../ui.js'
import { icon } from '../icons.js'
import { clearOfferedCache } from '../models.js'
import { said as words } from '../names.js'
import { botAccessPillHtml, openBotAccessMenu } from '../bot_access.js'

export const identity = false
let c = null
let kinds = [] // the channel kinds the installed packages declare
let accessIdentities = [] // per-bot access snapshots from /api/agent/access
const openTools = new Set() // MCP servers whose tools are shown
// The MCP page of Customizations: which half it shows, what is searched, the directory as
// last loaded, and the registry's answer to the last search.
let mcpView = 'installed'
let mcpQuery = ''
let dir = null
let found = { q: '', registry: [], problem: '' }
let searching = null
const looked = new Map() // skill source → what its last look found

const fail = (d, r) => { d.querySelector('.res').innerHTML = `<span class="c-failed">✕ ${esc(r.error || tt('操作失败', 'Action failed'))}</span>${r.fix ? `<small class="fix">${esc(r.fix)}</small>` : ''}` }
const busy = (d, text) => { d.querySelector('.res').innerHTML = `<span class="spin"></span>${esc(text)}` }
const foot = (yes, { back = '' } = {}) => `<div class="row"><span class="res" role="status"></span><button type="button" class="btn quiet" data-no>${back || tt('取消', 'Cancel')}</button><button type="button" class="btn" data-default>${esc(yes)}</button></div>`
// a command line as its words: quotes keep spaces together
const argv = (text) => (String(text).match(/"[^"]*"|'[^']*'|\S+/g) || []).map((w) => w.replace(/^(["'])(.*)\1$/, '$2'))
const pairs = (text, cut) => Object.fromEntries(String(text).split(/\r?\n/).map((l) => l.trim()).filter(Boolean).map((l) => { const at = l.indexOf(cut); return at < 0 ? [l, ''] : [l.slice(0, at).trim(), l.slice(at + 1).trim()] }))

const STATE = { logged_in: ['已连接', 'connected', 'eff'], waiting_login: ['等待登录', 'waiting for login', 'prop'], starting: ['正在启动', 'starting', 'prop'], unavailable: ['用不了', 'unavailable', 'failed'] }
const kindOf = (name) => kinds.find((k) => k.kind === name)

export function setConnectorsCtx(ctx) { c = ctx }
export function openSourceAddDialog() { return sourceAdd() }

function renderChannelsHtml(ctx, ch, { retired = false } = {}) {
    kinds = (ch && ch.kinds) || []
    if (!ch) return problem(failed.get('/api/agent/channels'), { title: tt('无法加载渠道列表', 'Failed to load channels'), retry: 'settings' })
    const accounts = ch.channels || []
    const pending = accounts.flatMap((a) => (a.pending || []).map((p) => ({ ...p, account: a.account, title: a.title || a.account })))
    const broken = Object.entries(ch.problems || {})
    let channels = broken.map(([kind, why]) => row({ title: esc(kind), sub: esc(why), marks: mark(tt('清单解析失败', 'invalid manifest'), 'failed') })).join('')
        + accounts.map((a) => {
            const k = kindOf(a.kind) || {}, st = STATE[a.state] || [a.state, a.state, 'prop']
            const entered = Object.keys(a.entered || {}).length
            return row({ title: esc(a.title || a.account), sub: esc([(words(a.name || k.name) || a.kind) === (a.title || a.account) ? a.account : words(a.name || k.name) || a.kind, a.identity, entered ? tt(`已加入 ${entered} 个群组`, `in ${entered} group${entered === 1 ? '' : 's'}`) : '',
                k.owner ? (a.owner ? tt(`主人：${a.owner}`, `owner: ${a.owner}`) : tt('未绑定账号', 'owner not bound')) : '', a.problem].filter(Boolean).join(' · ')),
                marks: mark(tt(st[0], st[1]), st[2]),
                actions: retired ? ''
                    : act(tt('测试', 'Test'), 'channel-test', a.account) + (a.state !== 'logged_in' && k.login ? act(tt('登录…', 'Log in…'), 'channel-step', a.account, { more: 'data-step="login"' }) : '')
                    + (k.groups && a.state === 'logged_in' ? act(tt('群…', 'Groups…'), 'channel-step', a.account, { more: 'data-step="groups"' }) : '')
                    + (k.owner && !a.owner && a.state === 'logged_in' ? act(tt('绑定账号…', 'Bind owner…'), 'channel-step', a.account, { more: 'data-step="owner"' }) : '')
                    + ((k.fields || []).length ? act(tt('设置…', 'Settings…'), 'channel-settings', a.account) : '') + act(tt('移除', 'Remove'), 'channel-remove', a.account, { danger: true }) })
        }).join('')
        + pending.map((p) => row({ title: `${esc(p.name || p.user || tt('有人', 'Someone'))} <span class="code">${esc(p.code)}</span>`, sub: esc(tt(`请求在“${p.title}”中私聊`, `requested to message in "${p.title}"`) + (p.expires ? ` · ${tt('到', 'until')} ${when(p.expires, { day: false })}` : '')),
            marks: mark(tt('待批准', 'pending'), 'prop'), actions: retired ? '' : act(tt('批准', 'Approve'), 'channel-pair', p.account, { more: `data-code="${esc(p.code)}"` }) })).join('')
    if (!accounts.length && !broken.length) {
        channels = kinds.length ? empty(tt('暂无已连接渠道', 'No channels connected'), '')
            : empty(tt('尚未安装渠道扩展包', 'No channel packages installed'), '', retired ? '' : `<div class="st-acts"><button type="button" class="b" data-act="settings-jump" data-arg="packages">${tt('去扩展包…', 'Go to Packages…')}</button></div>`)
    }
    if (kinds.length && !retired) channels += `<div class="btns"><button type="button" class="b" data-act="channel-add">${icon('plus', 14)}${tt('添加渠道…', 'Add a channel…')}</button></div>`
    return channels
}

function renderAcpHtml(acp) {
    const agents = (acp && acp.agents) || []
    return !acp ? problem(failed.get('/api/app/acp'), { title: tt('无法加载外部代理', 'Failed to load external agents'), retry: 'settings' })
        : (agents.length ? agents.map((a) => {
            const ver = a.update_available && a.installed_version && a.version ? `${a.installed_version} → ${a.version}` : (a.installed_version || a.version || '')
            const canUpdate = a.state === 'connected' && a.source !== 'custom' && Boolean(a.installed_version || a.version)
            return row({ title: esc(a.name || a.id), sub: esc([a.id, ver, a.signed_in === false ? tt(`未登录：${a.sign_in}`, `not signed in: ${a.sign_in}`) : a.plan ? tt(`用${a.plan === 'your Claude plan' ? '你的 Claude 订阅' : a.plan === 'your ChatGPT plan' ? '你的 ChatGPT 订阅' : a.plan}`, `uses ${a.plan}`) : ''].filter(Boolean).join(' · ')),
                marks: mark({ connected: tt('已连接', 'connected'), found: tt('本机已安装', 'installed'), available: tt('目录可用', 'in registry') }[a.state] || a.state, a.state === 'connected' ? 'eff' : 'prop')
                    + (a.signed_in === true ? mark(tt('已登录', 'signed in'), 'eff') : a.signed_in === false ? mark(tt('未登录', 'not signed in'), 'prop') : '')
                    + (a.update_available ? mark(tt('可更新', 'update available'), 'prop') : ''),
                actions: `<button type="button" class="lb" data-act="acp-test" data-arg="${esc(a.id)}" data-tip="${tt('测试：会用一次这个工具的订阅额度', 'Test: uses your plan in this tool once')}">${tt('测试', 'Test')}</button>`
                    + (canUpdate ? act(tt('更新', 'Update'), 'acp-update', a.id) : '')
                    + (a.source === 'found' ? '' : act(tt('移除', 'Remove'), 'acp-remove', a.id, { danger: true })) })
        }).join('')
            : empty(tt('暂无外部代理', 'No external agents'), ''))
        + `<div class="btns"><button type="button" class="b" data-act="acp-add">${icon('plus', 14)}${tt('添加外部 agent…', 'Add an external agent…')}</button></div>`
}

export async function drawAcpSection(ctx) {
    c = ctx
    const acp = await ctx.get('/api/app/acp')
    return `<div class="lg">${tt('外部 agent（ACP）', 'External agents (ACP)')}</div>${renderAcpHtml(acp)}`
}

export async function drawChannelsPage(ctx) {
    c = ctx
    const identRow = ((ctx.app && ctx.app.identities) || []).find((i) => i.id === ctx.id)
    const retired = !!(identRow && identRow.moved)
    const ch = await ctx.get('/api/agent/channels', { identity: ctx.id })
    return `<div class="lg">${tt('渠道', 'Channels')}</div>${renderChannelsHtml(ctx, ch, { retired })}`
}

export async function draw(ctx, { only = 'mcp', mcp: withMcp = true } = {}) {
    c = ctx
    const wantIdentity = only === 'all' || only === 'identity'
    const wantGlobal = only === 'all' || only === 'global'
    const wantMcp = (only === 'mcp' || wantGlobal) && withMcp
    const [ch, mcp, acp, sources, listed, accessSnap] = await Promise.all([
        wantIdentity ? ctx.get('/api/agent/channels', { identity: ctx.id }) : null,
        wantMcp ? ctx.get('/api/app/mcp') : null,
        wantGlobal ? ctx.get('/api/app/acp') : null,
        wantIdentity ? ctx.get('/api/agent/skill_sources', { identity: ctx.id }) : null,
        wantMcp ? ctx.get('/api/app/mcp_directory') : null,
        wantMcp ? ctx.get('/api/agent/access') : null,
    ])
    if (listed) dir = listed
    if (accessSnap && Array.isArray(accessSnap.identities)) accessIdentities = accessSnap.identities
    if (only === 'mcp') {
        return `<div data-mcp-page>${mcpBlock(mcp)}</div>`
    }
    const channels = wantIdentity ? renderChannelsHtml(ctx, ch) : ''
    const mcpHtml = wantMcp ? `<div data-mcp-page>${mcpBlock(mcp)}</div>` : ''
    const acpHtml = wantGlobal ? renderAcpHtml(acp) : ''
    const list = (sources && sources.sources) || []
    const srcHtml = !sources ? problem(failed.get('/api/agent/skill_sources'), { title: tt('无法加载技能来源', 'Failed to load skill sources'), retry: 'settings' })
        : (list.length ? list.map((s) => row({ title: esc(s.from), sub: esc([{ path: tt('这台电脑上的文件夹', 'a folder on this computer'), git: tt('一个仓库', 'a repository'), url: tt('一个地址', 'an address') }[s.kind] || s.kind,
            tt(`${(s.skills || []).length} 个技能：`, `${(s.skills || []).length} skill${(s.skills || []).length === 1 ? '' : 's'}: `) + (s.skills || []).map((k) => k.name + (k.there === false ? tt('（已删）', ' (removed)') : '')).join(tt('、', ', ')),
            s.checked ? tt(`上次同步 ${when(s.checked)}`, `last synced ${when(s.checked)}`) : ''].filter(Boolean).join(' · ')),
            actions: act(tt('测试', 'Test'), 'source-test', s.id) + act(tt('更新', 'Update'), 'source-update', s.id) + act(tt('移除…', 'Remove…'), 'source-remove', s.id, { danger: true }),
            more: looked.get(s.id) ? `<div class="ld"><p>${tt('当前包含：', 'Contains:')}</p><ul class="tools">${looked.get(s.id).map((k) => `<li><code>${esc(k.name)}</code> ${esc(k.description || '')}</li>`).join('')}</ul></div>` : '' })).join('')
            : empty(tt('暂无技能来源', 'No skill sources'), ''))
        + `<div class="btns"><button type="button" class="b" data-act="source-add">${icon('plus', 14)}${tt('添加技能来源…', 'Add a skill source…')}</button></div>`
    let out = ''
    if (wantGlobal) {
        if (withMcp) out += mcpHtml
        out += `<div class="lg">${tt('外部 agent（ACP）', 'External agents (ACP)')}</div>${acpHtml}`
    }
    if (wantIdentity) {
        out += `<div class="lg">${tt('渠道', 'Channels')}</div>${channels}`
        out += `<div class="lg">${tt('技能来源', 'Skill sources')}</div>${srcHtml}`
    }
    return out
}

// ── channels: every step drawn from the kind's declaration ──
const STEP = { kind: ['渠道', 'Channel'], policies: ['身份和设置', 'Identity and settings'], login: ['登录', 'Log in'], groups: ['群', 'Groups'], owner: ['主人', 'Owner'] }
const channel = (body) => post('/api/agent/channels', body)
function wireSelects(root) {
    if (!root) return
    $$('[data-select-choices]', root).forEach((btn) => {
        let options = []
        try { options = JSON.parse(btn.dataset.selectChoices || '[]') } catch { options = [] }
        wireSelect(btn, { options, value: btn.dataset.value || '' })
    })
}
// one declared field as a control
function field(f, value) {
    const v = value !== undefined ? value : f.default
    const label = esc(words(f.label) || f.id), help = words(f.help)
    let control
    if (f.kind === 'choice') {
        const opts = (f.choices || []).map((o) => ({ value: String(o.value), label: String(words(o) || o.value) }))
        const hit = opts.find((o) => o.value === String(v ?? '')) || opts[0]
        control = selectTriggerHtml({
            cls: 'field',
            value: hit ? hit.value : String(v ?? ''),
            label: hit ? hit.label : String(v ?? ''),
            attrs: `data-f="${esc(f.id)}" data-select-choices="${esc(JSON.stringify(opts))}"`,
        })
    } else if (f.kind === 'bool') return `<label class="check"><input type="checkbox" data-f="${esc(f.id)}"${v ? ' checked' : ''}><span>${label}${help ? `<small>${esc(help)}</small>` : ''}</span></label>`
    else control = `<input class="field" data-f="${esc(f.id)}" ${f.kind === 'secret' ? 'type="password" autocomplete="off"' : 'type="text" spellcheck="false"'} value="${f.kind === 'secret' ? '' : esc(v ?? '')}"${f.required ? ' required' : ''}>`
    return `<label><span>${label}${f.required ? ' *' : ''}</span>${control}</label>${help ? `<p class="note fh">${esc(help)}</p>` : ''}`
}
function values(d, fields) {
    const out = {}
    for (const f of fields) {
        const node = d.querySelector(`[data-f="${f.id}"]`)
        if (!node) continue
        const v = f.kind === 'bool' ? node.checked : node.value
        if (f.kind === 'secret' && !v) continue // nothing typed: the one that is kept stays
        out[f.id] = v
    }
    return out
}

// The flow of connecting an account: the kind's own steps, in its order. `from`: the step to
// start at for an account that exists already.
async function connect({ kind = null, account = null, from = null, who = c.id } = {}) {
    const k = kind && kindOf(kind)
    const order = k ? k.steps : []
    const names = (at) => steps([...(account || kinds.length === 1 ? [] : ['kind']), ...order].map((s) => tt(STEP[s][0], STEP[s][1])), at + (account || kinds.length === 1 ? 0 : 1))
    const next = (step) => { const at = order.indexOf(step); return at >= 0 && at + 1 < order.length ? order[at + 1] : null }
    const done = () => { closeDialog(); c.app.refresh(); c.reload() }
    const go = (step) => (step ? connect({ kind, account, from: step, who }) : done())
    // 0. which channel, of those the installed packages declare
    if (!k) {
        const d = dialog(`${steps(['kind', 'policies'].map((s) => tt(STEP[s][0], STEP[s][1])).concat('…'), 0)}<h5>${tt('选择渠道', 'Select channel')}</h5>
<div role="radiogroup" aria-label="${tt('渠道', 'Channel')}">${kinds.map((x, i) => `<button type="button" class="opt${i === 0 ? ' on' : ''}" role="radio" aria-checked="${i === 0}"${i === 0 ? ' autofocus' : ''} data-kind="${esc(x.kind)}"><b>${esc(words(x.name) || x.kind)}</b><small>${esc(words(x.about))} · ${tt('来自扩展包', 'from the package')} ${esc(x.package)}</small></button>`).join('')}</div>` + foot(tt('下一步', 'Next')))
        let chosen = kinds[0].kind
        radios(d.querySelector('[role="radiogroup"]'), (b) => { chosen = b.dataset.kind }, { enter: true })
        $$('[data-kind]', d).forEach((b) => { b.ondblclick = () => connect({ kind: b.dataset.kind }) })
        d.querySelector('[data-no]').onclick = closeDialog
        d.querySelector('[data-default]').onclick = () => connect({ kind: chosen })
        return
    }
    const step = from || order[0]
    const at = order.indexOf(step)
    const title = esc(words(k.name) || k.kind)
    if (step === 'policies') {
        // 1. whose it is, and what the kind asks for
        const whoOpts = c.app.identities.map((i) => ({ value: String(i.id), label: `${i.name || i.id} (${i.id})` }))
        const curWho = whoOpts.find((o) => o.value === String(who)) || whoOpts[0]
        const d = dialog(`${names(at)}<h5>${tt('添加渠道', 'Add a channel')} · ${title}</h5>
<label><span>${tt('归属身份', 'Identity')}</span>${selectTriggerHtml({ cls: 'field', value: curWho ? curWho.value : String(who || ''), label: curWho ? curWho.label : String(who || ''), attrs: `data-who data-select-choices="${esc(JSON.stringify(whoOpts))}"` })}</label>
${(k.fields || []).map((f) => field(f)).join('')}` + foot(tt('添加', 'Add')))
        wireSelects(d)
        d.querySelector('[data-no]').onclick = closeDialog
        press(d.querySelector('[data-default]'), async () => {
            const owner = d.querySelector('[data-who]').value
            busy(d, tt('正在添加并启动…', 'Adding and starting…'))
            const r = await channel({ identity: owner, action: 'add', kind: k.kind, values: values(d, k.fields || []) })
            if (!r.ok) return fail(d, r)
            return connect({ kind, account: r.data.account, from: next('policies'), who: owner })
        })
        return
    }
    if (!step) return done()
    if (step === 'login') {
        // 2. the account logs in, in whatever way its kind says; the page watches until it has
        const d = dialog(`${names(at)}<h5>${tt('登录', 'Log in')} · ${title}</h5><div data-login><span class="spin"></span>${tt('正在等待启动…', 'Waiting to start…')}</div>` + foot(tt('下一步', 'Next'), { back: tt('以后再登录', 'Log in later') }))
        const nextButton = d.querySelector('[data-default]')
        nextButton.disabled = true
        d.querySelector('[data-no]').onclick = done
        nextButton.onclick = () => go(next('login'))
        const box = d.querySelector('[data-login]')
        while (d.isConnected) {
            const got = await get('/api/agent/channels', { identity: who, account })
            if (!d.isConnected) return
            const row = got && (got.channels || []).find((x) => x.account === account)
            if (!got) box.innerHTML = problem(failed.get('/api/agent/channels'))
            else if (!row) { box.innerHTML = problem({ error: tt('该账号已不存在。', 'This account no longer exists.') }); return }
            else if (row.state === 'logged_in') {
                box.innerHTML = `<p class="c-done">✓ ${tt('已登录', 'It is logged in')}</p>`
                nextButton.disabled = false
                if (!next('login')) nextButton.textContent = tt('完成', 'Done')
                nextButton.focus()
                return
            } else if (row.state === 'unavailable') { box.innerHTML = problem({ error: row.problem || tt('对应扩展包已不存在。', 'The providing package is no longer installed.') }); return }
            else {
                const login = row.login || {}
                const html = `<p>${esc(words(login.text) || words((k.login || {}).text) || tt('等待登录…', 'Waiting for login…'))}</p>`
                    + (login.qr ? `<img class="qr" alt="${tt('登录用的二维码', 'The code to scan to log in')}" src="${esc(login.qr)}">` : '')
                    + (login.url ? `<p><a href="${esc(login.url)}" target="_blank" rel="noopener noreferrer">${esc(login.url)}</a></p>` : '')
                    + (login.now ? `<p class="note">${esc(login.now)}</p>` : '')
                    + `<p class="note"><span class="spin"></span>${row.state === 'starting' ? tt('正在启动…', 'starting…') : tt('等待登录…', 'Waiting for login…')}</p>`
                if (box._html !== html) { box._html = html; box.innerHTML = html }
            }
            await new Promise((ok) => setTimeout(ok, 1500))
        }
        return
    }
    if (step === 'groups') {
        // 3. which groups it may enter (none by default), and when it is woken in them
        const d = dialog(`${names(at)}<h5>${tt('允许加入的群组', 'Allowed groups')} · ${title}</h5><div data-groups><span class="spin"></span>${tt('正在加载群组列表…', 'Loading groups…')}</div>` + foot(next('groups') ? tt('下一步', 'Next') : tt('完成', 'Done'), { back: tt('跳过', 'Skip') }))
        d.querySelector('[data-no]').onclick = () => go(next('groups'))
        const got = await get('/api/agent/channels', { identity: who, account })
        if (!d.isConnected) return
        const row = got && (got.channels || []).find((x) => x.account === account)
        const box = d.querySelector('[data-groups]')
        const groups = row && row.groups
        if (!got) box.innerHTML = problem(failed.get('/api/agent/channels'))
        else if (!groups) box.innerHTML = empty(tt('尚未登录，无法获取群组列表', 'Sign in first to load groups'))
        else if (!groups.length) box.innerHTML = empty(tt('当前未加入任何群组', 'Not in any groups'))
        else {
            const modes = (k.groups || {}).modes || []
            const modeOpts = modes.map((m) => ({ value: String(m.value), label: String(words(m) || m.value) }))
            const curMode = modeOpts[0]
            box.innerHTML = `<p class="note">${tt(`${groups.length} 个群`, `${groups.length} group${groups.length === 1 ? '' : 's'}`)}</p>`
                + `<div class="checks col">${groups.map((g) => `<label class="check"><input type="checkbox" data-g="${esc(g.id)}"${g.entered ? ' checked' : ''}><span>${esc(g.name || g.id)}</span></label>`).join('')}</div>`
                + (modes.length ? `<label><span>${tt('唤醒条件', 'Wake trigger')}</span>${selectTriggerHtml({ cls: 'field', value: curMode ? curMode.value : '', label: curMode ? curMode.label : '', attrs: `data-mode data-select-choices="${esc(JSON.stringify(modeOpts))}"` })}</label>` : '')
            wireSelects(box)
            refocus(d)
        }
        press(d.querySelector('[data-default]'), async () => {
            if (!groups || !groups.length) return go(next('groups'))
            const mode = d.querySelector('[data-mode]')
            const r = await channel({ identity: who, action: 'groups', account, groups: $$('[data-g]', d).filter((x) => x.checked).map((x) => x.dataset.g), ...(mode ? { mode: mode.value } : {}) })
            if (!r.ok) return fail(d, r)
            return go(next('groups'))
        })
        return
    }
    if (step === 'owner') {
        // 4. binding the owner's own account there with a one-time code
        const d = dialog(`${names(at)}<h5>${tt('绑定账号', 'Bind owner account')} · ${title}</h5><div data-owner><span class="spin"></span>${tt('正在生成一次性绑定码…', 'Generating one-time code…')}</div>` + foot(tt('完成', 'Done'), { back: tt('以后再绑定', 'Bind later') }))
        d.querySelector('[data-no]').onclick = done
        d.querySelector('[data-default]').onclick = done
        const r = await channel({ identity: who, action: 'owner_code', account })
        if (!d.isConnected) return
        const box = d.querySelector('[data-owner]')
        if (!r.ok) { box.innerHTML = problem(r, { title: tt('获取绑定码失败', 'Failed to generate code') }); return }
        const result = r.data.result || {}
        box.innerHTML = `<p>${esc(words(result.text) || words((k.owner || {}).text))}</p><p class="bigcode">${esc(result.code || '')}</p>`
            + (result.expires ? `<p class="note">${tt(`到 ${when(result.expires, { day: false })} 有效。`, `Good until ${when(result.expires, { day: false })}.`)}</p>` : '')
            + `<p class="note" data-bound><span class="spin"></span>${tt('等待验证绑定码…', 'Waiting for verification…')}</p>`
        while (d.isConnected) {
            await new Promise((ok) => setTimeout(ok, 1500))
            const got = await get('/api/agent/channels', { identity: who, account })
            const row = got && (got.channels || []).find((x) => x.account === account)
            if (d.isConnected && row && row.owner) { d.querySelector('[data-bound]').innerHTML = `<span class="c-done">✓ ${tt(`已绑定：${esc(row.owner)}。你在那里和它的私聊就是主对话。`, `Bound: ${esc(row.owner)}. Your private chat with it there is the main conversation.`)}</span>`; return }
        }
    }
}

// An account's own settings: the fields its kind declares, with what it has now.
async function channelSettings(account) {
    const got = await get('/api/agent/channels', { identity: c.id, account })
    const a = got && (got.channels || []).find((x) => x.account === account)
    if (!a) return said(failed.get('/api/agent/channels') || { error: tt('该账号已不存在。', 'This account no longer exists.') })
    const k = kindOf(a.kind) || { fields: [] }
    const d = dialog(`<h5>${esc([...new Set([a.title || a.account, words(k.name) || a.kind])].join(' · '))}</h5>${(k.fields || []).map((f) => field(f, (a.values || {})[f.id])).join('')}
<p class="note">${tt('保存后账号重启；密钥留空则不变', 'The account restarts on save; an empty secret stays as it is')}</p>` + foot(tt('保存', 'Save')))
    wireSelects(d)
    d.querySelector('[data-no]').onclick = closeDialog
    press(d.querySelector('[data-default]'), async () => {
        const r = await channel({ identity: c.id, action: 'set', account, values: values(d, k.fields || []) })
        if (!r.ok) return fail(d, r)
        closeDialog(); toast(tt('已保存', 'Saved')); c.reload()
    })
}

// ── MCP servers ──
// The directory's entry of a connected server (for its icon), by the name it was added as.
const entryOf = (name) => ((dir && dir.chosen) || []).find((e) => e.installed === name)
const hue = (text) => [...String(text)].reduce((h, ch) => (h * 31 + ch.charCodeAt(0)) % 360, 7)
// a server's icon: the service's own, else its initial
function mcpIcon(file, title) {
    return file ? `<span class="mcp-ic"><img src="/static/app/mcp/${esc(file)}" alt="" loading="lazy"></span>`
        : `<span class="mcp-ic mono" style="--h:${hue(title)}">${esc(String(title || '?').trim().charAt(0).toUpperCase())}</span>`
}
const where = (s) => (s.transport === 'http' ? (() => { try { return new URL(s.url).host } catch { return s.url } })() : s.target)
// What a server is now: [words, kind of mark]
function mcpState(s) {
    const all = s.tools_all, on = s.tools_on
    return {
        off: [tt('已关闭', 'off'), 'off'], waiting: [tt('等待登录', 'waiting for sign-in'), 'prop'],
        sign_in: [tt('需要登录', 'sign-in needed'), 'prop'], untested: [tt('未测试', 'not tested'), 'none'],
        failed: [tt('连接失败', 'failed'), 'failed'],
        ready: [on < all ? tt(`${on}/${all} 个工具`, `${on}/${all} tools`) : tt(`${all} 个工具`, `${all} tool${all === 1 ? '' : 's'}`), 'eff'],
    }[s.state] || [s.state, 'none']
}
// A connected server: its icon, its name and where it is, its state, its switch and its menu;
// below, why it failed, or its tools, each with a switch.
function mcpRow(s) {
    const ch = s.checked, e = entryOf(s.name)
    const listed = ch && ch.ok ? ch.tools || [] : null
    const off = new Set(s.tools_off || [])
    const [state, kind] = mcpState(s)
    const more = ch && !ch.ok && !(s.auth && !s.auth.signed_in) ? `<div class="ld"><p class="c-failed">${esc(ch.error)}</p>${ch.fix ? `<small class="fix">${esc(ch.fix)}</small>` : ''}</div>`
        : listed && listed.length ? `<details class="ld mcp-tools" data-tools-of="${esc(s.name)}"${openTools.has(s.name) ? ' open' : ''}><summary>${tt('工具', 'Tools')}</summary><ul>${listed.map((t) => `<li>${toggle(!off.has(t.name), t.name, `data-act="mcp-tool" data-arg="${esc(s.name)}" data-tool="${esc(t.name)}"`)}<span><code>${esc(t.name)}</code>${t.description ? ` <small>${esc(t.description)}</small>` : ''}</span></li>`).join('')}</ul></details>` : ''
    const signIn = s.auth && !s.auth.signed_in && s.enabled !== false ? act(tt('登录…', 'Sign in…'), 'mcp-signin', s.name) : ''
    const botPill = accessIdentities.length ? botAccessPillHtml(accessIdentities, 'mcp', s.name, { disabled: s.enabled === false }) : ''
    return `<div class="li mcp-li" data-mcp="${esc(s.name)}"${s.auth ? ` data-auth="oauth" data-signed-in="${s.auth.signed_in ? 1 : 0}"` : ''}>${mcpIcon(e && e.icon, s.title || s.name)}<div class="lm"><b>${esc(s.title || s.name)}</b><small title="${esc(s.target)}">${esc(where(s))}</small></div>`
        + `<div class="lk">${mark(state, kind)}</div><div class="la">${signIn}${botPill}${toggle(s.enabled !== false, tt('启用', 'Enabled'), `data-act="mcp-enable" data-arg="${esc(s.name)}"`)}${ic('more', tt('更多', 'More'), { act: 'mcp-more', attrs: `data-arg="${esc(s.name)}"` })}</div>${more}</div>`
}
// What a directory entry asks to be added: a sign-in, a key, nothing, or a program here.
function asks(e) {
    if (e.missing) return tt(`需要 ${e.runs}`, `needs ${e.runs}`)
    if (e.auth === 'oauth') return tt('登录', 'sign-in')
    if ((e.inputs || []).length) return e.inputs.some((i) => i.secret) ? tt('需要密钥', 'needs a key') : tt(`需要${e.inputs[0].label_zh || e.inputs[0].label}`, `needs ${String(e.inputs[0].label).toLowerCase()}`)
    if (e.command) return tt('本机运行', 'runs here')
    return e.auth === 'none' ? tt('无需登录', 'no sign-in') : tt('远程', 'remote')
}
function card(e, at) {
    const about = tt(e.about_zh || e.about, e.about)
    const side = e.installed ? `<span class="mcp-added">${icon('check', 14)}${tt('已添加', 'Added')}</span>`
        : `<button type="button" class="pg-ic mcp-plus" data-act="mcp-install" data-arg="${esc(at)}" aria-label="${esc(tt(`添加 ${e.title}`, `Add ${e.title}`))}" data-tip="${esc(tt('添加', 'Add'))}">${icon('plus', 16)}</button>`
    return `<div class="mcp-card${e.installed ? ' on' : ''}">${mcpIcon(e.icon, e.title)}<div class="mcp-cm"><b>${esc(e.title)}</b><small>${esc(about || '')}</small><small class="by">${esc([e.by, asks(e)].filter(Boolean).join(' · '))}</small></div>${side}</div>`
}
// The directory: the chosen ones by category (those that match, while searching), then the
// registry's that match.
function dirHtml() {
    if (!dir) return problem(failed.get('/api/app/mcp_directory'), { title: tt('无法加载 MCP 目录', 'Failed to load the MCP directory'), retry: 'settings' })
    const words = mcpQuery.trim().toLowerCase().split(/\s+/).filter(Boolean)
    const hit = (e) => words.every((w) => [e.name, e.title, e.by, e.about, e.about_zh].join(' ').toLowerCase().includes(w))
    const chosen = dir.chosen.map((e, i) => [e, `c${i}`]).filter(([e]) => hit(e))
    const grid = (rows) => `<div class="mcp-grid">${rows.map(([e, at]) => card(e, at)).join('')}</div>`
    let out = ''
    if (!words.length) {
        out += `<div class="lg">${tt('推荐', 'Featured')}</div>${grid(chosen.filter(([e]) => e.featured))}`
        for (const cat of dir.categories) {
            const rows = chosen.filter(([e]) => e.category === cat.id && !e.featured)
            if (rows.length) out += `<div class="lg">${esc(tt(cat.zh, cat.en))}</div>${grid(rows)}`
        }
        return out
    }
    out += chosen.length ? grid(chosen) : ''
    if (found.q === words.join(' ')) {
        if (found.registry.length) out += `<div class="lg">MCP Registry</div>${grid(found.registry.map((e, i) => [e, `r${i}`]))}`
        if (found.problem) out += `<p class="note">${esc(found.problem)}</p>`
    } else out += `<p class="note"><span class="spin"></span>${tt('正在搜索 MCP Registry…', 'Searching the MCP Registry…')}</p>`
    if (!chosen.length && found.q === words.join(' ') && !found.registry.length) out = empty(tt('没有找到', 'Nothing found'), '') + out
    return out
}
// The MCP servers as Customizations and Settings both show them: heading, search bar,
// installed list or directory grid, and adding by hand. The directory opens in place.
function mcpBlock(mcp) {
    const servers = (mcp && mcp.servers) || []
    const head = `<div class="lg">${tt('MCP 服务', 'MCP servers')}</div>`
    const bar = `<div class="mcp-bar"><input class="field" type="search" data-mcp-q value="${esc(mcpQuery)}" placeholder="${tt('搜索 MCP 服务', 'Search MCP servers')}" aria-label="${tt('搜索 MCP 服务', 'Search MCP servers')}">`
        + `<div class="seg" role="radiogroup" aria-label="${tt('显示', 'Show')}">${[['installed', tt(`已安装 ${servers.length}`, `Installed ${servers.length}`)], ['browse', tt('目录', 'Directory')]].map(([v, label]) => `<button type="button" role="radio" aria-checked="${mcpView === v}" data-mcp-view="${v}">${label}</button>`).join('')}</div>`
        + `<button type="button" class="b" data-act="mcp-add-menu">${icon('plus', 14)}${tt('添加', 'Add')}${icon('down', 12)}</button></div>`
    if (mcpView === 'browse') return `${head}${bar}<div data-mcp-list>${dirHtml()}</div>`
    const words = mcpQuery.trim().toLowerCase()
    const shown = servers.filter((s) => !words || [s.name, s.title, s.target].join(' ').toLowerCase().includes(words))
    const list = !mcp ? problem(failed.get('/api/app/mcp'), { title: tt('无法加载 MCP 服务', 'Failed to load MCP servers'), retry: 'settings' })
        : shown.length ? shown.map(mcpRow).join('')
            : servers.length ? empty(tt('没有找到', 'Nothing found'), '')
                : empty(tt('暂无已安装的 MCP 服务', 'No MCP servers installed'), '', `<div class="st-acts"><button type="button" class="b" data-act="mcp-browse">${tt('浏览目录', 'Browse the directory')}</button></div>`)
    return `${head}${bar}<div data-mcp-list>${list}</div>`
}
// Global MCP settings entry point.
export async function drawPage(ctx) {
    return draw(ctx, { only: 'mcp' })
}
// Search as it is typed: the list below the field is drawn again, the field keeps its focus.
// Settings and Customizations can both hold the block (Settings over Customizations): what is
// looked up is looked up in this one, `pane`, which stays as the page is drawn again.
function wirePage(pane) {
    const q = pane.querySelector('[data-mcp-q]'), box = pane.querySelector('[data-mcp-list]')
    if (!q || !box) return
    $$('[data-mcp-view]', pane).forEach((b) => { b.onclick = () => { if (mcpView !== b.dataset.mcpView) { mcpView = b.dataset.mcpView; c.reload() } } })
    q.oninput = () => {
        mcpQuery = q.value
        if (mcpView !== 'browse') { c.reload().then(() => { const again = pane.querySelector('[data-mcp-q]'); if (again) { again.focus(); again.setSelectionRange(again.value.length, again.value.length) } }); return }
        box.innerHTML = dirHtml()
        const words = mcpQuery.trim().toLowerCase().split(/\s+/).filter(Boolean).join(' ')
        clearTimeout(searching)
        if (words.length < 2) return
        searching = setTimeout(async () => {
            const got = await get('/api/app/mcp_directory', { q: words })
            if (words !== mcpQuery.trim().toLowerCase().split(/\s+/).filter(Boolean).join(' ')) return
            found = { q: words, registry: (got && got.registry) || [], problem: got ? got.problem : (failed.get('/api/app/mcp_directory') || {}).error || '' }
            const live = pane.querySelector('[data-mcp-list]')
            if (live && mcpView === 'browse') live.innerHTML = dirHtml()
        }, 350)
    }
}
// The entry a card stands for: c3 (the chosen ones), r1 (the registry's last search).
const entryAt = (at) => (at[0] === 'c' ? dir.chosen[+at.slice(1)] : found.registry[+at.slice(1)])
// Wait while the browser signs in (the host opened it): {ok} once the server says it signed
// in, {error} when the sign-in failed, {gone} when it is no longer there to wait for.
async function signedIn(name, still = () => true) {
    const until = Date.now() + 10 * 60 * 1000
    while (still() && Date.now() < until) {
        await new Promise((ok) => setTimeout(ok, 1500))
        const got = await get('/api/app/mcp')
        const s = got && (got.servers || []).find((x) => x.name === name)
        if (!s || !s.auth) return { gone: true }
        if (s.auth.error) return { error: s.auth.error }
        if (s.auth.signed_in) return { ok: true }
    }
    return { error: tt('登录没有在 10 分钟内完成', 'the sign-in was not finished in 10 minutes') }
}
// Connect to a server just added or signed in to, and say so.
async function connected(name, title) {
    const t = await post('/api/app/mcp', { action: 'test', name })
    if (t.ok) toast(tt(`已连接 ${title}：${t.data.result.tools.length} 个工具`, `Connected ${title}: ${t.data.result.tools.length} tool${t.data.result.tools.length === 1 ? '' : 's'}`))
    else toast(tt(`${title} 已添加，但连接失败`, `${title} was added, but it did not connect`), { error: true, fix: t.error })
    return c.reload()
}
// One click: a server of the directory that asks for nothing is added there and then, and
// one that asks for a sign-in opens it in the browser; the card says how far it is. A command
// someone published to the registry runs here only once its dialog, which shows it, is confirmed.
const unvetted = (e) => e.source === 'registry' && !!e.command
async function mcpInstall(e, n) {
    if ((e.inputs || []).length || e.missing || unvetted(e)) return installDialog(e)
    const at = n.dataset.arg, block = n.closest('[data-mcp-list]') || document
    const say = (html) => {
        const node = block.querySelector(`[data-act="mcp-install"][data-arg="${at}"], .mcp-added.busy[data-arg="${at}"]`)
        if (node) node.outerHTML = `<span class="mcp-added busy" data-arg="${esc(at)}">${html}</span>`
    }
    say(`<span class="spin"></span>${tt('正在连接…', 'Connecting…')}`)
    const r = await post('/api/app/mcp', { action: 'install', ...(e.source === 'registry' ? { entry: e } : { name: e.name }), values: {}, open: true })
    if (!r.ok) { said(r); return c.reload() }
    const added = r.data.result
    if (!added.sign_in) return connected(added.name, e.title)
    say(`<span class="spin"></span>${tt('在浏览器中完成登录', 'Finish signing in in the browser')} <a href="${esc(added.sign_in)}" target="_blank" rel="noopener noreferrer">${tt('打开', 'Open')}</a>`)
    const done = await signedIn(added.name)
    if (done.ok) return connected(added.name, e.title)
    if (done.error) toast(tt(`没能登录 ${e.title}`, `Could not sign in to ${e.title}`), { error: true, fix: done.error })
    return c.reload()
}
// A server of the directory that asks for something first: a key, a folder, or a program here.
function installDialog(e) {
    const inputs = e.inputs || []
    const d = dialog(`<h5>${tt('添加', 'Add')} · ${esc(e.title)}</h5><div class="mcp-head">${mcpIcon(e.icon, e.title)}<div><b>${esc(e.title)}</b><small>${esc([e.by, e.url ? where({ transport: 'http', url: e.url }) : e.builtin ? '' : [e.command, ...(e.args || [])].join(' ')].filter(Boolean).join(' · '))}</small></div></div>`
        + inputs.map((i) => `<label><span>${esc(tt(i.label_zh || i.label, i.label))}</span><input class="field" data-in="${esc(i.name)}" ${i.secret ? 'type="password" autocomplete="off"' : 'type="text" spellcheck="false"'} placeholder="${esc(i.placeholder || '')}"></label>${i.get ? `<p class="note fh"><a href="${esc(i.get)}" target="_blank" rel="noopener noreferrer">${tt('去获取', 'Get one')}</a></p>` : ''}`).join('')
        + (e.missing ? `<p class="note">${esc(tt(`它用 ${e.runs} 在这台电脑上运行，先装好 ${e.runs}。`, `It runs here with ${e.runs}: install ${e.runs} first.`))}</p>` : '')
        + (unvetted(e) ? `<p class="note">${esc(tt(`${e.by || '其他人'} 发布的这条命令会在这台电脑上运行。`, `This command, published by ${e.by || 'others'}, runs on this computer.`))}</p>` : '')
        + foot(e.auth === 'oauth' ? tt('添加并登录', 'Add and sign in') : tt('添加', 'Add')))
    d.querySelector('[data-no]').onclick = closeDialog
    press(d.querySelector('[data-default]'), async () => {
        busy(d, tt(`正在添加 ${e.title}…`, `Adding ${e.title}…`))
        const values = Object.fromEntries($$('[data-in]', d).map((x) => [x.dataset.in, x.value]))
        const r = await post('/api/app/mcp', { action: 'install', ...(e.source === 'registry' ? { entry: e } : { name: e.name }), values, open: true })
        if (!r.ok) return fail(d, r)
        const added = r.data.result
        if (added.sign_in) return signIn(d, added.name, e.title, added.sign_in)
        closeDialog()
        return connected(added.name, e.title)
    })
}
// The browser is open at the sign-in (the host opened it): wait in a dialog, with the link in
// case it did not open.
async function signIn(d, name, title, url) {
    d = d || dialog(`<h5></h5>` + foot(''))
    d.querySelector('h5').textContent = `${tt('登录', 'Sign in')} · ${title}`
    for (const x of $$('label, .note, .mcp-head', d)) x.hidden = true
    d.querySelector('[data-default]').hidden = true
    d.querySelector('.res').innerHTML = `<span class="spin"></span>${tt('在浏览器中完成登录', 'Finish signing in in the browser')} · <a href="${esc(url)}" target="_blank" rel="noopener noreferrer">${tt('浏览器没打开？', 'Browser did not open?')}</a>`
    d.querySelector('[data-no]').onclick = () => { closeDialog(); c.reload() }
    const done = await signedIn(name, () => d.isConnected)
    if (!d.isConnected) return
    if (done.error) return fail(d, { error: done.error, fix: tt('再登录一次。', 'Sign in again.') })
    closeDialog()
    return connected(name, title)
}
// The menu of a connected server: what can be done with it.
function mcpMore(n) {
    const name = n.dataset.arg
    const row = n.closest('[data-mcp]')
    const oauth = row && row.dataset.auth === 'oauth'
    const signedOn = row && row.dataset.signedIn === '1'
    menu(n, [
        { label: tt('测试', 'Test'), icon: 'retry', run: () => mcpTest(name) },
        { label: tt('编辑…', 'Edit…'), icon: 'edit', run: () => mcpEdit(name) },
        oauth ? (signedOn ? { label: tt('退出登录', 'Sign out'), icon: 'log', run: () => mcpSignOut(name) } : { label: tt('登录…', 'Sign in…'), icon: 'log', run: () => mcpSignIn(name) }) : null,
        '-',
        { label: tt('移除', 'Remove'), icon: 'trash', danger: true, run: () => mcpRemove(name) },
    ], { align: 'end', label: tt('MCP 服务', 'MCP server') })
}
async function mcpTest(name) {
    const r = await post('/api/app/mcp', { action: 'test', name })
    if (r.ok) toast(tt(`连接成功，${r.data.result.tools.length} 个工具（${r.data.result.seconds} 秒）`, `Connected: ${r.data.result.tools.length} tool${r.data.result.tools.length === 1 ? '' : 's'} (${r.data.result.seconds} s)`))
    return c.reload() // a failure: the row says why
}
async function mcpSignIn(name) {
    const r = await post('/api/app/mcp', { action: 'signin', name, open: true })
    if (!r.ok) return said(r)
    const shown = document.querySelector(`[data-mcp="${name}"] .lm b`)
    return signIn(null, name, shown ? shown.textContent : name, r.data.result.url)
}
async function mcpSignOut(name) {
    const r = await post('/api/app/mcp', { action: 'signout', name })
    if (!r.ok) return said(r)
    return c.reload()
}
async function mcpRemove(name) {
    if (!(await confirm({ title: tt(`移除 MCP 服务 ${name}？`, `Remove the MCP server ${name}?`), text: tt('它的工具不再可用；存下的密钥和登录一起去掉。', 'Its tools are no longer available; the secrets and sign-in kept for it go too.'), yes: tt('移除', 'Remove'), danger: true }))) return
    const r = await post('/api/app/mcp', { action: 'remove', name })
    if (!r.ok) return said(r)
    openTools.delete(name)
    return c.reload()
}
// Environment variables (KEY=value) and headers (Name: value), one row each; a kept one is blank.
const KV = () => ({ env: ['=', 'API_KEY', tt('添加变量', 'Add variable'), tt('环境变量', 'Environment')], headers: [':', 'Authorization', tt('添加请求头', 'Add header'), tt('请求头', 'Headers')] })
const kvRow = (kind, key = '', kept = false) => `<div class="kvr"><input class="field" data-k spellcheck="false" value="${esc(key)}" placeholder="${KV()[kind][1]}" aria-label="${tt('名称', 'Name')}"><input class="field" data-v type="password" autocomplete="off" placeholder="${kept ? tt('已保存', 'saved') : tt('值', 'value')}" aria-label="${tt('值', 'Value')}">${ic('close', tt('移除', 'Remove'), { attrs: 'data-kv-del' })}</div>`
const kv = (kind, keys = [], kept = false) => `<div class="kvl"><span>${KV()[kind][3]}</span><div class="kv" data-kv="${kind}">${keys.map((k) => kvRow(kind, k, kept)).join('')}<button type="button" class="lb" data-kv-add>${icon('plus', 12)}${KV()[kind][2]}</button></div></div>`
const kvValues = (d, kind) => Object.fromEntries($$(`[data-kv="${kind}"] .kvr`, d).map((r) => [r.querySelector('[data-k]').value.trim(), r.querySelector('[data-v]').value]).filter(([k]) => k).map(([k, v]) => [k, v === '' ? null : v]))
function wireKv(d) {
    d.addEventListener('click', (e) => {
        const add = e.target.closest('[data-kv-add]'), del = e.target.closest('[data-kv-del]')
        if (add) { add.insertAdjacentHTML('beforebegin', kvRow(add.closest('[data-kv]').dataset.kv)); add.previousElementSibling.querySelector('[data-k]').focus() }
        if (del) del.closest('.kvr').remove()
    })
    // lines pasted into a name (KEY=value of an .env file) become rows
    d.addEventListener('paste', (e) => {
        const k = e.target.closest && e.target.closest('[data-k]')
        if (!k) return
        const box = k.closest('[data-kv]'), cut = KV()[box.dataset.kv][0], text = e.clipboardData.getData('text')
        if (!text.includes(cut)) return
        e.preventDefault()
        let at = k.closest('.kvr')
        Object.entries(pairs(text, cut)).forEach(([key, value], i) => {
            if (i) { at.insertAdjacentHTML('afterend', kvRow(box.dataset.kv)); at = at.nextElementSibling }
            at.querySelector('[data-k]').value = key; at.querySelector('[data-v]').value = value
        })
    })
}
// the words of a command line, those with spaces quoted
const line = (words) => words.map((w) => (/\s/.test(w) ? (w.includes('"') ? `'${w}'` : `"${w}"`) : w)).join(' ')
// a command and its variables, or an address and its headers; `s`: the server being changed
function mcpFields(s = null) {
    const stdio = !s || s.transport === 'stdio'
    return `<div data-command${stdio ? '' : ' hidden'}><label><span>${tt('命令', 'Command')}</span><input class="field" data-line spellcheck="false" value="${esc(s && stdio ? line([s.command, ...(s.args || [])]) : '')}" placeholder="npx -y @modelcontextprotocol/server-everything"></label>${kv('env', s && stdio ? s.env : [], !!s)}</div>
<div data-url${stdio ? ' hidden' : ''}><label><span>${tt('地址', 'URL')}</span><input class="field" data-address spellcheck="false" value="${esc(s && !stdio ? s.url : '')}" placeholder="https://example.com/mcp"></label>${kv('headers', s && !stdio ? s.headers : [], !!s)}</div>`
}
const ways = (names, at) => `<div role="radiogroup" aria-label="${tt('连接方式', 'Transport')}" class="seg wide">${names.map(([way, label]) => `<button type="button" role="radio" aria-checked="${way === at}" data-way="${way}">${label}</button>`).join('')}</div>`
const fieldsBody = (d, way) => (way === 'command'
    ? (() => { const w = argv(d.querySelector('[data-line]').value); return { command: w[0], args: w.slice(1), env: kvValues(d, 'env') } })()
    : { url: d.querySelector('[data-address]').value.trim(), headers: kvValues(d, 'headers') })
// Add each, then connect to it: [{name, tools}] or [{name, error, fix}].
async function addAndTest(d, bodies) {
    const out = []
    for (const body of bodies) {
        busy(d, tt(`正在添加 ${body.title || body.name || ''}…`, `Adding ${body.title || body.name || ''}…`))
        const r = await post('/api/app/mcp', { action: 'add', ...body })
        if (!r.ok) { out.push({ name: body.title || body.name || '', error: r.error, fix: r.fix }); continue }
        const name = r.data.result.name
        busy(d, tt(`正在连接 ${name}…`, `Connecting to ${name}…`))
        const t = await post('/api/app/mcp', { action: 'test', name })
        out.push(t.ok ? { name, tools: t.data.result.tools.length } : { name, error: t.error, fix: t.fix })
    }
    return out
}
// What adding (or saving) came to: closed when every server answered, else said in the dialog.
function settled(d, results) {
    const bad = results.filter((x) => x.error)
    if (!bad.length) {
        closeDialog()
        toast(results.length === 1 ? tt(`已连接 ${results[0].name}：${results[0].tools} 个工具`, `Connected ${results[0].name}: ${results[0].tools} tool${results[0].tools === 1 ? '' : 's'}`)
            : tt(`已连接 ${results.length} 个 MCP 服务`, `Connected ${results.length} MCP servers`))
        return c.reload()
    }
    d.querySelector('.res').innerHTML = results.map((x) => (x.error ? `<span class="c-failed">✕ ${esc(x.name)}：${esc(x.error)}</span>${x.fix ? `<small class="fix">${esc(x.fix)}</small>` : ''}` : `<span class="c-done">✓ ${esc(x.name)}</span>`)).join('<br>')
    d.querySelector('[data-default]').hidden = true
    const close = d.querySelector('[data-no]')
    close.textContent = tt('关闭', 'Close')
    close.onclick = () => { closeDialog(); c.reload() }
}
function mcpAdd(first = 'command') {
    const d = dialog(`<h5>${tt('添加 MCP 服务', 'Add an MCP server')}</h5>
${ways([['command', tt('命令', 'Command')], ['url', tt('地址', 'URL')], ['json', 'JSON']], first)}
<div data-form><label><span>${tt('名字', 'Name')}</span><input class="field" data-name spellcheck="false" placeholder="${tt('可选', 'optional')}" pattern="[a-z0-9-]+"></label>${mcpFields()}</div>
<div data-json hidden><textarea class="field" data-text rows="6" spellcheck="false" aria-label="JSON" placeholder='{ "mcpServers": { "name": { "command": "npx", "args": ["-y", "…"] } } }'></textarea><div data-found></div></div>` + foot(tt('添加并测试', 'Add and test')))
    let way = first, parsed = null
    const yes = d.querySelector('[data-default]')
    const chosen = () => $$('.mcp-pick [data-use]', d).filter((n) => n.checked).length
    const label = () => { yes.textContent = way !== 'json' ? tt('添加并测试', 'Add and test') : parsed ? tt(`添加并测试 ${chosen()} 个`, `Add and test ${chosen()}`) : tt('下一步', 'Next') }
    radios(d.querySelector('[role="radiogroup"]'), (b) => {
        way = b.dataset.way
        d.querySelector('[data-form]').hidden = way === 'json'
        d.querySelector('[data-json]').hidden = way !== 'json'
        if (way !== 'json') { d.querySelector('[data-command]').hidden = way !== 'command'; d.querySelector('[data-url]').hidden = way !== 'url' }
        label()
    })
    d.querySelector('[data-form]').hidden = way === 'json'
    d.querySelector('[data-json]').hidden = way !== 'json'
    d.querySelector('[data-command]').hidden = way !== 'command'
    d.querySelector('[data-url]').hidden = way !== 'url'
    label()
    d.querySelector('[data-text]').addEventListener('input', () => { parsed = null; d.querySelector('[data-found]').innerHTML = ''; label() })
    d.addEventListener('change', (ev) => { if (ev.target.matches('[data-use]')) label() })
    wireKv(d)
    d.querySelector('[data-no]').onclick = closeDialog
    press(yes, async () => {
        if (way !== 'json') {
            const body = { name: d.querySelector('[data-name]').value.trim(), ...fieldsBody(d, way) }
            return settled(d, await addAndTest(d, [body]))
        }
        if (!parsed) {
            // 1. what the JSON holds, each with a name to change and the values it still needs
            busy(d, tt('正在读取…', 'Reading…'))
            const r = await post('/api/app/mcp', { action: 'parse', json: d.querySelector('[data-text]').value })
            if (!r.ok) return fail(d, r)
            parsed = r.data.result
            d.querySelector('.res').innerHTML = ''
            d.querySelector('[data-found]').innerHTML = parsed.map((x, i) => `<div class="mcp-pick" data-i="${i}"><label class="check"><input type="checkbox" data-use${x.exists ? ' disabled' : ' checked'}><span><b>${esc(x.title)}</b><small>${esc(x.url || line([x.command, ...(x.args || [])]))}</small></span></label>
<label><span>${tt('名字', 'Name')}</span><input class="field" data-pname spellcheck="false" value="${esc(x.name)}">${x.exists ? mark(tt('已存在', 'exists'), 'prop') : ''}</label>
${(x.needs || []).map((k) => `<label><span>${esc(k)}</span><input class="field" data-need="${esc(k)}" type="password" autocomplete="off" placeholder="${tt('值', 'value')}"></label>`).join('')}</div>`).join('')
            $$('[data-pname]', d).forEach((n) => n.addEventListener('input', () => { const use = n.closest('.mcp-pick').querySelector('[data-use]'); use.disabled = false; use.checked = true; label() }))
            label()
            return
        }
        // 2. the ones chosen, with what was filled in
        const bodies = $$('.mcp-pick', d).filter((box) => box.querySelector('[data-use]').checked).map((box) => {
            const x = parsed[+box.dataset.i], given = Object.fromEntries($$('[data-need]', box).map((n) => [n.dataset.need, n.value]))
            const name = box.querySelector('[data-pname]').value.trim()
            return x.url ? { name, title: x.title, url: x.url, headers: { ...x.headers, ...given } } : { name, title: x.title, command: x.command, args: x.args, env: { ...x.env, ...given } }
        })
        if (!bodies.length) return fail(d, { error: tt('先选一个。', 'Choose one first.') })
        return settled(d, await addAndTest(d, bodies))
    })
}

// Change a server: what it is called, what starts it or where it is, its variables or headers.
async function mcpEdit(name) {
    const got = await get('/api/app/mcp')
    const s = got && (got.servers || []).find((x) => x.name === name)
    if (!s) return said(failed.get('/api/app/mcp') || { error: tt('这个 MCP 服务已不存在。', 'This MCP server no longer exists.') })
    // A server of The Harness's own (Gmail, a mailbox): its title and its secrets, not how it runs.
    const own = !!s.builtin
    const d = dialog(`<h5>${tt('编辑', 'Edit')} · ${esc(s.title || s.name)}</h5>
<label><span>${tt('显示名', 'Title')}</span><input class="field" data-title spellcheck="false" value="${esc(s.title || s.name)}"></label>
${own ? ((s.env || []).length ? kv('env', s.env, true) : '') : ways([['command', tt('命令', 'Command')], ['url', tt('地址', 'URL')]], s.transport === 'http' ? 'url' : 'command') + mcpFields(s)}` + foot(tt('保存并测试', 'Save and test')))
    let way = s.transport === 'http' ? 'url' : 'command'
    if (!own) radios(d.querySelector('[role="radiogroup"]'), (b) => { way = b.dataset.way; d.querySelector('[data-command]').hidden = way !== 'command'; d.querySelector('[data-url]').hidden = way !== 'url' })
    wireKv(d)
    d.querySelector('[data-no]').onclick = closeDialog
    press(d.querySelector('[data-default]'), async () => {
        busy(d, tt('正在保存…', 'Saving…'))
        const r = await post('/api/app/mcp', { action: 'update', name, title: d.querySelector('[data-title]').value.trim(), ...(own ? { env: kvValues(d, 'env') } : fieldsBody(d, way)) })
        if (!r.ok) return fail(d, r)
        busy(d, tt(`正在连接 ${name}…`, `Connecting to ${name}…`))
        const t = await post('/api/app/mcp', { action: 'test', name })
        return settled(d, [t.ok ? { name, tools: t.data.result.tools.length } : { name, error: t.error, fix: t.fix }])
    })
}

// ── external agents ──
async function acpAdd() {
    const d = dialog(`<h5>${tt('添加外部 agent', 'Add an external agent')}</h5>
<div role="radiogroup" aria-label="${tt('来源方式', 'Source')}" class="seg wide"><button type="button" role="radio" aria-checked="true" autofocus data-way="registry">${tt('从 ACP 公开目录里选', 'From the ACP directory')}</button><button type="button" role="radio" aria-checked="false" data-way="custom">${tt('自己填启动命令', 'A command of my own')}</button></div>
<div data-registry><div data-list><span class="spin"></span>${tt('正在加载目录…', 'Loading directory…')}</div></div>
<div data-custom hidden><label><span>${tt('名字', 'Name')}</span><input class="field" data-name spellcheck="false"></label>
<label><span>${tt('启动命令', 'Command')}</span><input class="field" data-line spellcheck="false" placeholder="my-agent --acp"></label>
<label><span>${tt('环境变量名', 'Environment names')}</span><input class="field" data-env spellcheck="false" placeholder="MY_AGENT_HOME"></label>
<p class="note fh">${tt('环境变量名，空格隔开', 'Names of environment variables, separated by spaces')}</p></div>
` + foot(tt('添加', 'Add')))
    let way = 'registry', chosen = null
    radios(d.querySelector('[role="radiogroup"]'), (b) => { way = b.dataset.way; d.querySelector('[data-registry]').hidden = way !== 'registry'; d.querySelector('[data-custom]').hidden = way !== 'custom' })
    d.querySelector('[data-no]').onclick = closeDialog
    press(d.querySelector('[data-default]'), async () => {
        const body = way === 'registry' ? { name: chosen } : { name: d.querySelector('[data-name]').value.trim(), argv: argv(d.querySelector('[data-line]').value), env: argv(d.querySelector('[data-env]').value) }
        if (!body.name) return fail(d, { error: way === 'registry' ? tt('先从目录里选一个。', 'Choose one from the directory first.') : tt('先给它一个名字。', 'Give it a name first.') })
        busy(d, tt('正在连接（首次使用需安装适配器）…', 'Connecting (installing adapter on first use)…'))
        const r = await post('/api/app/acp', { action: 'add', ...body })
        if (!r.ok) return fail(d, r)
        closeDialog(); toast(tt('已添加', 'Added')); c.reload()
    })
    const got = await get('/api/app/acp', { registry: 1 })
    if (!d.isConnected) return
    const box = d.querySelector('[data-list]')
    const rows = ((got && got.agents) || []).filter((a) => a.state === 'available')
    if (!got) box.innerHTML = problem(failed.get('/api/app/acp'), { title: tt('无法加载公开目录', 'Failed to load directory') })
    else if (!rows.length) box.innerHTML = empty(tt('目录中暂无未连接的代理', 'No unconnected agents in directory'))
    else {
        box.innerHTML = `<input class="field" data-find placeholder="${tt('搜索代理', 'Search agents')}" aria-label="${tt('搜索代理', 'Search agents')}"><div class="picks" role="radiogroup">${rows.map((a) => `<button type="button" class="opt" role="radio" aria-checked="false" data-id="${esc(a.id)}"><b>${esc(a.name || a.id)}</b><small>${esc([a.id, a.version].filter(Boolean).join(' · '))}</small></button>`).join('')}</div>`
        // the list under the keyboard: Down from the search goes into it, the arrows choose, Enter adds the chosen one
        const group = radios(box.querySelector('.picks'), (b) => { chosen = b.dataset.id }, { enter: true })
        const find = box.querySelector('[data-find]')
        find.oninput = () => { const q = find.value.toLowerCase(); $$('[data-id]', box).forEach((b) => { b.hidden = !!q && !b.textContent.toLowerCase().includes(q) }); group.stops() }
        find.onkeydown = (e) => { if (e.key === 'ArrowDown' && group.first()) { e.preventDefault(); group.first().click(); group.first().focus() } }
        if (way === 'registry' && d.contains(document.activeElement) && !d.querySelector('[data-way]:focus')) find.focus()
    }
}

// ── skill sources ──
function sourceAdd() {
    const d = dialog(`<h5>${tt('添加技能来源', 'Add a skill source')}</h5>
<label><span>${tt('来源', 'Source')}</span><input class="field" data-from spellcheck="false" placeholder="github:OWNER/REPO"></label>
<p class="note">${tt('文件夹、SKILL.md、github:OWNER/REPO[#文件夹]、git 地址，或压缩包的地址', 'A folder, a SKILL.md, github:OWNER/REPO[#folder], a git address, or the address of an archive')}</p>
<div data-found></div>
<div class="row"><span class="res" role="status"></span><button type="button" class="btn quiet" data-no>${tt('取消', 'Cancel')}</button><button type="button" class="btn quiet" data-look>${tt('预览', 'Preview')}</button><button type="button" class="btn" data-default>${tt('添加', 'Add')}</button></div>`)
    const from = () => d.querySelector('[data-from]').value.trim()
    const need = () => { if (from()) return false; fail(d, { error: tt('先填来源。', 'Give the source first.') }); return true }
    d.querySelector('[data-no]').onclick = closeDialog
    press(d.querySelector('[data-look]'), async () => {
        if (need()) return
        busy(d, tt('正在读取（拉取仓库可能需要片刻）…', 'Loading (fetching a repository may take a moment)…'))
        const r = await post('/api/agent/skill_sources', { identity: c.id, action: 'test', from: from() })
        if (!r.ok) return fail(d, r)
        const found = (r.data.result || {}).skills || []
        d.querySelector('.res').innerHTML = `<span class="c-done">✓ ${tt(`发现 ${found.length} 个技能`, `${found.length} skill${found.length === 1 ? '' : 's'} found`)}</span>`
        d.querySelector('[data-found]').innerHTML = `<ul class="tools">${found.map((k) => `<li><code>${esc(k.name)}</code> ${esc(k.description || '')}${k.program ? ` · ${tt('带程序', 'has a program')}` : ''}</li>`).join('')}</ul>`
    })
    press(d.querySelector('[data-default]'), async () => {
        if (need()) return
        busy(d, tt('正在导入…', 'Importing…'))
        const r = await post('/api/agent/skill_sources', { identity: c.id, action: 'add', from: from() })
        if (!r.ok) return fail(d, r)
        const result = r.data.result || {}
        closeDialog()
        toast(tt(`已导入 ${(result.added || []).length} 个技能${(result.skipped || []).length ? `，跳过 ${result.skipped.length} 个同名技能` : ''}`, `Imported ${(result.added || []).length} skill${(result.added || []).length === 1 ? '' : 's'}${(result.skipped || []).length ? `, skipped ${result.skipped.length} existing` : ''}`))
        c.reload()
    })
}
function sourceRemove(id) {
    const d = dialog(`<h5>${tt('移除这个技能来源？', 'Remove this skill source?')}</h5><p class="say">${tt('之后不再从此来源同步技能。', 'Skills will no longer be synced from this source.')}</p>
<label class="check"><input type="checkbox" data-keep><span>${tt('保留已导入的技能', 'Keep already imported skills')}</span></label>
<div class="row"><span class="res" role="status"></span><button type="button" class="btn quiet" data-no autofocus>${tt('取消', 'Cancel')}</button><button type="button" class="btn danger" data-default>${tt('移除', 'Remove')}</button></div>`)
    d.querySelector('[data-no]').onclick = closeDialog
    press(d.querySelector('[data-default]'), async () => {
        const r = await post('/api/agent/skill_sources', { identity: c.id, action: 'remove', id, keep: d.querySelector('[data-keep]').checked })
        if (!r.ok) return fail(d, r)
        closeDialog(); looked.delete(id); c.reload()
    })
}

function browse() {
    mcpView = 'browse'
    return c.reload()
}

// Which servers show their tools stays as the page is drawn again; the page's search.
export function wire(ctx, pane) {
    c = ctx
    $$('details[data-tools-of]', pane).forEach((d) => d.addEventListener('toggle', () => { if (d.open) openTools.add(d.dataset.toolsOf); else openTools.delete(d.dataset.toolsOf) }))
    if (pane && !pane._baWired) {
        pane._baWired = true
        pane.addEventListener?.('click', (e) => {
            const baBtn = e.target && e.target.closest ? e.target.closest('[data-bot-access="mcp"]') : null
            if (!baBtn || baBtn.disabled) return
            openBotAccessMenu(baBtn, {
                identities: accessIdentities,
                currentId: c && c.app && c.app.identity && c.app.identity.id,
                domain: 'mcp',
                name: baBtn.dataset.item,
                onUpdated: () => c && c.reload && c.reload(),
            })
        })
    }
    wirePage(pane)
}

export function actions() {
    on('connectors-packages', () => (c && c.app && c.app.openSettings ? c.app.openSettings('packages') : null))
    on('channel-add', () => connect(kinds.length === 1 ? { kind: kinds[0].kind } : {}))
    on('channel-step', async (n) => {
        const got = await get('/api/agent/channels', { identity: c.id })
        const a = got && (got.channels || []).find((x) => x.account === n.dataset.arg)
        if (!a) return said(failed.get('/api/agent/channels') || { error: tt('该账号已不存在。', 'This account no longer exists.') })
        return connect({ kind: a.kind, account: a.account, from: n.dataset.step, who: a.identity || c.id })
    })
    on('channel-settings', (n) => channelSettings(n.dataset.arg))
    on('channel-test', async (n) => {
        const r = await channel({ identity: c.id, action: 'test', account: n.dataset.arg })
        if (!r.ok) return said(r, tt('测试失败', 'Test failed'))
        const result = r.data.result || {}
        toast(tt(`${n.dataset.arg} 已连接${result.groups !== undefined && result.groups !== null ? `，已加入 ${Array.isArray(result.groups) ? result.groups.length : result.groups} 个群组` : ''}${result.owner ? `，绑定账号 ${result.owner}` : ''}`, `${n.dataset.arg} connected${result.groups !== undefined && result.groups !== null ? `, in ${Array.isArray(result.groups) ? result.groups.length : result.groups} groups` : ''}${result.owner ? `, owner ${result.owner}` : ''}`))
    })
    on('channel-remove', async (n) => {
        if (!(await confirm({ title: tt(`移除渠道账号 ${n.dataset.arg}？`, `Remove the channel account ${n.dataset.arg}?`), text: tt('将停止在此渠道收发消息；已有对话和记录会保留。', 'Will stop sending and receiving on this channel; existing chats and history are kept.'), yes: tt('移除', 'Remove'), danger: true }))) return
        const r = await channel({ identity: c.id, action: 'remove', account: n.dataset.arg })
        if (!r.ok) return said(r)
        await c.app.refresh(); return c.reload()
    })
    on('channel-pair', async (n) => {
        const r = await channel({ identity: c.id, action: 'pair', account: n.dataset.arg, code: n.dataset.code })
        if (!r.ok) return said(r)
        toast(tt('已批准', 'Approved')); return c.reload()
    })
    on('mcp-add', () => mcpAdd())
    on('mcp-add-menu', (n) => menu(n, [
        { label: tt('从目录添加…', 'From the directory…'), icon: 'plugins', run: () => browse() },
        '-',
        { label: tt('命令…', 'Command…'), icon: 'terminal', run: () => mcpAdd('command') },
        { label: tt('地址…', 'URL…'), icon: 'browser', run: () => mcpAdd('url') },
        { label: tt('粘贴 JSON…', 'Paste JSON…'), icon: 'paste', run: () => mcpAdd('json') },
    ], { align: 'end', label: tt('添加 MCP 服务', 'Add an MCP server') }))
    on('mcp-browse', () => browse())
    on('mcp-install', (n) => mcpInstall(entryAt(n.dataset.arg), n))
    on('mcp-signin', (n) => mcpSignIn(n.dataset.arg))
    on('mcp-more', (n) => mcpMore(n))
    on('mcp-edit', (n) => mcpEdit(n.dataset.arg))
    on('mcp-test', (n) => mcpTest(n.dataset.arg))
    on('mcp-enable', async (n) => {
        const r = await post('/api/app/mcp', { action: n.getAttribute('aria-checked') === 'true' ? 'disable' : 'enable', name: n.dataset.arg })
        if (!r.ok) return said(r)
        return c.reload()
    })
    on('mcp-tool', async (n) => {
        // the server's tools that are off once this one is switched
        const box = n.closest('[data-tools-of]')
        const off = $$('[data-tool]', box).filter((t) => (t === n) === (t.getAttribute('aria-checked') === 'true')).map((t) => t.dataset.tool)
        const r = await post('/api/app/mcp', { action: 'tools', name: n.dataset.arg, off })
        if (!r.ok) return said(r)
        return c.reload()
    })
    on('mcp-remove', (n) => mcpRemove(n.dataset.arg))
    on('acp-add', acpAdd)
    on('acp-test', async (n) => {
        const r = await post('/api/app/acp', { action: 'test', id: n.dataset.arg })
        if (!r.ok) return said(r, tt('未收到响应', 'No response'))
        toast(tt(`响应正常（${r.data.result.seconds} 秒）：${r.data.result.reply}`, `Responded (${r.data.result.seconds} s): ${r.data.result.reply}`))
        return c.reload()
    })
    on('acp-update', async (n) => {
        n.disabled = true
        const r = await post('/api/app/acp', { action: 'update', id: n.dataset.arg })
        n.disabled = false
        if (!r.ok) return said(r, tt('更新失败', 'Update failed'))
        const res = (r.data && r.data.result) || {}
        clearOfferedCache(n.dataset.arg)
        toast(res.updated
            ? tt(`已更新到 ${res.version}`, `Updated to ${res.version}`)
            : tt(`已是最新（${res.version || ''}）`, `Already up to date (${res.version || ''})`))
        return c.reload()
    })
    on('acp-remove', async (n) => {
        if (!(await confirm({ title: tt(`移除外部 agent ${n.dataset.arg}？`, `Remove the external agent ${n.dataset.arg}?`), text: tt('选了它的对话不再能用。它自己和它的登录不动。', 'Chats that use it stop working. The agent itself and its sign-in are not touched.'), yes: tt('移除', 'Remove'), danger: true }))) return
        const r = await post('/api/app/acp', { action: 'remove', id: n.dataset.arg })
        if (!r.ok) return said(r)
        clearOfferedCache(n.dataset.arg)
        return c.reload()
    })
    on('source-add', sourceAdd)
    on('source-test', async (n) => {
        const r = await post('/api/agent/skill_sources', { identity: c.id, action: 'test', id: n.dataset.arg })
        if (!r.ok) return said(r, tt('读取失败', 'Failed to load'))
        looked.set(n.dataset.arg, (r.data.result || {}).skills || [])
        toast(tt(`发现 ${looked.get(n.dataset.arg).length} 个技能`, `Found ${looked.get(n.dataset.arg).length} skill${looked.get(n.dataset.arg).length === 1 ? '' : 's'}`))
        return c.reload()
    })
    on('source-update', async (n) => {
        const r = await post('/api/agent/skill_sources', { identity: c.id, action: 'update', id: n.dataset.arg })
        if (!r.ok) return said(r, tt('更新失败', 'Update failed'))
        const fresh = Object.values(((r.data.result || {}).updated) || {}).flat()
        toast(fresh.length ? tt(`新增技能：${fresh.join('、')}`, `Added: ${fresh.join(', ')}`) : tt('暂无新技能', 'No new skills'))
        return c.reload()
    })
    on('source-remove', (n) => sourceRemove(n.dataset.arg))
}
