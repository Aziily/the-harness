import assert from 'node:assert/strict'
import test from 'node:test'

// Minimal DOM, localStorage, and controllable fetch harness for composer.js draft tests.
class MockStorage {
    constructor() { this.map = new Map() }
    getItem(k) { return this.map.has(k) ? this.map.get(k) : null }
    setItem(k, v) { this.map.set(String(k), String(v)) }
    removeItem(k) { this.map.delete(String(k)) }
    clear() { this.map.clear() }
}

class MockElement {
    constructor(tagName) {
        this.tagName = tagName.toUpperCase()
        this.className = ''
        this.hidden = false
        this.disabled = false
        this.value = ''
        this.innerHTML = ''
        this.scrollHeight = 24
        this.selectionStart = 0
        this.selectionEnd = 0
        this.style = {}
        this.attrs = new Map()
        this.dataset = {}
        this.children = []
        this.parentElement = null
        this.listeners = new Map()
        this.focused = false
        this._classes = new Set()
        this.classList = {
            add: (...names) => { for (const n of names) this._classes.add(n) },
            remove: (...names) => { for (const n of names) this._classes.delete(n) },
            contains: (n) => this._classes.has(n),
            toggle: (n, on) => on ? this._classes.add(n) : this._classes.delete(n),
        }
    }
    setAttribute(k, v) { this.attrs.set(k, String(v)) }
    getAttribute(k) { return this.attrs.has(k) ? this.attrs.get(k) : null }
    addEventListener(type, fn) {
        if (!this.listeners.has(type)) this.listeners.set(type, [])
        this.listeners.get(type).push(fn)
    }
    dispatch(type, event = {}) {
        for (const fn of this.listeners.get(type) || []) fn(event)
    }
    setSelectionRange(start, end) { this.selectionStart = start; this.selectionEnd = end }
    focus() { this.focused = true; globalThis.document.activeElement = this }
    append(...nodes) {
        for (const n of nodes) {
            n.parentElement = this
            this.children.push(n)
        }
    }
    remove() {
        if (!this.parentElement) return
        const i = this.parentElement.children.indexOf(this)
        if (i >= 0) this.parentElement.children.splice(i, 1)
        this.parentElement = null
    }
    querySelector(sel) {
        if (sel === 'input[type=file]') return fileInput
        return null
    }
    querySelectorAll() { return [] }
}

const textarea = new MockElement('textarea')
const form = new MockElement('form')
const fileInput = new MockElement('input')
const acBox = new MockElement('div')
const attsBox = new MockElement('div')
const chatArea = new MockElement('section')
const queueBox = new MockElement('div')
const buttons = new Map(['.pg-compose .send', '.pg-compose .stop', '.pick.model', '.pick.effort', '.pick.where']
    .map((sel) => [sel, new MockElement('button')]))
const body = new MockElement('body')
const storage = new MockStorage()

function toastsBox() {
    return body.children.find((c) => c.className === 'toasts') || null
}

globalThis.location = { search: '' }
globalThis.localStorage = storage
const windowListeners = new Map()
globalThis.window = {
    addEventListener(type, fn) {
        if (!windowListeners.has(type)) windowListeners.set(type, [])
        windowListeners.get(type).push(fn)
    },
    dispatch(type, event = {}) {
        for (const fn of windowListeners.get(type) || []) fn(event)
    },
}
globalThis.document = {
    activeElement: null,
    body,
    createElement(tag) { return new MockElement(tag) },
    querySelector(sel) {
        if (buttons.has(sel)) return buttons.get(sel)
        if (sel === '.pg-compose textarea') return textarea
        if (sel === '.pg-compose') return form
        if (sel === '.pg-ac') return acBox
        if (sel === '.pg-atts') return attsBox
        if (sel === '.pg-chatarea') return chatArea
        if (sel === '.pg-queue') return queueBox
        if (sel === '.toasts') return toastsBox()
        return null
    },
    querySelectorAll(sel) {
        if (sel === '.toast.has-act') {
            const box = toastsBox()
            return box ? box.children.filter((c) => c.className.includes('has-act')) : []
        }
        return []
    },
}

