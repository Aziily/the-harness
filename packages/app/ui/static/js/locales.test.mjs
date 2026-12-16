// A community language is a catalog keyed by the English string: what it has is shown, what it
// lacks is read in English, and the two languages written into the page's calls are unchanged.
import assert from 'node:assert/strict'
import test from 'node:test'

globalThis.location ??= { origin: 'http://127.0.0.1', search: '' }
globalThis.document ??= { documentElement: { lang: 'en' } }

const i18n = await import('./i18n.js')

test('english and chinese keep the strings their calls already hold', () => {
    i18n.setLanguage('en')
    assert.equal(i18n.tt('保存', 'Save'), 'Save')
    i18n.setLanguage('zh')
    assert.equal(i18n.tt('保存', 'Save'), '保存')
    assert.equal(i18n.language(), 'zh')
    assert.equal(globalThis.document.documentElement.lang, 'zh-CN')
})

test('a community catalog is read by the English string and falls back to it', () => {
    i18n.setLanguage('ja')
    i18n.useCatalog('ja', { Save: '保存', Send: '送信' })
    assert.equal(i18n.tt('保存', 'Save'), '保存')
    assert.equal(i18n.tt('发送', 'Send'), '送信')
    assert.equal(i18n.tt('取消', 'Cancel'), 'Cancel')
    assert.equal(i18n.language(), 'ja')
    assert.equal(globalThis.document.documentElement.lang, 'ja')
})

test('a catalog of another language does not replace the current one', () => {
    i18n.setLanguage('ja')
    i18n.useCatalog('ja', { Save: '保存' })
    i18n.useCatalog('ko', { Save: '저장' })
    assert.equal(i18n.tt('保存', 'Save'), '保存')
})

test('the shipped catalogs are objects of non-empty strings with a real language code', async () => {
    const { readdirSync, readFileSync } = await import('node:fs')
    const folder = new URL('../locales/', import.meta.url)
    const files = readdirSync(folder).filter((name) => name.endsWith('.json'))
    assert.ok(files.length > 0, 'at least one community catalog ships with the page')
    for (const name of files) {
        const code = name.slice(0, -'.json'.length)
        assert.match(code, /^[a-z]{2,3}(-[A-Za-z0-9]{2,8})*$/, `${name} names a language code`)
        assert.ok(!['en', 'zh'].includes(code), `${name} is a community language, not one of the two built in`)
        const entries = JSON.parse(readFileSync(new URL(name, folder), 'utf8'))
        assert.ok(entries && typeof entries === 'object' && !Array.isArray(entries), `${name} is an object`)
        for (const [key, value] of Object.entries(entries)) {
            assert.ok(key.trim(), `${name} has no empty key`)
            assert.equal(typeof value, 'string', `${name}: ${key} is a string`)
            assert.ok(value.trim(), `${name}: ${key} is not empty`)
        }
    }
})

test('a language the page does not have as a catalog still reads English', async () => {
    i18n.setLanguage('ko')
    await new Promise((resolve) => setTimeout(resolve, 20))
    assert.equal(i18n.tt('保存', 'Save'), 'Save')
})
