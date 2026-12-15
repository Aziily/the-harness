// A setting that is a list of rules (kind "rules"): each rule gives a level to what its
// fields name, and it wins over the level set beside it. The editor is drawn from the host's
// description of the setting and knows no particular one:
//
//     fields       {name: "text" | "id" | [choices]}: what a rule may name
//     fields_when  {level: {name: kind}}: what a rule of that level takes besides
//     example      one rule, shown as the hint in the fields
//
// The levels are the choices of the setting of the same section that the example's level is
// one of. A rule is added or removed at once: the whole list is saved, and what the host
// refuses stays as it was, with its reason.
import { esc, tt } from './i18n.js'
import { $$, dialog, closeDialog, press, empty, selectTriggerHtml, wireSelect } from './ui.js'
import { choicesOf, settingTitle, readable } from './names.js'

export const count = (n) => tt(`${n} 条规则`, `${n} rule${n === 1 ? '' : 's'}`)

function levelsOf(ctx, name) {
    const section = name.split('.')[0], want = (ctx.spec(name).example || {}).level
    for (const key of Object.keys((ctx.core().schema || {})[section] || {})) {
        const spec = ctx.spec(`${section}.${key}`), choices = (spec.type || spec.kind) === 'choice' ? choicesOf(spec) : null
        if (choices && (want === undefined || choices.some((c) => c.value === want))) return choices
    }
    return null
}

// `changed(rules)`: told the list after each change, to show how many there are.
export function rulesDialog(ctx, name, changed) {
    const spec = ctx.spec(name), levels = levelsOf(ctx, name)
    const fields = spec.fields || {}, when = spec.fields_when || {}, example = spec.example || {}
    let rules = [...(ctx.value(name) || [])]
    const level = (v) => ((levels || []).find((c) => c.value === v) || { label: String(v) }).label
    const anyLabel = tt('不限', 'Any')
    const field = (key, kind, only = '') => {
        let ctl
        if (Array.isArray(kind)) {
            const opts = [{ value: '', label: anyLabel }, ...kind.map((v) => ({ value: String(v), label: readable(v) }))]
            ctl = selectTriggerHtml({
                cls: 'field',
                value: '',
                label: anyLabel,
                placeholder: anyLabel,
                attrs: `data-f="${esc(key)}" data-select-choices="${esc(JSON.stringify(opts))}"`,
            })
        } else {
            ctl = `<input class="field" data-f="${esc(key)}" data-kind="${esc(kind)}" ${kind === 'int' || kind === 'float' ? 'type="number" step="any"' : 'spellcheck="false"'} placeholder="${esc(example[key] ?? '')}">`
        }
        return `<label${only ? ` data-when="${esc(only)}" hidden` : ''}><span>${esc(readable(key))}</span>${ctl}</label>`
    }
    const initLevel = levels ? (levels.find((c) => c.value === example.level) || levels[0]) : null
    const levelControl = levels
        ? selectTriggerHtml({
            cls: 'field',
            value: initLevel ? String(initLevel.value) : '',
            label: initLevel ? initLevel.label : '',
            attrs: 'data-level',
        })
        : `<input class="field" data-level spellcheck="false" placeholder="${esc(example.level ?? '')}">`
    const d = dialog(`<h5>${esc(settingTitle(name, spec))}</h5><div class="rl" data-list></div>
<div class="lg">${tt('添加规则', 'Add rule')}</div>
<label><span>${tt('档位', 'Level')}</span>${levelControl}</label>
${Object.entries(fields).map(([key, kind]) => field(key, kind)).join('')}${Object.entries(when).map(([lv, more]) => Object.entries(more).map(([key, kind]) => field(key, kind, lv)).join('')).join('')}
<div class="row"><span class="res" role="status"></span><button type="button" class="btn quiet" data-no>${tt('关闭', 'Close')}</button><button type="button" class="btn" data-default>${tt('添加', 'Add')}</button></div>`)
    d.classList.add('wide')
    const res = d.querySelector('.res'), pick = d.querySelector('[data-level]')
    const list = () => {
        d.querySelector('[data-list]').innerHTML = rules.length ? rules.map((r, i) => `<div class="li"><div class="lm"><b>${esc(level(r.level))}</b><small>${esc(Object.entries(r).filter(([k]) => k !== 'level').map(([k, v]) => `${readable(k).toLowerCase()}: ${v}`).join(' · '))}</small></div>`
            + `<div class="la"><button type="button" class="b" data-remove="${i}">${tt('移除', 'Remove')}</button></div></div>`).join('') : empty(tt('暂无规则', 'No rules yet'))
        $$('[data-remove]', d).forEach((b) => press(b, () => save(rules.filter((_, i) => i !== +b.dataset.remove))))
    }
    const fit = () => $$('[data-when]', d).forEach((n) => { n.hidden = n.dataset.when !== pick.value })
    async function save(next) {
        res.innerHTML = `<span class="spin"></span>`
        const r = await ctx.save(name, next)
        if (!r.ok) { res.innerHTML = `<span class="c-failed">✕ ${esc(r.error || tt('保存失败', 'Failed to save'))}</span>${r.fix ? `<small class="fix">${esc(r.fix)}</small>` : ''}`; return false }
        rules = [...(ctx.value(name) || next)]
        res.innerHTML = `<span class="c-done">✓ ${tt('已保存', 'Saved')}</span>`
        list(); changed(rules)
        return true
    }
    if (levels) {
        wireSelect(pick, {
            options: levels.map((c) => ({ value: String(c.value), label: c.label })),
            value: initLevel ? String(initLevel.value) : '',
            onChange: fit,
        })
    } else {
        pick.oninput = fit
        pick.onchange = fit
    }
    $$('[data-select-choices]', d).forEach((btn) => {
        let options = []
        try { options = JSON.parse(btn.dataset.selectChoices || '[]') } catch { options = [] }
        wireSelect(btn, { options, value: btn.dataset.value || '', placeholder: anyLabel })
    })
    d.querySelector('[data-no]').onclick = closeDialog
    press(d.querySelector('[data-default]'), async () => {
        const rule = { level: pick.value.trim() }
        for (const input of $$('[data-f]', d)) {
            if (input.closest('[hidden]') || input.value.trim() === '') continue
            const kind = input.dataset.kind
            rule[input.dataset.f] = kind === 'int' || kind === 'float' ? Number(input.value) : input.value.trim()
        }
        if (Object.keys(rule).length < 2 && Object.keys(fields).length) { res.innerHTML = `<span class="c-failed">✕ ${tt('请先填写规则匹配条件。', 'Enter what this rule matches first.')}</span>`; return }
        if (await save([...rules, rule])) $$('[data-f]', d).forEach((input) => { input.value = '' })
    })
    list(); fit()
}