// Keep UI toast timers from delaying test process exit.
const realSetTimeout = globalThis.setTimeout
globalThis.setTimeout = (...args) => {
    const timer = realSetTimeout(...args)
    if (timer && typeof timer.unref === 'function') timer.unref()
    return timer
}

let nextBlobId = 0
const revokedBlobs = []
URL.createObjectURL = () => `blob:test-${++nextBlobId}`
URL.revokeObjectURL = (u) => { revokedBlobs.push(u) }
globalThis.FileReader = class MockFileReader {
    readAsDataURL(file) {
        queueMicrotask(() => {
            this.result = `data:${(file && file.type) || 'application/octet-stream'};base64,aGVsbG8=`
            if (this.onload) this.onload()
        })
    }
}

// Controllable /api/agent/* request queues.
const pendingSays = []
const attachCalls = []
const deletedChats = []
let nextCreatedChatId = 0
let attachHandler = null
let modelStatus = null
globalThis.fetch = (url, opts = {}) => {
    const u = String(url)
    if (modelStatus && u.startsWith('/api/app')) {
        const data = u === '/api/app' ? { llm: modelStatus.llm } : u === '/api/app/models' ? { models: modelStatus.models } : {}
        return Promise.resolve({ ok: true, json: async () => data })
    }
    if (u.startsWith('/api/agent/commands')) {
        return Promise.resolve({
            ok: true,
            status: 200,
            statusText: 'OK',
            json: async () => ({ commands: [] }),
            text: async () => JSON.stringify({ commands: [] }),
        })
    }
    if (u === '/api/agent/new_chat') {
        const chatId = `chat-created-${++nextCreatedChatId}`
        return Promise.resolve({
            ok: true,
            status: 200,
            statusText: 'OK',
            text: async () => JSON.stringify({ chat: chatId }),
        })
    }
    if (u === '/api/agent/chats') {
        const payload = JSON.parse(opts.body || '{}')
        if (payload.action === 'delete') deletedChats.push(payload.chat)
        return Promise.resolve({
            ok: true,
            status: 200,
            statusText: 'OK',
            text: async () => JSON.stringify({ chats: [] }),
        })
    }
    if (u === '/api/agent/attach') {
        const payload = JSON.parse(opts.body || '{}')
        attachCalls.push(payload)
        if (attachHandler) return attachHandler(payload)
        const id = `att-${attachCalls.length}`
        return Promise.resolve({
            ok: true,
            status: 200,
            statusText: 'OK',
            text: async () => JSON.stringify({ id, name: payload.name, mime: payload.type, url: `/api/app/attachments/${id}?chat=${payload.chat}` }),
        })
    }
    if (u === '/api/agent/say') {
        const payload = JSON.parse(opts.body || '{}')
        let resolveReq, rejectReq
        const promise = new Promise((res, rej) => { resolveReq = res; rejectReq = rej })
        const entry = {
            payload,
            succeed(data = { queued: 'q1', chat: payload.chat }) {
                resolveReq({
                    ok: true,
                    status: 200,
                    statusText: 'OK',
                    text: async () => JSON.stringify(data),
                })
            },
            fail(error = 'send failed', status = 500) {
                resolveReq({
                    ok: false,
                    status,
                    statusText: 'Error',
                    text: async () => JSON.stringify({ error }),
                })
            },
            networkError(message = 'offline') {
                rejectReq(new Error(message))
            },
        }
        pendingSays.push(entry)
        return promise
    }
    throw new Error(`unexpected fetch: ${u}`)
}

const composer = await import('../packages/app/ui/static/js/composer.js')

function readStoredDrafts() {
    const raw = storage.getItem('harness.app.draft')
    return raw ? JSON.parse(raw) : {}
}

function makeApp({ identity = 'id1', chat = 'chat-a' } = {}) {
    const app = {
        identity: { id: identity, name: identity },
        chat,
        view: 'chat',
        life: { places: [] },
        records: {},
        queue: {},
        kicks: 0,
        row() { return { chat: this.chat, kind: this.chat === 'main' ? 'main' : 'new' } },
        kick() { this.kicks += 1 },
    }
    return app
}

