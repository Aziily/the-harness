// HARNESS_TEST_CHROME=/path/to/chrome node --test tests/calendar_browser.test.mjs
import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { readFile, mkdtemp, rm } from 'node:fs/promises'
import { createServer } from 'node:http'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import test from 'node:test'

const chrome = process.env.HARNESS_TEST_CHROME
// An outer process sandbox can prevent Chromium from starting its own nested sandbox.
const chromeFlags = process.env.HARNESS_TEST_CHROME_OUTER_SANDBOX === '1' ? ['--no-sandbox', '--disable-breakpad'] : []
const staticRoot = new URL('../packages/app/ui/static/', import.meta.url)
const fixture = `<!doctype html><html lang="en"><meta charset="utf-8">
<link rel="stylesheet" href="/archive/archive.css">
<link rel="stylesheet" href="/tokens.css">
<link rel="stylesheet" href="/app.css">
<div class="app" data-view="calendar"><div class="pc"></div></div><output id="result">RUNNING</output>
<script type="module">
import * as calendar from '/js/calendar.js'
import { setLanguage } from '/js/i18n.js'
import { wireActions } from '/js/ui.js'
import * as keys from '/js/keys.js'
const $ = (s) => document.querySelector(s)
const $$ = (s) => [...document.querySelectorAll(s)]
const check = (condition, message) => { if (!condition) throw new Error(message) }
const press = (key) => document.activeElement.dispatchEvent(new KeyboardEvent('keydown', { key, bubbles: true }))
const waitFor = async (selector) => {
    for (let i = 0; i < 100; i++) { if ($(selector)) return $(selector); await new Promise((resolve) => setTimeout(resolve, 15)) }
    throw new Error('Not found: ' + selector)
}
try {
    setLanguage('en')
    const now = new Date(), time = new Date(now.getFullYear(), now.getMonth(), now.getDate(), 8, 30).getTime() / 1000
    const entries = Array.from({ length: 16 }, (_, i) => ({ id: 'log-' + i, title: 'Activity ' + i, who: 'own', start: time + i * 60, end: time + (i + 1) * 60, outcome: 'done' }))
    entries.push({ id: 'log-alert', title: 'Needs approval', who: 'own', start: time + 8 * 60, end: time + 32 * 60, outcome: 'waiting' })
    entries.push({ id: 'log-alone', title: 'Uncrowded reminder', who: 'own', start: time + 3 * 3600, end: time + 4 * 3600, outcome: 'done' })
    entries.push({ id: 'live-run1', title: 'Building proofs', who: 'own', kind: 'turn', start: time + 5 * 3600, end: time + 6 * 3600, has_end: true, outcome: 'pending', live: true, place: 'sihan-machine' })
    window.fetch = async (url) => {
        const u = new URL(url, location.href)
        const found = entries.filter((e) => e.title === 'Activity 15').map((e) => ({ ...e, id: 'log-42' }))
        return Response.json(u.pathname.endsWith('/usage') ? {} : { entries: u.searchParams.has('q') ? found : entries })
    }
    const app = { view: 'calendar', identity: { id: 'fixture' } }
    calendar.actions(app, { blocked: () => false })
    keys.onEscape(55, calendar.escape)
    keys.start({ blocked: () => false })
    wireActions(document.body)
    await calendar.open(app)
    for (const theme of ['light', 'dark']) {
        document.documentElement.dataset.theme = theme
        const title = $('.pc header').getBoundingClientRect()
        const stage = $('.pc-main').getBoundingClientRect()
        check(title.height > 0 && stage.height > 0 && stage.top === title.bottom,
            theme + ': calendar stage starts directly below its title bar')
    }
    const block = await waitFor('.pc-group')
    check($$('.pc-group').length === 1, 'one block for the burst')
    check(block.getBoundingClientRect().height >= 24, 'block has a usable click target')
    check($('[data-id="log-alone"]'), 'unrelated reminder remains visible')
    const liveEl = $('[data-id="live-run1"]')
    check(liveEl && liveEl.classList.contains('live') && liveEl.querySelector('.oc.pending'), 'live running turn renders with live state and pending indicator')
    check(liveEl.textContent.includes('now'), 'live running turn shows open-ended now span')
    liveEl.dispatchEvent(new PointerEvent('pointerdown', { button: 0, pointerId: 1, bubbles: true }))
    liveEl.dispatchEvent(new PointerEvent('pointerup', { button: 0, pointerId: 1, bubbles: true }))
    const livePop = $('.pc-pop.card')
    check(livePop && livePop.textContent.includes('in progress') && livePop.textContent.includes('now'), 'live running card shows in-progress status')
    press('Escape')
    block.click()
    const pop = $('.pc-group-pop')
    check(pop && block.getAttribute('aria-expanded') === 'true', 'click opens list and expands block')
    const rows = $$('.pc-group-list button')
    check(rows.length === 17 && rows[0].textContent.includes('Needs approval'), 'pending item leads the complete list')
    rows[0].focus()
    press('ArrowDown')
    check(document.activeElement === rows[1], 'arrows move between rows')
    const list = $('.pc-group-list')
    list.scrollTop = list.scrollHeight
    const scroll = list.scrollTop
    check(scroll > 0, 'the long list scrolls')
    rows.at(-1).click()
    check($('.pc-group-pop') === pop && pop.getAttribute('aria-label') === 'Activity 15', 'details replace the contents of the same popover')
    press('Escape')
    check($('.pc-group-list').scrollTop === scroll && document.activeElement.dataset.row === '16', 'Escape restores list scroll and row focus')
    press('Escape')
    check(!$('.pc-group-pop') && document.activeElement === block, 'second Escape restores block focus')
    check(block.getAttribute('aria-expanded') === 'false', 'collapsed state is exposed')
    const find = $('.pc-find')
    find.value = 'Activity 15'
    find.dispatchEvent(new Event('input', { bubbles: true }))
    const hit = await waitFor('[data-act="cal-hit"]')
    hit.click()
    await waitFor('.pc-group-pop [data-back]')
    check($('.v-day') && $('.pc-group-pop').getAttribute('aria-label') === 'Activity 15', 'search directly opens grouped event details in day view')
    $('[data-back]').click()
    check($$('.pc-group-list button').length === 16, 'day view keeps the pending item outside the group')
    $('#result').textContent = 'PASS'
} catch (err) { $('#result').textContent = 'FAIL: ' + err.message }
</script>`

