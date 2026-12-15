// HARNESS_TEST_CHROME=/path/to/chrome node --test tests/stop_interrupt_browser.test.mjs
// End-to-end Desktop GUI verification of Stop -> Stopping… -> Force stop -> Idle across light and dark themes.
import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { readFile, mkdtemp, rm, writeFile } from 'node:fs/promises'
import { createServer } from 'node:http'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import test from 'node:test'

const chrome = process.env.HARNESS_TEST_CHROME
const chromeFlags = process.env.HARNESS_TEST_CHROME_OUTER_SANDBOX === '1' ? ['--no-sandbox', '--disable-breakpad'] : []
const staticRoot = new URL('../packages/app/ui/static/', import.meta.url)

const fixture = `<!doctype html><html lang="zh-CN" data-theme="light"><meta charset="utf-8">
<link rel="stylesheet" href="/archive/archive.css">
<link rel="stylesheet" href="/tokens.css">
<link rel="stylesheet" href="/app.css">
<style>html,body,.app{height:100%;margin:0;}</style>
<div class="app" data-view="chat">
  <main class="pg-main">
    <header class="pg-bar">
      <div class="pg-crumb"><span class="title">Stop UX Test</span></div>
      <span class="state"></span>
      <span class="grow"></span>
    </header>
    <div class="pg-chatarea">
      <div class="pg-thread"><div class="pg-feed"></div></div>
      <div class="pg-composer-dock"></div>
    </div>
  </main>
  <div class="pg-layer"></div>
</div>
<output id="result">RUNNING</output>
<script type="module">
import * as composer from '/js/composer.js'
import * as onboarding from '/js/onboarding.js'
import * as chat from '/js/chat.js'
import { setLanguage } from '/js/i18n.js'
import { on, wireActions } from '/js/ui.js'

const $ = (s) => document.querySelector(s)
const check = (cond, msg) => { if (!cond) throw new Error(msg) }
const nextFrame = () => new Promise((r) => setTimeout(r, 25))
const visible = (el) => el?.checkVisibility({ visibilityProperty: true })

try {
    setLanguage('zh')
    $('.pg-composer-dock').innerHTML = composer.frameHtml()
        + '<div class="pg-status"><button type="button" class="pick where" hidden></button><button type="button" class="pick wt" hidden></button></div>'

    let isBusy = true
    const stopRequests = []
    window.fetch = async (url, opts) => {
        const u = new URL(url, location.href)
        if (u.pathname === '/api/app/found') return Response.json({ needed: true })
        if (u.pathname === '/api/agent/stop' && opts && opts.method === 'POST') {
            const body = JSON.parse(opts.body || '{}')
            stopRequests.push(body)
            // Backend signals async cancellation; turn stays busy until teardown completes.
            return Response.json({ stopped: true, queued: 0, held: false, ...(body.force ? { forced: true } : {}) })
        }
        return Response.json({})
    }

    const app = {
        view: 'chat',
        identity: { id: 'neon', name: 'Neon' },
        chat: 'c1',
        chats: [{ chat: 'c1', kind: 'new', title: 'Stop UX Test', mode: 'full' }],
        life: { places: [], busy: ['c1'], stopping: [] },
        live: { c1: { job: 'j1', text: '', reasoning: '', since: Date.now() / 1000, step: { label: '运行 ssh slow_cmd' } } },
        queue: { c1: { held: false, running: { id: 'j1' }, queued: [] } },
        stopping: {},
        records: { c1: [{ seq: 1, event: 'user', text: 'check remote', time: Date.now() / 1000 }] },
        approvals: [],
        values: { general: { thinking: 'collapsed' } },
        isDraft: () => false,
        row: () => app.chats[0],
        busy: () => isBusy,
        isStopping: (c = app.chat) => isBusy && (Boolean(app.stopping[c]) || (app.life.stopping || []).includes(c)),
        setStopping: (c, onVal, { forced = false } = {}) => {
            if (onVal) {
                const prev = app.stopping[c]
                app.stopping[c] = { since: (prev && prev.since) || Date.now(), forced: Boolean(forced || (prev && prev.forced)) }
            } else {
                delete app.stopping[c]
            }
        },
        kick: () => {},
        drawChat: () => {
            const s = $('.pg-bar .state')
            const stopping = app.isStopping(app.chat)
            s.className = 'state' + (stopping ? ' stopping' : isBusy ? ' busy' : '')
            s.textContent = stopping ? '● 正在停止…' : isBusy ? '● 运行中' : ''
            $('.pg-feed').innerHTML = chat.renderFeed(app.records.c1, {
                name: 'Neon', identity: 'neon', chat: 'c1', titles: {}, thinking: 'collapsed',
                busy: isBusy, stopping, live: isBusy ? app.live.c1 : null,
            }).join('')
            composer.draw(app)
        },
    }

    on('turn-stop', () => composer.stop(app))
    wireActions(document.body)

    await composer.loadSources()

    const verifyTheme = async (theme) => {
        document.documentElement.dataset.theme = theme
        isBusy = true
        app.stopping = {}
        app.life.stopping = []
        stopRequests.length = 0
        app.drawChat()
        await nextFrame()

        const btn = $('.pg-compose .stop')
        const stateEl = $('.pg-bar .state')
        check(btn && !btn.hidden, theme + ': stop button visible while busy')
        check(!btn.disabled && !btn.classList.contains('is-stopping') && !btn.classList.contains('is-force'), theme + ': initial ready state')
        check(stateEl.textContent === '● 运行中', theme + ': header shows running')
        const readyRect = btn.getBoundingClientRect()
        check(readyRect.width >= 26 && readyRect.height >= 26, theme + ': stop button has tangible hitbox')

        // 1. Click Stop -> immediate is-stopping with spinner + header/feed Stopping… even after HTTP returns
        btn.click()
        await nextFrame()
        check(stopRequests.length === 1 && !stopRequests[0].force, theme + ': first click sends graceful stop')
        check(btn.classList.contains('is-stopping') && btn.disabled, theme + ': stays in is-stopping after HTTP returns while busy')
        const spinEl = btn.querySelector('.spin')
        check(Boolean(spinEl), theme + ': renders centered spinner inside stop button')
        const bRect = btn.getBoundingClientRect(), sRect = spinEl.getBoundingClientRect()
        check(Math.abs((sRect.left + sRect.width / 2) - (bRect.left + bRect.width / 2)) <= 1.5, theme + ': spinner horizontally centered inside stop button')
        check(Math.abs((sRect.top + sRect.height / 2) - (bRect.top + bRect.height / 2)) <= 1.5, theme + ': spinner vertically centered inside stop button')
        check(stateEl.classList.contains('stopping') && stateEl.textContent === '● 正在停止…', theme + ': header switches to Stopping…')
        check($('.pg-feed').textContent.includes('正在停止…'), theme + ': live feed indicator switches to Stopping…')
        check($('.pg-feed').querySelectorAll('.spin').length === 1, theme + ': feed preserves single-spinner invariant')
        const stopBorder = getComputedStyle(btn).borderColor
        check(stopBorder && stopBorder !== 'rgba(0, 0, 0, 0)', theme + ': stopping button border visible in ' + theme)

        // 2. Duplicate click during grace window is ignored
        await composer.stop(app)
        check(stopRequests.length === 1, theme + ': duplicate stop inside grace window ignored')

        // 3. Past FORCE_STOP_MS (3s) -> escalates to clickable .is-force button
        app.stopping.c1.since = Date.now() - (composer.FORCE_STOP_MS + 250)
        app.drawChat()
        await nextFrame()
        check(btn.classList.contains('is-force') && !btn.classList.contains('is-stopping') && !btn.disabled, theme + ': escalates to clickable Force stop')
        check(btn.dataset.tip === '强制停止', theme + ': tooltip updates to Force stop')
        const forceColor = getComputedStyle(btn).color
        const forceBg = getComputedStyle(btn).backgroundColor
        check(forceColor && forceBg && forceBg !== 'rgba(0, 0, 0, 0)', theme + ': force stop has visible danger styling in ' + theme)

        // 4. Clicking Force stop sends force: true and returns to stopping spinner
        btn.click()
        await nextFrame()
        check(stopRequests.length === 2 && stopRequests[1].force === true, theme + ': force click sends force=true')
        check(btn.classList.contains('is-stopping') && btn.disabled, theme + ': post-force enters disabled stopping spinner')

        // 5. Turn settles (busy=false) -> stop button hides and header clears
        isBusy = false
        app.setStopping('c1', false)
        app.drawChat()
        await nextFrame()
        check(btn.hidden === true, theme + ': stop button hides once idle')
        check(stateEl.textContent === '', theme + ': header clears once idle')

        // With no configured model, the wizard and composer take turns offering setup.
        const pick = $('.pg-compose [data-act="model-pick"]')
        await onboarding.start(app)
        const later = $('[data-later]')
        check(visible(later) && !visible(pick), theme + ': only the wizard prompts for a model')
        later.click()
        check(!visible(later) && visible(pick), theme + ': deferring setup restores the model picker')
        check($('.pg-compose .send').disabled, theme + ': Send remains disabled without a model')
    }

    await verifyTheme('light')
    await verifyTheme('dark')

    $('#result').textContent = 'PASS'
} catch (err) {
    $('#result').textContent = 'FAIL: ' + (err && err.stack ? err.stack : String(err))
}
</script>`