function switchChat(app, nextChat) {
    composer.leave(app)
    app.chat = nextChat
    composer.show(app)
}

function switchIdentity(app, nextIdentity, nextChat = 'main') {
    composer.leave(app)
    app.identity = { id: nextIdentity, name: nextIdentity }
    app.chat = nextChat
    composer.show(app)
}

function resetHarness() {
    pendingSays.length = 0
    attachCalls.length = 0
    deletedChats.length = 0
    revokedBlobs.length = 0
    attachHandler = null
    storage.clear()
    textarea.value = ''
    textarea.disabled = false
    textarea.listeners.clear()
    form.listeners.clear()
    fileInput.listeners.clear()
    chatArea.listeners.clear()
    chatArea._classes.clear()
    windowListeners.clear()
    body.children = []
}

test('restores original draft to originating chat when send fails after switching chats', async () => {
    resetHarness()
    const app = makeApp({ identity: 'id1', chat: 'chat-a' })
    composer.show(app)

    textarea.value = 'unsent message for chat A'
    const sendPromise = composer.send(app)
    assert.equal(pendingSays.length, 1)
    assert.deepEqual(pendingSays[0].payload, { identity: 'id1', chat: 'chat-a', text: 'unsent message for chat A' })
    assert.equal(textarea.value, '')

    // Switch to chat B while chat A send is still in flight and type in chat B.
    switchChat(app, 'chat-b')
    textarea.value = 'draft in chat B'

    // Chat A send fails while user is viewing chat B.
    pendingSays[0].fail('host error')
    await sendPromise

    // Chat B's live composer must stay intact; chat A's draft must be restored in storage.
    assert.equal(textarea.value, 'draft in chat B')
    assert.equal(readStoredDrafts()['id1/chat-a'], 'unsent message for chat A')

    // Returning to chat A surfaces the restored original draft and keeps chat B's draft.
    switchChat(app, 'chat-a')
    assert.equal(textarea.value, 'unsent message for chat A')
    switchChat(app, 'chat-b')
    assert.equal(textarea.value, 'draft in chat B')
})

test('preserves a newer draft written in the originating chat after switching away when send fails', async () => {
    resetHarness()
    const app = makeApp({ identity: 'id1', chat: 'chat-a' })
    composer.show(app)

    textarea.value = 'first attempt'
    const sendPromise = composer.send(app)
    assert.equal(pendingSays.length, 1)

    // Switch away, return to chat A, write a newer draft, and switch away again before failure.
    switchChat(app, 'chat-b')
    switchChat(app, 'chat-a')
    assert.equal(textarea.value, '')
    textarea.value = 'newer draft in A'
    switchChat(app, 'chat-b')
    textarea.value = 'unrelated draft in B'
    assert.equal(readStoredDrafts()['id1/chat-a'], 'newer draft in A')

    pendingSays[0].networkError('connection dropped')
    await sendPromise

    // Chat B is untouched; chat A keeps both the failed message and the newer draft.
    assert.equal(textarea.value, 'unrelated draft in B')
    assert.equal(readStoredDrafts()['id1/chat-a'], 'first attempt\nnewer draft in A')

    switchChat(app, 'chat-a')
    assert.equal(textarea.value, 'first attempt\nnewer draft in A')
})

