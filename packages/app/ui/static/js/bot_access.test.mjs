import test from 'node:test'
import assert from 'node:assert/strict'

Object.defineProperty(globalThis, 'navigator', { value: { language: 'en' }, configurable: true })
globalThis.document = { documentElement: {}, body: {}, createElement: () => ({}), querySelector: () => null, querySelectorAll: () => [], addEventListener() {} }
globalThis.window = globalThis
globalThis.location = { search: '', href: 'http://localhost/' }
globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} }

const { allowsAccessItem, allowsAccessCapability, botAccessSummary, botAccessPillHtml } = await import('./bot_access.js')
const accessPage = await import('./pages/access.js')

test('bot_access helpers evaluate allow/deny, selected mode, and summaries accurately', () => {
    const bots = [
        { id: 'default', name: 'Default', access: { mode: 'all', mcp: { allow: [], deny: ['private-db'] }, skills: { allow: [], deny: [] }, capabilities: { desktop: false } } },
        { id: 'helper', name: 'Helper', access: { mode: 'selected', mcp: { allow: ['linear'], deny: [] }, skills: { allow: [], deny: [] }, capabilities: {} } },
        { id: 'old', name: 'Old', moved: true, access: { mode: 'all', mcp: { allow: [], deny: [] }, skills: { allow: [], deny: [] }, capabilities: {} } },
    ]
    assert.equal(allowsAccessItem(bots[0].access, 'mcp', 'linear'), true)
    assert.equal(allowsAccessItem(bots[0].access, 'mcp', 'private-db'), false)
    assert.equal(allowsAccessItem(bots[1].access, 'mcp', 'linear'), true)
    assert.equal(allowsAccessItem(bots[1].access, 'mcp', 'private-db'), false)
    assert.equal(allowsAccessCapability(bots[0].access, 'desktop'), false)
    assert.equal(allowsAccessCapability(bots[0].access, 'browser'), true)

    const allSum = botAccessSummary(bots, 'mcp', 'linear')
    assert.equal(allSum.allGranted, true)
    assert.equal(allSum.label, 'All bots (2)')

    const noneSum = botAccessSummary(bots, 'mcp', 'private-db')
    assert.equal(noneSum.count, 0)
    assert.equal(noneSum.label, 'None')

    const pill = botAccessPillHtml(bots, 'mcp', 'linear')
    assert.match(pill, /data-bot-access="mcp" data-item="linear"/)
    assert.match(pill, /All bots \(2\)/)
})

test('pages/access renders mode and capability labels from backend catalog SSOT', async () => {
    const snap = {
        identity: 'helper',
        access: {
            mode: 'selected',
            mcp: { allow: ['linear'], deny: [] },
            skills: { allow: [], deny: [] },
            capabilities: { web_search: false, browser: true, desktop: false, subagents: true },
        },
        catalog: {
            modes: [
                { value: 'all', en: 'Inherit global', zh: '默认继承全局' },
                { value: 'selected', en: 'Selected only', zh: '仅允许勾选' },
            ],
            capabilities: [
                { id: 'web_search', key: 'access.capability.web_search', title: { en: 'Web search', zh: '联网搜索' }, tag: 'search()', global_off_note: { en: 'off in General', zh: '全局已关闭' } },
                { id: 'desktop', key: 'access.capability.desktop', title: { en: 'Computer control', zh: '桌面控制' }, tag: 'computer', global_off_note: { en: 'package not installed', zh: '未安装扩展包' } },
            ],
        },
        mcp_servers: [{ name: 'linear', title: 'Linear', enabled: true, state: 'ready' }],
        global_skills: [{ name: 'checklist', on: true }],
        capabilities: { web_search: { global_on: true }, desktop: { global_on: true } },
    }
    const html = await accessPage.draw({
        id: 'helper',
        name: 'Helper',
        app: { identities: [{ id: 'helper', name: 'Helper' }] },
        spec: () => ({ title: { en: 'New global tools & skills', zh: '新增全局工具与技能' } }),
        get: async () => snap,
    })
    assert.match(html, /Selected only/)
    assert.match(html, /data-acc-item="mcp" data-name="linear"/)
    assert.match(html, /data-acc-cap="web_search"/)
    assert.match(html, /data-acc-cap="desktop"/)
    assert.match(html, /Computer control/)
})