// The host answers each read and write only when the page says so, so the order is the test's.
const autonomyFixture = `<!doctype html><html lang="en"><meta charset="utf-8">
<link rel="stylesheet" href="/app.css">
<div class="app" data-view="calendar"><div class="pc"></div></div><output id="result">RUNNING</output>
<script type="module">
import * as calendar from '/js/calendar.js'
import { setLanguage } from '/js/i18n.js'
const $ = (s) => document.querySelector(s)
const check = (condition, message) => { if (!condition) throw new Error(message) }
const settle = () => new Promise((resolve) => setTimeout(resolve, 50))
const held = () => { let answer; const promise = new Promise((resolve) => { answer = resolve }); return { promise, answer } }
const week = (paused) => ({ entries: [], paused_own: paused })
try {
    setLanguage('en')
    const reads = [], writes = []
    window.fetch = async (url, init = {}) => {
        const path = new URL(url, location.href).pathname
        if (path === '/api/agent/calendar') { const r = held(); reads.push(r); return Response.json(await r.promise) }
        if (path === '/api/agent/own') { const w = held(); writes.push({ body: JSON.parse(init.body), ...w }); return Response.json(...await w.promise) }
        return Response.json({})
    }
    const app = { view: 'calendar', identity: { id: 'fixture' } }
    calendar.actions(app, { blocked: () => false })
    let opening = calendar.open(app)
    await settle()
    let own = $('[data-own]')
    check(own.matches('[role="switch"]') && !own.closest('.pc-cals'), 'pause is a switch outside the filters')
    check(own.labels[0].textContent.trim() === 'Pause autonomous work', 'calendar names the pause action')
    check(own.disabled && own.indeterminate, 'switch waits for the first read')
    reads.at(-1).answer(week(false))
    await opening
    check(!own.disabled && !own.indeterminate && !own.checked, 'switch shows the mode it read')

    calendar.refresh()
    await settle()
    const older = reads.at(-1)
    own.click()
    await settle()
    check(writes.length === 1 && writes[0].body.on === false && writes[0].body.identity === 'fixture', 'one write asks to pause')
    check(own.disabled, 'switch waits while the write is on its way')
    older.answer(week(false))
    await settle()
    check(own.disabled, 'a read sent before the write does not end the wait')

    opening = calendar.open(app)
    await settle()
    reads.at(-1).answer(week(false))
    await opening
    own = $('[data-own]')
    check(own.disabled, 'switch still waits for the write after the calendar opens again')
    own.click()
    await settle()
    check(writes.length === 1, 'no second write while the first is on its way')

    writes[0].answer([{ paused_own: true }])
    await settle()
    own = $('[data-own]')
    check(!own.disabled && own.checked, 'switch shows the written mode in the reopened calendar')
    reads.at(-1).answer(week(true))
    await settle()
    own = $('[data-own]')
    check(!own.disabled && own.checked, 'the read after the write agrees')

    own.click()
    await settle()
    check(writes.length === 2 && writes[1].body.on === true && own.disabled, 'a second change writes once the first is done')
    writes[1].answer([{ error: 'Host refused' }, { status: 500 }])
    await settle()
    own = $('[data-own]')
    check(!own.disabled && own.checked, 'a refused write leaves the mode it had')
    check([...document.querySelectorAll('.toast.error')].some((t) => t.textContent.includes('Host refused')), 'a refused write says why')
    reads.at(-1).answer(week(true))
    await settle()

    own.click()
    await settle()
    check(writes.length === 3 && writes[2].body.identity === 'fixture', 'the change is written for this identity')
    app.identity = { id: 'other' }
    opening = calendar.open(app)
    await settle()
    reads.at(-1).answer(week(true))
    await opening
    own = $('[data-own]')
    check(!own.disabled && own.checked, "another identity's switch does not wait for this one's write")
    writes[2].answer([{ paused_own: false }])
    await settle()
    own = $('[data-own]')
    check(!own.disabled && own.checked, "this identity's answer leaves the other's switch as it was")
    $('#result').textContent = 'PASS'
} catch (err) { $('#result').textContent = 'FAIL: ' + err.message }
</script>`

