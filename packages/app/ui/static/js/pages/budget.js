// Settings › Budget & Autonomy (Identity): daily budget, reserve, unpriced call cap,
// autonomous mode, pause toggle, and connected workspaces with per-workspace autonomy.
import { esc, tt } from '../i18n.js'
import { get, post } from '../api.js'
import { on, dialog, closeDialog, press, confirm, said, toast, toggle, flash, row, mark, act, empty, lock } from '../ui.js'

export const identity = true
let c = null
const KIND = { folder: ['项目文件夹', 'Project folder'], browser: ['浏览器', 'Browser'], desktop: ['桌面', 'Desktop'] }
const kind = (k) => (KIND[k] ? tt(KIND[k][0], KIND[k][1]) : k)

export async function draw(ctx) {
    c = ctx
    const [life, got] = await Promise.all([
        get('/api/agent/life', { identity: ctx.id }),
        ctx.get('/api/agent/places', { identity: ctx.id }),
    ])
    const control = (attr, label, checked) => {
        const value = typeof checked === 'boolean' ? toggle(checked, label)
            : mark(tt('状态未知', 'Unknown'), 'none') + act(tt('重试', 'Retry'), 'settings', 'budget')
        return `<div class="sr" ${attr}><div><b>${label}</b></div><div class="ctl">${value}</div></div>`
    }
    const places = ((got && got.places) || []).filter((p) => KIND[p.kind])
    const whoRow = ((ctx.app && ctx.app.identities) || []).find((i) => i.id === ctx.id)
    const budgetAvailable = life && typeof life.budget_available === 'boolean'
        ? life.budget_available
        : (whoRow ? whoRow.budget_available !== false : true)
    if (!budgetAvailable && ctx.claim) {
        ctx.claim('agent.daily_budget'); ctx.claim('agent.reserve'); ctx.claim('agent.daily_calls')
    }
    const limitsSection = budgetAvailable
        ? ctx.group(tt('每日额度', 'Daily limits'), ['agent.daily_budget', 'agent.reserve', 'agent.daily_calls'])
        : `<div class="lg">${tt('每日额度', 'Daily limits')}</div>`
            + `<div class="sr" data-budget-unavailable><div><b>${tt('每日额度', 'Daily limits')}</b></div><div class="ctl">${mark(tt('不可用', 'Unavailable'), 'none')}</div></div>`
    return ``
        + limitsSection
        + `<div class="lg">${tt('自主运行', 'Autonomous mode')}</div>`
        + control('data-own-mode', tt('自主执行', 'Autonomous mode'),
            typeof life?.paused_own === 'boolean' ? !life.paused_own : null)
        + control('data-life', tt('暂停此身份', 'Pause this identity'), life?.paused)
        + ctx.setting('agent.proactive')
        + ctx.setting('agent.stale_hours')
        + `<div class="lg">${tt('已连接的工作区', 'Connected workspaces')}</div>`
        + (places.length ? places.map((p) => row({
            title: esc(p.title || p.id),
            sub: esc([kind(p.kind), p.folder, p.single_body ? tt('单对话独占', 'one chat at a time') : ''].filter(Boolean).join(' · ')),
            marks: mark(p.online === false ? tt('离线', 'offline') : tt('已连接', 'connected'), p.online === false ? 'prop' : 'eff'),
            actions: act(tt('断开', 'Disconnect'), 'computer-disconnect', p.id, { danger: true }),
        }) + ctx.setting(`spaces.${p.id}.proactive`, { title: tt(`在“${p.title || p.id}”中自主运行`, `Autonomous mode in "${p.title || p.id}"`), about: '' })).join('')
            : empty(tt('暂无已连接的工作区', 'No connected workspaces'), ''))
        + `<div class="btns">${Object.keys(KIND).map((k) => `<button type="button" class="b" data-act="computer-connect" data-arg="${k}">＋ ${esc(kind(k))}</button>`).join('')}</div>`
}

function connect(what) {
    const d = dialog(`<h5>${tt('连接', 'Connect')} · ${esc(kind(what))}</h5>${what === 'folder' ? `<label><span>${tt('文件夹', 'Folder')}</span><input class="field" data-folder placeholder="~/code/project"></label>` : ''}
<label><span>${tt('名称', 'Name')}</span><input class="field" data-title value="${esc(kind(what))}"></label>
<div class="row"><span class="res" role="status"></span><button type="button" class="btn quiet" data-no>${tt('取消', 'Cancel')}</button><button type="button" class="btn" data-default>${tt('连接', 'Connect')}</button></div>`)
    d.querySelector('[data-no]').onclick = closeDialog
    press(d.querySelector('[data-default]'), async () => {
        const folder = d.querySelector('[data-folder]')
        const r = await post('/api/agent/places', { identity: c.id, action: 'connect', kind: what, id: `${what}-${Date.now().toString(36)}`, title: d.querySelector('[data-title]').value, ...(folder ? { folder: folder.value } : {}) })
        if (!r.ok) { d.querySelector('.res').innerHTML = `<span class="c-failed">✕ ${esc(r.error)}</span>${r.fix ? `<small class="fix">${esc(r.fix)}</small>` : ''}`; return }
        closeDialog(); toast(tt('已连接', 'Connected'))
        await c.app.refresh(); c.reload()
    })
}

export function wire(ctx, pane) {
    for (const t of pane.querySelectorAll('[data-own-mode] .tog, [data-life] .tog')) {
        const autonomous = !!t.closest('[data-own-mode]')
        t.onclick = () => {
            if (t.getAttribute('aria-busy') === 'true') return
            const on = t.getAttribute('aria-checked') !== 'true'
            return lock(t, (async () => {
                if (!autonomous && on && !await confirm({ title: tt('暂停此身份？', 'Pause this identity?'),
                    text: tt('此身份的计划任务也将暂停。', 'Scheduled tasks for this identity will also pause.'),
                    yes: tt('暂停', 'Pause') })) return
                const r = autonomous ? await post('/api/agent/own', { identity: ctx.id, on })
                    : await post(on ? '/api/agent/pause' : '/api/agent/resume', { identity: ctx.id })
                if (!r.ok) return flash(t.parentElement, r.error || tt('修改失败', 'Failed to update'), { error: true, fix: r.fix || '' })
                const checked = autonomous ? !r.data.paused_own : r.data.paused
                t.classList.toggle('on', checked)
                t.setAttribute('aria-checked', String(checked))
                flash(t.parentElement, tt('已保存', 'Saved'))
                ctx.app.refresh()
            })())
        }
    }
}

export function actions() {
    on('computer-connect', (n) => connect(n.dataset.arg))
    on('computer-disconnect', async (n) => {
        if (!(await confirm({ title: tt('断开此工作区？', 'Disconnect this workspace?'), text: tt('将不再在此工作区执行任务；已有对话与记录会保留。', 'Tasks will no longer run here; existing chats and history are kept.'), yes: tt('断开', 'Disconnect'), danger: true }))) return
        const r = await post('/api/agent/places', { identity: c.id, action: 'disconnect', place: n.dataset.arg })
        if (!r.ok) return said(r)
        await c.app.refresh(); c.reload()
    })
}