test('preserves a newer draft typed in place on both send failure and send success', async () => {
    resetHarness()
    const app = makeApp({ identity: 'id1', chat: 'chat-a' })
    composer.show(app)

    // 1. Failure while staying in chat A with a newer draft typed.
    textarea.value = 'failed original'
    const failSend = composer.send(app)
    assert.equal(pendingSays.length, 1)
    textarea.value = 'typed while sending'
    pendingSays[0].fail('timeout')
    await failSend

    assert.equal(textarea.value, 'failed original\ntyped while sending')
    assert.equal(readStoredDrafts()['id1/chat-a'], 'failed original\ntyped while sending')

    // 2. Success while staying in chat A with a newer draft already persisted.
    textarea.value = 'will succeed'
    const okSend = composer.send(app)
    assert.equal(pendingSays.length, 2)
    textarea.value = 'follow-up draft'
    // Simulate leave/show or debounced save having stored the newer draft before response arrives.
    switchChat(app, 'chat-b')
    switchChat(app, 'chat-a')
    assert.equal(textarea.value, 'follow-up draft')
    assert.equal(readStoredDrafts()['id1/chat-a'], 'follow-up draft')

    pendingSays[1].succeed()
    await okSend

    assert.equal(textarea.value, 'follow-up draft')
    assert.equal(readStoredDrafts()['id1/chat-a'], 'follow-up draft')
})

test('respects identity as well as chat when both identities use the same chat id', async () => {
    resetHarness()
    const app = makeApp({ identity: 'alice', chat: 'main' })
    composer.show(app)

    // Failure case: alice/main fails while bob/main is open.
    textarea.value = 'alice unsent message'
    const failSend = composer.send(app)
    assert.equal(pendingSays.length, 1)
    assert.equal(pendingSays[0].payload.identity, 'alice')
    assert.equal(pendingSays[0].payload.chat, 'main')

    switchIdentity(app, 'bob', 'main')
    textarea.value = 'bob active draft'

    pendingSays[0].fail('boom')
    await failSend

    assert.equal(textarea.value, 'bob active draft')
    assert.equal(readStoredDrafts()['alice/main'], 'alice unsent message')

    // Success case: alice/main succeeds while bob/main has a saved draft; must not wipe bob/main.
    switchIdentity(app, 'alice', 'main')
    assert.equal(textarea.value, 'alice unsent message')
    const okSend = composer.send(app)
    assert.equal(pendingSays.length, 2)

    switchIdentity(app, 'bob', 'main')
    assert.equal(textarea.value, 'bob active draft')
    assert.equal(readStoredDrafts()['bob/main'], 'bob active draft')

    pendingSays[1].succeed()
    await okSend

    assert.equal(textarea.value, 'bob active draft')
    assert.equal(readStoredDrafts()['bob/main'], 'bob active draft')
    assert.equal(readStoredDrafts()['alice/main'], undefined)
})

test('restores draft to storage when leaving chat view without switching chat id', async () => {
    resetHarness()
    const app = makeApp({ identity: 'id1', chat: 'chat-a' })
    composer.show(app)

    textarea.value = 'sent before opening calendar'
    const sendPromise = composer.send(app)
    assert.equal(pendingSays.length, 1)

    // Simulate navigating to calendar/settings (leave called, app.chat still chat-a).
    composer.leave(app)
    app.view = 'calendar'

    pendingSays[0].fail('host down')
    await sendPromise

    assert.equal(readStoredDrafts()['id1/chat-a'], 'sent before opening calendar')

    // Returning to chat view reloads the restored draft.
    app.view = 'chat'
    composer.show(app)
    assert.equal(textarea.value, 'sent before opening calendar')
})

test('allows independent in-flight sends across different chats and restores only failed ones', async () => {
    resetHarness()
    const app = makeApp({ identity: 'id1', chat: 'chat-a' })
    composer.show(app)

    textarea.value = 'message A'
    const sendA = composer.send(app)
    assert.equal(pendingSays.length, 1)

    switchChat(app, 'chat-b')
    textarea.value = 'message B'
    const sendB = composer.send(app)
    assert.equal(pendingSays.length, 2)

    // Fail A while on B, succeed B.
    pendingSays[0].fail('A failed')
    await sendA
    assert.equal(textarea.value, '')
    assert.equal(readStoredDrafts()['id1/chat-a'], 'message A')

    pendingSays[1].succeed()
    await sendB
    assert.equal(textarea.value, '')
    assert.equal(readStoredDrafts()['id1/chat-b'], undefined)

    switchChat(app, 'chat-a')
    assert.equal(textarea.value, 'message A')
})