const mime = (p) => (p.endsWith('.js') ? 'text/javascript; charset=utf-8'
    : p.endsWith('.css') ? 'text/css; charset=utf-8'
        : p.endsWith('.svg') ? 'image/svg+xml'
            : p.endsWith('.ttf') ? 'font/ttf'
                : 'application/octet-stream')

function runChrome(args) {
    return new Promise((resolve, reject) => {
        const child = spawn(chrome, args, { stdio: ['ignore', 'pipe', 'pipe'] })
        let out = '', err = ''
        child.stdout.on('data', (c) => { out += c })
        child.stderr.on('data', (c) => { err += c })
        child.on('error', reject)
        child.on('close', (code) => resolve({ code, out, err }))
    })
}

test('stopButtonState transitions cleanly across hidden, ready, stopping, and force', async () => {
    if (typeof globalThis.location === 'undefined') {
        globalThis.location = { href: 'http://127.0.0.1/', search: '', pathname: '/' }
    }
    if (typeof globalThis.localStorage === 'undefined') {
        const store = new Map()
        globalThis.localStorage = {
            getItem: (k) => (store.has(k) ? store.get(k) : null),
            setItem: (k, v) => { store.set(k, String(v)) },
            removeItem: (k) => { store.delete(k) },
        }
    }
    const composer = await import('../packages/app/ui/static/js/composer.js')
    const base = { chat: 'c1', stopping: {}, life: { stopping: [] }, busy: () => false, isStopping: () => false }
    assert.deepEqual(composer.stopButtonState(base, 1000), { phase: 'hidden' })

    const running = { ...base, busy: () => true }
    assert.deepEqual(composer.stopButtonState(running, 1000), { phase: 'ready' })

    const stopping = {
        ...running,
        stopping: { c1: { since: 1000, forced: false } },
        isStopping: () => true,
    }
    assert.equal(composer.stopButtonState(stopping, 2500).phase, 'stopping')
    assert.equal(composer.stopButtonState(stopping, 1000 + composer.FORCE_STOP_MS).phase, 'force')

    const forced = {
        ...running,
        stopping: { c1: { since: 1000, forced: true } },
        isStopping: () => true,
    }
    assert.equal(composer.stopButtonState(forced, 99999).phase, 'stopping')
})