const identitiesFixture = (afterSearch) => `<!doctype html><html lang="en"><meta charset="utf-8">
<link rel="stylesheet" href="/app.css">
<div class="app" data-view="calendar"><div class="pc"></div><div class="pg-layer"></div></div>
<output id="result">RUNNING</output>
<script type="module">
import * as calendar from '/js/calendar.js'
import { setLanguage } from '/js/i18n.js'
import { wireActions } from '/js/ui.js'
const $ = (s) => document.querySelector(s)
const $$ = (s) => [...document.querySelectorAll(s)]
const check = (condition, message) => { if (!condition) throw new Error(message) }
const settle = () => new Promise((resolve) => setTimeout(resolve, 50))
const press = (key) => document.activeElement.dispatchEvent(new KeyboardEvent('keydown', { key, bubbles: true }))
const select = async (name, selector = '.pc-source') => {
    check($(selector)?.getClientRects().length, 'missing calendar picker ' + selector)
    $(selector).click()
    const item = $$('.menu button').find((b) => b.querySelector('b')?.textContent === name)
    check(item, 'missing option ' + name)
    item.click()
    await settle()
}
const schedules = async () => {
    if ($('.pc-views-sel').getClientRects().length) return select('Schedule', '.pc-views-sel')
    $('[data-act="cal-view"][data-arg="schedule"]').click()
    await settle()
}
try {
    setLanguage('en')
    const identities = [{ id: 'a', name: 'Alpha' }, { id: 'b', name: 'Beta' }, { id: 'c', name: 'Retired', moved: true }]
    const app = { view: 'calendar', identity: identities[0], identities }
    const reads = [], writes = []
    const start = new Date().setHours(10, 0, 0, 0) / 1000
    let delayBeta = false, releaseBeta, failBeta = false
    window.fetch = async (url, init = {}) => {
        const u = new URL(url, location.href)
        if (init.method === 'POST') writes.push(u.pathname)
        if (u.pathname !== '/api/agent/calendar') return Response.json({})
        const id = u.searchParams.get('identity')
        reads.push(id)
        if (id === 'b' && failBeta) return Response.json({ error: 'offline' }, { status: 500 })
        if (id === 'b' && delayBeta) await new Promise((resolve) => { releaseBeta = resolve })
        // Calendar ids and chat ids are only unique within one identity.
        return Response.json({ paused_own: false, entries: [{
            id: 'c1', title: 'Review', kind: 'task', planned: true, by: 'owner', chat: 'main',
            start, end: start + 1800, note: 'notes for ' + id,
        }] })
    }
    calendar.actions(app, { blocked: () => false })
    wireActions(document.body)
    await calendar.open(app)
    check($('.pc-source') && reads.join() === 'a', 'start on the active identity only')
    await schedules()
    check($('[data-sched-edit]') && $('[data-sched-del]'), 'default calendar is editable')
    await select('All identities')
    check($('[data-own]').disabled, 'pause switch is disabled across all identities')
    const titles = () => $$('.sched-main b').map((b) => b.textContent)
    check(titles().length === 2 && ['Alpha', 'Beta'].every((s) => titles().some((t) => t.includes(s))), 'two labeled schedules survive matching ids and times')
    check(!reads.includes('c'), 'retired calendars are never read')
    check(!$('[data-sched-edit], [data-sched-del]'), 'no schedule writes in aggregate view')
    check(!$$('.pc-create, .pc-own, .pc-budget').some((el) => el.getClientRects().length), 'no active identity controls in aggregate view')
    press('c')
    check(!$('.pg-layer.open'), 'keyboard cannot open the create form')
    const find = $('.pc-find')
    find.value = 'Review'
    find.dispatchEvent(new Event('input', { bubbles: true }))
    for (let i = 0; i < 20 && !$('.pc-found'); i++) await settle()
    const hits = $$('.pc-found .hit')
    check(hits.length === 2, 'search includes both calendars')
    ${afterSearch}
    check(!writes.length && app.identity.id === 'a', 'viewing calendars leaves the active identity untouched')
    $('#result').textContent = 'PASS'
} catch (err) { $('#result').textContent = 'FAIL: ' + err.message }
</script>`

