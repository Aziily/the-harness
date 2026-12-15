import { esc, tt } from './i18n.js'
import { keysOf } from './keys.js'
import { ic } from './ui.js'

// Workbench views share one title row above the stage, including the collapsed sidebar toggle.
export function pageHeader(title, { cls = '', tabs = '', tabLabel = title } = {}) {
    return `<header class="cu-head${cls ? ' ' + cls : ''}">
        ${ic('sidebar', tt('展开左栏', 'Show sidebar'), { act: 'side-toggle', keys: keysOf('sidebar'), cls: 'show-side' })}
        <h2>${esc(title)}</h2>
        ${tabs ? `<nav class="cu-tabs" role="tablist" aria-label="${esc(tabLabel)}">${tabs}</nav>` : ''}
    </header>`
}