test('reconcilePending drops pending message when job settles via interrupted before user record', async () => {
    const chat = await import('../packages/app/ui/static/js/chat.js')
    const pending = [{ event: 'user', optimistic: true, clientId: 'cid-1', jobId: 'job-1', text: 'hi' }]
    const left = chat.reconcilePending(pending, [{ seq: 2, event: 'interrupted', job: 'job-1', reason: 'the owner stopped it' }], { queued: [] })
    assert.deepEqual(left, [])
})

test('real Chromium verifies Stop, Force stop and model setup in light and dark themes', { skip: !chrome }, async () => {
    const server = createServer(async (req, res) => {
        const url = new URL(req.url || '/', 'http://127.0.0.1')
        if (url.pathname === '/fixture.html') {
            res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' })
            res.end(fixture)
            return
        }
        try {
            const rel = url.pathname.replace(/^\/+/, '')
            const data = await readFile(new URL(rel, staticRoot))
            res.writeHead(200, { 'Content-Type': mime(rel) })
            res.end(data)
        } catch {
            res.writeHead(404)
            res.end('not found')
        }
    })
    await new Promise((r) => server.listen(0, '127.0.0.1', r))
    const { port } = server.address()
    const profile = await mkdtemp(join(tmpdir(), 'harness-stop-chrome-'))
    try {
        const res = await runChrome([
            '--headless=new', '--disable-gpu', '--no-first-run', '--disable-extensions',
            `--user-data-dir=${profile}`,
            '--window-size=1280,800',
            '--virtual-time-budget=6000',
            '--dump-dom',
            ...chromeFlags,
            `http://127.0.0.1:${port}/fixture.html`,
        ])
        assert.equal(res.code, 0, `chrome exited ${res.code}: ${res.err}`)
        const m = res.out.match(/<output id="result">([\s\S]*?)<\/output>/)
        assert.ok(m, `missing #result in DOM output: ${res.out.slice(0, 600)}`)
        assert.equal(m[1].trim(), 'PASS', m[1])
    } finally {
        server.close()
        await rm(profile, { recursive: true, force: true }).catch(() => {})
    }
})