// Serves `page` with the app's styles and modules and returns what it wrote into #result.
async function inChromium(page) {
    const profile = await mkdtemp(join(tmpdir(), 'harness-calendar-'))
    const server = createServer(async (req, res) => {
        const path = new URL(req.url, 'http://localhost').pathname
        if (path === '/') return res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' }).end(page)
        const type = ['/app.css', '/tokens.css', '/archive/archive.css'].includes(path) ? 'text/css'
            : /^\/archive\/fonts\/[a-z0-9-]+\.ttf$/.test(path) ? 'font/ttf'
            : /^\/js\/[a-z0-9-]+\.js$/.test(path) ? 'text/javascript' : null
        if (!type) return res.writeHead(404).end()
        try {
            const data = await readFile(new URL(path.slice(1), staticRoot))
            res.writeHead(200, { 'Content-Type': type }).end(data)
        } catch { res.writeHead(404).end() }
    })
    try {
        await new Promise((resolve, reject) => server.once('error', reject).listen(0, '127.0.0.1', resolve))
        const result = await new Promise((resolve, reject) => {
            let stdout = '', stderr = ''
            const child = spawn(chrome, [...chromeFlags, '--headless', '--no-first-run', '--no-default-browser-check', '--disable-background-networking', '--lang=en', '--window-size=1000,800', '--dump-dom', '--virtual-time-budget=5000', '--user-data-dir=' + profile, 'http://127.0.0.1:' + server.address().port], { signal: AbortSignal.timeout(25000) })
            child.stdout.on('data', (s) => { stdout += s })
            child.stderr.on('data', (s) => { stderr += s })
            child.on('error', reject)
            child.on('close', (code) => resolve({ code, stdout, stderr }))
        })
        assert.equal(result.code, 0, result.stderr)
        const state = /<output id="result">(.*?)<\/output>/.exec(result.stdout)?.[1]
        assert.notEqual(state, undefined, result.stderr)
        return state
    } finally {
        server.closeAllConnections()
        await new Promise((resolve) => server.close(resolve))
        await rm(profile, { recursive: true, force: true, maxRetries: 3 })
    }
}

