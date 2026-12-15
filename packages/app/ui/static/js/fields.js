// A setting as every settings page draws it: a row with what the setting is and its control
// by kind, and what happens when the control changes: the value is saved at once, "Saved"
// shows beside it, and when the host refuses, its reason and fix show there and the control
// goes back to the value the host still has. Titles, hints and the names of choices
// are the host's (names.js).
import { esc, tt } from './i18n.js'
import { $$, toggle, lock, flash, selectTriggerHtml, wireSelect } from './ui.js'
import { settingTitle, settingHint, choicesOf, said } from './names.js'
import { count } from './rules.js'

// name: "section.key"; spec: the host's description of it; `only`: the values a page offers
// of a choice; `tag`: a word beside the title (whom the setting is for); `long`: a text of
// several lines. A resettable number inherits the host's value when cleared.
// `choices`: [{value, label}] where the page knows what can be chosen (the models of a list).
export function settingRow({ name, spec = {}, value, title, only, choices, tag = '', long = false, step, resettable = false }) {
    const type = spec.type || spec.kind || (typeof value === 'boolean' ? 'bool' : typeof value === 'number' ? 'float' : value === undefined ? '' : 'text')
    if (!type) return '' // a setting this host does not have
    const label = settingTitle(name, spec, title)
    const hint = settingHint(spec)
    const id = `sr-${name}`.replace(/[^A-Za-z0-9_-]/g, '-')
    const offered = choices || choicesOf(spec, only)
    const range = (type === 'int' || type === 'float') && Array.isArray(spec.bounds) ? spec.bounds : []
    const limit = (attribute, v) => (v !== undefined && v !== null ? ` ${attribute}="${esc(v)}"` : '')
    const placeholder = limit('placeholder', said(spec.placeholder) || null)
    let control
    if (type === 'bool') control = toggle(!!value, label)
    else if (offered) {
        const all = value === undefined || value === null || offered.some((c) => String(c.value) === String(value)) ? offered : [{ value, label: String(value) }, ...offered]
        const cur = all.find((c) => String(c.value) === String(value)) || all[0]
        const payload = JSON.stringify(all.map((c) => ({ value: String(c.value), label: String(c.label) })))
        control = selectTriggerHtml({
            value: cur ? String(cur.value) : String(value ?? ''),
            label: cur ? String(cur.label) : String(value ?? ''),
            attrs: `aria-labelledby="${id}" data-select data-choices="${esc(payload)}"`,
        })
    } else if (type === 'int' || type === 'float') {
        control = `<input type="number" aria-labelledby="${id}" step="${esc(step ?? (type === 'int' ? 1 : 'any'))}"${limit('min', range[0])}${limit('max', range[1])}${resettable ? ' data-resettable' : ''}${placeholder} value="${esc(value ?? '')}">`
    } else if (type === 'rules') control = `<span class="ro" data-count>${esc(count((value || []).length))}</span><button type="button" class="b" data-rules aria-describedby="${id}">${tt('编辑…', 'Edit…')}</button>`
    else if (type === 'map') {
        const entries = (value && typeof value === 'object' && !Array.isArray(value))
            ? Object.entries(value).filter(([, v]) => v !== null && v !== undefined && v !== '' && v !== 'default')
            : []
        const summary = entries.length ? entries.map(([k, v]) => `${k}=${v}`).join(', ') : tt('默认', 'Default')
        control = `<span class="ro">${esc(summary)}</span>`
    } else if (Array.isArray(value)) control = `<span class="ro">${esc(value.join(', '))}</span>`
    else if (long) control = `<textarea rows="3" aria-labelledby="${id}"${placeholder}>${esc(value ?? '')}</textarea>`
    else control = `<input type="text" aria-labelledby="${id}"${placeholder} value="${esc(value ?? '')}">`
    return `<div class="sr${long ? ' long' : ''}" data-name="${esc(name)}" data-type="${esc(type)}">`
        + `<div><b id="${id}">${esc(label)}${tag ? `<span class="tag">${esc(tag)}</span>` : ''}</b>${hint ? `<small>${esc(hint)}</small>` : ''}</div><div class="ctl">${control}</div></div>`
}

// save(name, value) → the result of the request ({ok} or {ok: false, error, fix});
// rules(name, told) opens the editor of a list of rules and tells `told` the list after each change.
export function wireSettings(pane, save, rules) {
    $$('.sr[data-name]', pane).forEach((row) => {
        const { name, type } = row.dataset
        const holder = row.querySelector('.ctl')
        const done = (r) => {
            if (r && r.ok) flash(holder, tt('已保存', 'Saved'))
            else flash(holder, (r && r.error) || tt('保存失败', 'Failed to save'), { error: true, fix: (r && r.fix) || '' })
            return !!(r && r.ok)
        }
        const edit = row.querySelector('[data-rules]')
        if (edit) edit.onclick = () => rules(name, (list) => { row.querySelector('[data-count]').textContent = count(list.length) })
        const t = row.querySelector('.tog')
        if (t) {
            t.onclick = () => {
                if (t.getAttribute('aria-busy') === 'true') return
                const want = !t.classList.contains('on')
                lock(t, save(name, want).then((r) => { if (done(r)) { t.classList.toggle('on', want); t.setAttribute('aria-checked', want ? 'true' : 'false') } }))
            }
        }
        const selBtn = row.querySelector('[data-select][data-choices]')
        if (selBtn) {
            let options = []
            try { options = JSON.parse(selBtn.dataset.choices || '[]') } catch { options = [] }
            const ctrl = wireSelect(selBtn, {
                options,
                value: selBtn.dataset.value || '',
                align: 'end',
                onChange: (val, prev) => {
                    lock(selBtn, save(name, val).then((r) => {
                        if (!done(r)) ctrl.setValue(prev, { silent: true })
                    }))
                },
            })
            return
        }
        const i = row.querySelector('select, input, textarea')
        if (!i) return
        i.dataset.was = i.value
        i.onchange = () => {
            let v = i.value
            if (type === 'int' || type === 'float') {
                const reset = !v && i.hasAttribute('data-resettable') && !i.validity.badInput
                v = reset ? null : type === 'int' ? parseInt(i.value, 10) : parseFloat(i.value)
                if (Number.isNaN(v)) { i.value = i.dataset.was; done({ ok: false, error: tt('请输入数字。', 'Enter a number.') }); return }
            }
            lock(i, save(name, v).then((r) => {
                if (!done(r)) { i.value = i.dataset.was; return }
                if (v === null) i.value = r.data?.values?.[name] ?? ''
                i.dataset.was = i.value
            }))
        }
    })
}
