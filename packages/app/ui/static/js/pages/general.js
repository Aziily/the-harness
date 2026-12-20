// Settings › General (Global): appearance, language, chat preferences, notifications,
// startup, web search, and terminal editor.
import { tt } from '../i18n.js'

export const identity = false

export async function draw(ctx) {
    return ``
        + `<div class="lg">${tt('外观', 'Appearance')}</div>`
        + ctx.setting('general.language')
        + ctx.setting('general.theme')
        + `<div class="lg">${tt('对话', 'Chat')}</div>`
        + ctx.setting('general.thinking')
        + ctx.setting('general.background_activity')
        + ctx.setting('search.provider')
        + `<div class="lg">${tt('通知与启动', 'Notifications & Startup')}</div>`
        + ctx.setting('general.notifications')
        + ctx.setting('agent.autostart')
        + ctx.setting('agent.auto_resume')
        + ctx.setting('general.open_browser')
        + ctx.group(tt('终端对话', 'Terminal chat'), ['terminal.editor_mode'])
}

export function wire() {}
