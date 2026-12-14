import test from 'node:test'
import assert from 'node:assert/strict'
if (!globalThis.navigator) Object.defineProperty(globalThis, 'navigator', { value: { language: 'en' } })
globalThis.document ??= { documentElement: { lang: 'en' } }
const { setLanguage } = await import('./i18n.js')
const { chatBarState } = await import('./chat-state.js')
test('a paused identity keeps the current chat activity and suppresses idle presence', () => {
    setLanguage('en')
    for (const [flag, cls, label] of [['wait', 'wait', 'needs approval'], ['stopping', 'stopping', 'stopping'], ['busy', 'busy', 'running']]) {
        const state = chatBarState({ paused: true, [flag]: true, presence: 'at work' })
        assert.match(state.text, /Identity paused/i)
        assert.ok(state.text.includes(label))
        assert.equal(state.kind, cls)
    }
    assert.deepEqual(chatBarState({ paused: true, presence: 'at work' }), { text: '‖ Identity paused', kind: '' })
    assert.deepEqual(chatBarState({ presence: 'at work' }), { text: 'at work', kind: 'presence' })
})