test('programmatic send(app, given) does not overwrite or clear an existing typed draft', async () => {
    resetHarness()
    const app = makeApp({ identity: 'id1', chat: 'chat-a' })
    composer.show(app)

    textarea.value = 'my typed draft'
    switchChat(app, 'chat-b')
    switchChat(app, 'chat-a')
    assert.equal(readStoredDrafts()['id1/chat-a'], 'my typed draft')

    const failGiven = composer.send(app, 'Continue')
    assert.equal(pendingSays.length, 1)
    pendingSays[0].fail('error')
    await failGiven
    assert.equal(textarea.value, 'my typed draft')
    assert.equal(readStoredDrafts()['id1/chat-a'], 'my typed draft')

    const okGiven = composer.send(app, 'Continue')
    assert.equal(pendingSays.length, 2)
    pendingSays[1].succeed()
    await okGiven
    assert.equal(textarea.value, 'my typed draft')
    assert.equal(readStoredDrafts()['id1/chat-a'], 'my typed draft')
})

test('draft chat send with image attachment preserves previewUrl, updates adopted pending files, sends client_id, and defers blob revoke to handoff', async () => {
    resetHarness()
    const DRAFT = '__draft__'
    const app = makeApp({ identity: 'id1', chat: DRAFT })
    app.DRAFT_CHAT = DRAFT
    app.isDraft = (c = app.chat) => c === DRAFT
    app.draft = {}
    app.pending = {}
    app.addPending = (c, entry) => { app.pending[c] = [...(app.pending[c] || []), entry] }
    app.dropPending = (c, cid) => { app.pending[c] = (app.pending[c] || []).filter((p) => p.clientId !== cid) }
    const adoptedCalls = []
    app.adoptDraft = (realChat, draftSpec, opts = {}) => {
        adoptedCalls.push({ realChat, opts })
        const moved = (app.pending[DRAFT] || [])
            .filter((p) => p.clientId === opts.clientId)
            .map((p) => (Array.isArray(opts.files) ? { ...p, files: opts.files } : p))
        delete app.pending[DRAFT]
        app.pending[realChat] = moved
        app.chat = realChat
    }
    composer.mount(app)
    composer.show(app)

    // Paste an image into the draft chat (Windows may provide empty file.type for .png)
    let prevented = false
    textarea.dispatch('paste', {
        clipboardData: { files: [{ name: 'image.png', size: 24332, type: '' }] },
        preventDefault() { prevented = true },
    })
    assert.equal(prevented, true)
    assert.equal(attachCalls.length, 0, 'draft attachment stays local until first send')

    textarea.value = '为啥卡住了'
    const sendPromise = composer.send(app)
    // Immediately after send starts: optimistic bubble already has previewUrl so it renders in the image slot
    assert.equal(app.pending[DRAFT].length, 1)
    const initialPending = app.pending[DRAFT][0]
    assert.ok(initialPending.clientId)
    assert.equal(initialPending.files.length, 1)
    assert.match(initialPending.files[0].previewUrl, /^blob:test-/)

    // Wait for newChat + uploadFileToChat + adoptDraft + say request
    for (let i = 0; i < 20 && pendingSays.length === 0; i++) await new Promise((r) => realSetTimeout(r, 1))
    assert.equal(attachCalls.length, 1)
    assert.equal(adoptedCalls.length, 1)
    const realChat = adoptedCalls[0].realChat
    assert.equal(app.pending[DRAFT], undefined)
    assert.equal(app.pending[realChat].length, 1)
    const adoptedFile = app.pending[realChat][0].files[0]
    assert.equal(adoptedFile.id, 'att-1', 'adopted pending file must receive uploaded server id')
    assert.match(adoptedFile.url, /\/api\/app\/attachments\/att-1/)
    assert.equal(adoptedFile.previewUrl, initialPending.files[0].previewUrl, 'previewUrl stays attached for handoff')

    // /api/agent/say carries both uploaded file id and end-to-end client_id
    assert.equal(pendingSays.length, 1)
    assert.deepStrictEqual(pendingSays[0].payload.files, ['att-1'])
    assert.equal(pendingSays[0].payload.client_id, initialPending.clientId)

    pendingSays[0].succeed({ queued: 'q-draft', chat: realChat })
    await sendPromise
    assert.equal(revokedBlobs.length, 0, 'blob preview must not be revoked prematurely before server image handoff completes')
})