const skip = !chrome && 'Set HARNESS_TEST_CHROME to an installed Chromium executable'

test('calendar burst opens a navigable list and searchable details in Chromium', { skip }, async () => {
    assert.equal(await inChromium(fixture), 'PASS')
})

test('autonomous switch waits for its mode and for a change on its way, across reopening', { skip }, async () => {
    assert.equal(await inChromium(autonomyFixture), 'PASS')
})

test('calendar filters overlapping schedules by identity without switching or writing', { skip }, async () => {
    const page = identitiesFixture(`
        hits.find((hit) => hit.textContent.includes('Beta')).click()
        await settle()
        check($('.pc-pop.card')?.textContent.includes('notes for b'), 'open the matching identity despite identical id and start')
        check(!$('.pc-pop [data-chat], .pc-pop [data-edit], .pc-pop [data-delete]'), 'foreign details offer no edit, delete or active chat link')
        press('Delete')
        press('e')
        check(!$('.pg-layer.open') && writes.length === 0, 'keyboard cannot change a foreign entry')
        await schedules()
        await select('Beta')
        check(titles().length === 1 && titles()[0].includes('Beta') && !$('[data-sched-edit], [data-sched-del]'), 'filter to another calendar without enabling edits')
        check($('[data-own]').disabled, 'pause switch is disabled on another identity')
        delayBeta = true
        const stale = calendar.refresh()
        await settle()
        await select('Alpha')
        releaseBeta()
        await stale
        await settle()
        check(titles().length === 1 && $('[data-sched-edit]') && $('[data-sched-del]'), 'active calendar is editable again')
        const pause = $('[data-own]')
        check(!pause.disabled && !pause.indeterminate && !pause.checked, 'returning to unpaused Alpha restores an unchecked pause switch')
        check($('.sched-row').textContent.includes('notes for a'), 'a late response cannot overwrite the active entry')
    `)
    assert.equal(await inChromium(page), 'PASS')
})

test('all-identities search follows membership changes without a new query', { skip }, async () => {
    const page = identitiesFixture(`
        app.identities = [identities[0], { ...identities[1], moved: true }, { id: 'c', name: 'Gamma' }]
        await calendar.refresh()
        await settle()
        const names = $$('.pc-found .hit').map(hit => hit.textContent)
        check(names.length === 2 && names.some(t => t.includes('Alpha')) && names.some(t => t.includes('Gamma'))
            && !names.some(t => t.includes('Beta')), 'search drops retired Beta and includes newly available Gamma')
    `)
    assert.equal(await inChromium(page), 'PASS')
})

test('retry recovers a failed calendar refresh while searching all identities', { skip }, async () => {
    const page = identitiesFixture(`
        failBeta = true
        await calendar.refresh()
        const retry = $('.st-problem [data-act="cal-refresh"]')
        check(retry, 'failed calendar refresh offers a retry')
        failBeta = false
        retry.click()
        await settle()
        check(find.value === 'Review' && $$('.pc-found .hit').length === 2, 'retry restores the current search')
    `)
    assert.equal(await inChromium(page), 'PASS')
})
