import { tt } from './i18n.js'

export function chatBarState({ paused, wait, stopping, busy, presence }) {
    const kind = wait ? 'wait' : stopping ? 'stopping' : busy ? 'busy' : !paused && presence ? 'presence' : ''
    const activity = { wait: tt('● 待批准', '● needs approval'), stopping: tt('● 正在停止…', '● stopping…'),
        busy: tt('● 运行中', '● running'), presence, '': '' }[kind]
    const identity = paused ? tt('‖ 身份已暂停', '‖ Identity paused') : ''
    return { text: [identity, activity].filter(Boolean).join(' · '), kind }
}