test('draft chat partial multi-attachment upload failure deletes temp chat and resets uploaded ids for clean retry', async () => {
    resetHarness()
    const DRAFT = '__draft__'
    const app = makeApp({ identity: 'id2', chat: DRAFT })
    app.DRAFT_CHAT = DRAFT
    app.isDraft = (c = app.chat) => c === DRAFT
    app.draft = {}
    app.pending = {}
    app.addPending = (c, entry) => { app.pending[c] = [...(app.pending[c] || []), entry] }
    app.dropPending = (c, cid) => { app.pending[c] = (app.pending[c] || []).filter((p) => p.clientId !== cid) }
    app.adoptDraft = (realChat, _spec, opts = {}) => {
        delete app.pending[DRAFT]
        app.chat = realChat
    }
    composer.mount(app)
    composer.show(app)

    // Attach two images via paste on draft chat
    textarea.dispatch('paste', {
        clipboardData: { files: [{ name: 'a.png', size: 100, type: 'image/png' }, { name: 'b.png', size: 200, type: 'image/png' }] },
        preventDefault() {},
    })
    // First upload succeeds, second upload fails
    let attempt = 0
    attachHandler = (payload) => {
        attempt += 1
        if (attempt === 2) {
            return Promise.resolve({ ok: false, status: 500, statusText: 'Err', text: async () => JSON.stringify({ error: 'disk full' }) })
        }
        const id = `att-retry-${attempt}`
        return Promise.resolve({ ok: true, status: 200, statusText: 'OK', text: async () => JSON.stringify({ id, name: payload.name, mime: payload.type, url: `/api/app/attachments/${id}` }) })
    }

    textarea.value = 'two images'
    await composer.send(app)
    assert.equal(deletedChats.length, 1, 'temp chat deleted on partial upload failure')
    assert.equal(app.pending[DRAFT].length, 0, 'optimistic bubble dropped on upload failure')
    assert.equal(pendingSays.length, 0)
    assert.equal(textarea.value, 'two images')

    // Retrying now must re-upload BOTH files to the newly created chat (not reuse stale id from deleted chat)
    const beforeRetryCount = attachCalls.length
    const retrySend = composer.send(app)
    for (let i = 0; i < 20 && pendingSays.length === 0; i++) await new Promise((r) => realSetTimeout(r, 1))
    assert.equal(attachCalls.length - beforeRetryCount, 2, 'both files must be re-uploaded to the new chat')
    assert.equal(pendingSays.length, 1)
    assert.deepStrictEqual(pendingSays[0].payload.files, ['att-retry-3', 'att-retry-4'])
    pendingSays[0].succeed()
    await retrySend
})

test('dropping files onto the chat area attaches them and drops outside the chat area do not navigate', async () => {
    resetHarness()
    const app = makeApp({ identity: 'id1', chat: 'chat-drop' })
    composer.mount(app)
    composer.show(app)

    const makeDragEvent = (type, files = [], types = ['Files']) => {
        const ev = {
            type,
            defaultPrevented: false,
            dataTransfer: { types, files, dropEffect: '' },
            preventDefault() { this.defaultPrevented = true },
        }
        return ev
    }

    // Dragging a non-file selection does not show drop overlay or prevent default.
    const textEnter = makeDragEvent('dragenter', [], ['text/plain'])
    chatArea.dispatch('dragenter', textEnter)
    assert.equal(textEnter.defaultPrevented, false)
    assert.equal(chatArea.classList.contains('dropping'), false)

    // Dragging a file into chatArea highlights drop overlay and sets copy dropEffect.
    const file = { name: 'notes.txt', size: 12, type: 'text/plain' }
    const enterEv = makeDragEvent('dragenter', [file])
    chatArea.dispatch('dragenter', enterEv)
    assert.equal(enterEv.defaultPrevented, true)
    assert.equal(chatArea.classList.contains('dropping'), true)

    const overEv = makeDragEvent('dragover', [file])
    chatArea.dispatch('dragover', overEv)
    assert.equal(overEv.defaultPrevented, true)
    assert.equal(overEv.dataTransfer.dropEffect, 'copy')

    // Dropping attaches the file and clears the overlay.
    const dropEv = makeDragEvent('drop', [file])
    chatArea.dispatch('drop', dropEv)
    assert.equal(dropEv.defaultPrevented, true)
    assert.equal(chatArea.classList.contains('dropping'), false)
    for (let i = 0; i < 20 && attachCalls.length === 0; i++) await new Promise((r) => realSetTimeout(r, 1))
    assert.equal(attachCalls.length, 1)
    assert.equal(attachCalls[0].name, 'notes.txt')

    // Dragging/dropping a file outside chatArea is prevented at window level so WebView does not navigate.
    const outsideOver = makeDragEvent('dragover', [file])
    globalThis.window.dispatch('dragover', outsideOver)
    assert.equal(outsideOver.defaultPrevented, true)
    assert.equal(outsideOver.dataTransfer.dropEffect, 'none')

    const outsideDrop = makeDragEvent('drop', [file])
    globalThis.window.dispatch('drop', outsideDrop)
    assert.equal(outsideDrop.defaultPrevented, true)
})

test('Send follows model availability, draft edits, attachments and read-only chats without disabling Stop', async () => {
    resetHarness()
    const app = makeApp({ chat: 'chat-send' })
    const send = buttons.get('.pg-compose .send'), stop = buttons.get('.pg-compose .stop')
    const model = { id: 'local', model: 'local-model', provider: 'ollama', efforts: ['low'] }
    app.busy = () => true
    composer.mount(app)
    composer.show(app)
    modelStatus = { llm: { ready: false, model: 'unconfigured' }, models: [] }
    await composer.loadSources()
    composer.draw(app)
    assert.equal(send.disabled, true)
    assert.equal(stop.hidden, false)
    assert.equal(stop.disabled, false)
    textarea.value = 'save this draft'
    textarea.dispatch('input')
    assert.equal(send.disabled, true)
    textarea.dispatch('keydown', { key: 'Enter', preventDefault() {} })
    assert.equal(pendingSays.length, 0)
    assert.equal(textarea.value, 'save this draft')
    let opened
    app.openSettings = (page) => { opened = page }
    composer.loadText('/settings')
    await composer.send(app)
    assert.equal(opened, 'general', 'local slash actions work without a model')

    // A chat or identity can have a working model with no global default.
    modelStatus.models = [model]
    await composer.loadSources()
    app.row = () => ({ kind: 'new', model: model.id })
    composer.draw(app)
    assert.equal(send.disabled, true)
    composer.insertText('follow-up')
    assert.equal(send.disabled, false)
    const sent = composer.send(app)
    assert.equal(send.disabled, true)
    pendingSays[0].succeed()
    await sent
    app.row = () => ({ kind: 'new' })
    app.identity.model = model.id
    composer.draw(app)
    composer.loadText('   ')
    assert.equal(send.disabled, true)
    app.isDraft = () => true
    fileInput.files = [{ name: 'notes.txt', type: 'text/plain', size: 12 }]
    fileInput.dispatch('change')
    assert.equal(send.disabled, false, 'a local draft attachment can be sent alone')
    composer.attachRemove(app, 0)
    assert.equal(send.disabled, true)
    textarea.value = 'message'
    textarea.dispatch('input')
    assert.equal(send.disabled, false)
    app.identity.model = ''
    modelStatus.llm = { ...model, ready: false }
    await composer.loadSources()
    composer.draw(app)
    assert.equal(send.disabled, true, 'a listed default can still be unavailable')
    modelStatus.llm.ready = true
    await composer.loadSources()
    composer.draw(app)
    assert.equal(send.disabled, false, 'a ready default enables the current draft')
    app.row = () => ({ kind: 'earlier' })
    composer.draw(app)
    assert.equal(send.disabled, true)
})
