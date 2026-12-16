import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { dirname, join } from 'node:path'

globalThis.location = { search: '' }
const { renderAvatarHtml, resolveGhostColors } = await import('./avatars.js')

const __dirname = dirname(fileURLToPath(import.meta.url))

const { groupReactions, keepNewerReactions, toggleReaction } = await import('./commons.js')
describe('Commons reaction state', () => {
    const row = { sender: 'owner', reaction: 'ok', name: 'Name', time: 1 }
    const msg = { id: 'm1', reaction_rev: 0, reactions: [] }
    function timeline() {
        let current = { room: { id: 'room' }, messages: [msg] }
        const read = () => current.messages[0]
        const snapshot = (rev, reactions) => async () => {
            const next = { room: current.room, messages: [{ ...msg, reaction_rev: rev, reactions }] }
            current = keepNewerReactions(next, current)
        }
        return { read, snapshot }
    }
    it('counts identities, preserves ties and keeps the owner selected', () => {
        const taps = Array(566).fill(row)
        taps.push({ ...row, name: 'New' }, { ...row, time: null }, { ...row, sender: 'b', name: 'New' })
        assert.deepEqual(groupReactions(taps), [{ reaction: 'ok', count: 2, mine: true, senders: ['New', 'New'] }])
    })
    it('serializes a rapid second click into a versioned removal even while refreshing', async () => {
        const calls = []
        let release
        const loading = new Promise(resolve => { release = resolve })
        const send = async (op, body) => {
            assert.equal(op, 'react')
            calls.push(body)
            return { ok: true, data: { reaction: { active: body.active, reaction_rev: calls.length } } }
        }
        const first = toggleReaction('room', msg, 'ok', send, () => loading)
        await Promise.resolve()
        await toggleReaction('room', msg, 'ok', send, () => loading)
        assert.equal(calls.length, 1)
        release()
        await first
        assert.deepEqual(calls.map(c => [c.active, c.expected_reaction_rev]), [[true, 0], [false, 1]])
    })
    it('lets independent tokens proceed and keeps both when the first reply arrives last', async () => {
        const { read, snapshot } = timeline()
        const both = [row, { ...row, reaction: 'yes' }]
        const calls = []
        let release
        const slow = new Promise(resolve => { release = resolve })
        const send = async (op, body) => {
            calls.push([body.reaction, body.expected_reaction_rev])
            if (body.reaction === 'ok') await slow
            return { ok: true, data: { reaction: { active: true, reaction_rev: body.reaction === 'ok' ? 1 : 2 } } }
        }
        const first = toggleReaction('room', read(), 'ok', send, snapshot(1, [row]))
        try {
            const second = toggleReaction('room', read(), 'yes', send, snapshot(2, both))
            assert.deepEqual(calls, [['ok', 0], ['yes', 0]])
            await second
            assert.deepEqual(read().reactions, both)
        } finally {
            release()
            await first
        }
        assert.equal(read().reaction_rev, 2)
        assert.deepEqual(read().reactions, both)
    })
    for (const token of ['ok', 'yes']) for (const reverse of [false, true]) {
        it(`keeps both voters and respects removals (peer=${token}, reverse=${reverse})`, async () => {
            const { read, snapshot } = timeline()
            const peer = { sender: 'b', name: 'Peer', reaction: token }
            const one = snapshot(1, [row])
            const both = snapshot(2, [row, peer])
            for (const deliver of reverse ? [both, one] : [one, both]) await deliver()
            assert.deepEqual(read().reactions, [row, peer])
            assert.equal(read().reaction_rev, 2)
            assert.deepEqual(groupReactions(read().reactions).flatMap(g => g.senders), ['Name', 'Peer'])

            const remaining = snapshot(3, [peer])
            await remaining()
            await both()
            assert.deepEqual(read().reactions, [peer])
            const empty = snapshot(4, [])
            await empty()
            await remaining()
            await both()
            assert.deepEqual(read().reactions, [])
            const calls = []
            const send = async (op, body) => {
                calls.push([op, body.active, body.expected_reaction_rev])
                return { ok: true, data: { reaction: { active: true, reaction_rev: 5 } } }
            }
            await toggleReaction('room', read(), 'ok', send, snapshot(5, [row]))
            assert.deepEqual(calls, [['react', true, 4]])
            await empty()
            assert.deepEqual(read().reactions, [row])
        })
    }
    it('localizes stale conflicts and reloads once without another write', async () => {
        const { setLanguage, language } = await import('./i18n.js')
        const saved = globalThis.document, lang = language()
        globalThis.document = { documentElement: {} }
        try {
            setLanguage('zh')
            let writes = 0, reads = 0
            const send = async () => { writes++; return { ok: false, code: 'stale_reaction', error: 'stale' } }
            const result = await toggleReaction('room', msg, 'ok', send, async () => { reads++ })
            assert.match(result, /表情/)
            assert.deepEqual([writes, reads], [1, 1])
        } finally {
            setLanguage(lang)
            globalThis.document = saved
        }
    })
    it('reads once on stale and never replays the old intent', async () => {
        let writes = 0, reads = 0
        const stale = async () => { writes++; return { ok: false, error: 'stale' } }
        assert.equal(await toggleReaction('room', msg, 'ok', stale, async () => { reads++ }), 'stale')
        assert.deepEqual([writes, reads], [1, 1])
        const room = { id: 'r' }
        const next = { room, messages: [{ ...msg, reaction_rev: 1, reactions: [row] }] }
        const newer = { room, messages: [{ ...msg, reaction_rev: 2 }] }
        assert.deepEqual(keepNewerReactions(next, newer), newer)
        assert.deepEqual(keepNewerReactions({ room: { id: 'other' }, messages: [msg] }, newer).messages, [msg])
    })
})

describe('Commons avatar identity resolution', () => {
    it('commons.js resolves sender identity from app.identities and passes { size: 24 }', () => {
        const src = readFileSync(join(__dirname, 'commons.js'), 'utf8')
        assert.match(src, /renderAvatarHtml\(resolveSenderIdentity\(app,\s*m\.sender,\s*m\.name\),\s*\{\s*size:\s*24\s*\}\)/)
        assert.ok(!src.includes('renderAvatarHtml({ id: m.sender, name: m.name }, 24)'))
        assert.match(src, /avatarKey/)
    })

    it('uses configured identity avatar_preset color and exact 24px size instead of default id hash', () => {
        const fableIdent = { id: 'fable', name: 'fable', avatar_preset: 'ghost-peach', has_avatar: false }
        const fallbackHtml = renderAvatarHtml({ id: 'fable', name: 'fable' }, { size: 24 })
        const configuredHtml = renderAvatarHtml(fableIdent, { size: 24 })

        const peachColor = resolveGhostColors('ghost-peach').body
        assert.ok(configuredHtml.includes(`fill="${peachColor}"`))
        assert.ok(configuredHtml.includes('width="24" height="24"'))
        assert.notEqual(configuredHtml, fallbackHtml)
    })
})

describe('Commons room history virtual seq handling', () => {
    it('chat.js renders synthesized negative-seq commons.message records alongside persisted records', async () => {
        const { deriveFeedModel } = await import('./chat.js')
        const records = [
            {
                seq: -2, event: 'event', kind: 'commons.message', place: 'commons', time: 100, commons_history: true,
                data: { room: 'lounge', id: 'm1', sender: 'neon', name: 'Neon', text: 'Earlier message 1' },
            },
            {
                seq: -1, event: 'event', kind: 'commons.message', place: 'commons', time: 110, commons_history: true,
                data: { room: 'lounge', id: 'm2', sender: 'fable', name: 'Fable', text: 'Earlier message 2' },
            },
            {
                seq: 1, event: 'event', kind: 'commons.message', place: 'commons', time: 120, own: true,
                data: { room: 'lounge', id: 'm3', sender: 'deepseek', name: 'deepseek', text: 'New agent reply' },
            },
        ]
        const model = deriveFeedModel(records, {})
        const joined = model.html.join('\n')
        const i1 = joined.indexOf('Earlier message 1')
        const i2 = joined.indexOf('Earlier message 2')
        const i3 = joined.indexOf('New agent reply')
        assert.ok(i1 >= 0 && i2 > i1 && i3 > i2, 'expected chronological rendering of synthesized and persisted messages')
    })

    it('app.js accepts synthesized seq<=0 rows on initial after=0 snapshot without advancing lastSeq below real max', () => {
        const src = readFileSync(join(__dirname, 'app.js'), 'utf8')
        assert.match(src, /if\s*\(lastSeq === 0 && !fromStream\)/)
        assert.match(src, /fresh\.reduce\(\(m,\s*r\)\s*=>\s*\(typeof r\.seq === 'number' && r\.seq > m \? r\.seq : m\),\s*0\)/)
    })
})

describe('Spaces UI unification and sidebar dedup contracts', () => {
    it('app.css places .cm-body in the unified rounded stage and uses only valid --ar-* tokens', () => {
        const css = readFileSync(join(__dirname, '..', 'app.css'), 'utf8')
        assert.match(css, /\.cu-body,\s*\.cm-body\s*\{/)
        for (const badToken of ['--ar-border', '--ar-card', '--ar-hover', '--ar-active', '--ar-err', '--ar-sans', '--head-h']) {
            assert.ok(!css.includes(badToken), `app.css must not reference undefined token ${badToken}`)
        }
    })

    it('sidebar.js hides duplicate place-commons rows when not actively opened', async () => {
        const { isHiddenPlaceShell } = await import('./sidebar.js')
        assert.equal(isHiddenPlaceShell({ kind: 'place', place: 'commons', chat: 'place-commons-room-lounge' }, { currentChat: 'main' }), true)
        assert.equal(isHiddenPlaceShell({ kind: 'place', place: 'commons', chat: 'place-commons' }, { currentChat: 'main' }), true)
        assert.equal(isHiddenPlaceShell({ kind: 'place', place: 'commons', chat: 'place-commons-room-lounge' }, { currentChat: 'place-commons-room-lounge' }), false)
    })

    it('commons.js supports @ mention trigger matching, candidate filtering, and inline highlighting outside code', async () => {
        const { matchMentionTrigger, mentionCandidates, highlightMentionsHtml } = await import('./commons.js')
        assert.deepEqual(matchMentionTrigger('你好 @de', 6), { start: 3, end: 6, query: 'de' })
        assert.deepEqual(matchMentionTrigger('@', 1), { start: 0, end: 1, query: '' })
        assert.equal(matchMentionTrigger('foo@bar.com', 11), null)

        const app = { identities: [{ id: 'opus', name: 'opus' }, { id: 'default', name: 'Neon' }] }
        const data = { members: [{ id: 'deepseek', name: 'deepseek', online: true, presence: 'reading' }, { id: 'owner', name: 'Owner', online: true }] }
        const allCands = mentionCandidates(app, data, '')
        assert.deepEqual(allCands.map((c) => c.id), ['all', 'deepseek', 'opus', 'default'])
        const filtered = mentionCandidates(app, data, 'de')
        assert.deepEqual(filtered.map((c) => c.id), ['deepseek'])

        const rendered = highlightMentionsHtml('<p>@deepseek 请看 <code>@ignored</code> 和 @all</p>')
        assert.ok(rendered.includes('<span class="cm-mention">@deepseek</span>'))
        assert.ok(rendered.includes('<span class="cm-mention">@all</span>'))
        assert.ok(rendered.includes('<code>@ignored</code>'))
    })
})

describe('Commons scroll persistence and Jump-to-latest state machine', () => {
    it('reuses shared .pg-latest floating button inside .cm-feed-wrap', () => {
        const js = readFileSync(join(__dirname, 'commons.js'), 'utf8')
        const css = readFileSync(join(__dirname, '..', 'app.css'), 'utf8')
        assert.match(js, /class="cm-feed-wrap"/)
        assert.match(js, /class="pg-latest cm-latest" data-act="commons-latest" hidden/)
        assert.match(js, /on\('commons-latest'/)
        assert.match(css, /\.cm-feed-wrap\s*\{[^}]*position:\s*relative/)
    })

    it('captureScrollState ignores hidden (display:none) feeds so view switches never clobber scroll state', async () => {
        const { createRoomScrollState, captureScrollState } = await import('./commons.js')
        const st = createRoomScrollState()
        st.follow = false
        st.scrollTop = 1420
        st.anchorId = 'm18'
        st.anchorRelTop = -14

        // display:none sets clientHeight=0 and scrollTop=0 in Chromium
        const hiddenFeed = { clientHeight: 0, scrollHeight: 0, scrollTop: 0, children: [] }
        const ok = captureScrollState(hiddenFeed, st)
        assert.equal(ok, false)
        assert.equal(st.follow, false)
        assert.equal(st.scrollTop, 1420)
        assert.equal(st.anchorId, 'm18')
    })

    it('captureScrollState tracks reading anchor when scrolled up and resets unseen near bottom', async () => {
        const { NEAR, createRoomScrollState, captureScrollState } = await import('./commons.js')
        const st = createRoomScrollState()
        const children = [
            { dataset: { mid: 'm1' }, getBoundingClientRect: () => ({ top: -180, bottom: -40 }) },
            { dataset: { mid: 'm2' }, getBoundingClientRect: () => ({ top: 86, bottom: 210 }) },
            { dataset: { mid: 'm3' }, getBoundingClientRect: () => ({ top: 224, bottom: 350 }) },
        ]
        const feed = {
            clientHeight: 500,
            scrollHeight: 2000,
            scrollTop: 900,
            children,
            getBoundingClientRect: () => ({ top: 100, bottom: 600 }),
        }
        assert.equal(captureScrollState(feed, st), true)
        assert.equal(st.follow, false)
        assert.equal(st.scrollTop, 900)
        assert.equal(st.anchorId, 'm2')
        assert.equal(st.anchorRelTop, -14)

        // Scrolling back within NEAR of the bottom resumes follow and clears unseen
        st.unseen = true
        feed.scrollTop = 2000 - 500 - (NEAR - 10)
        assert.equal(captureScrollState(feed, st), true)
        assert.equal(st.follow, true)
        assert.equal(st.unseen, false)
        assert.equal(st.anchorId, null)
    })

    it('applyScrollState restores anchor across sliding-window top trims and pins bottom when following', async () => {
        const { createRoomScrollState, applyScrollState } = await import('./commons.js')
        // 1. Anchored restore after top message trimmed (anchor shifted up by 120px)
        const st = createRoomScrollState()
        st.follow = false
        st.scrollTop = 900
        st.anchorId = 'm2'
        st.anchorRelTop = -14
        const feed = {
            clientHeight: 500,
            scrollHeight: 2000,
            scrollTop: 900,
            children: [
                { dataset: { mid: 'm2' }, getBoundingClientRect: () => ({ top: -34, bottom: 90 }) },
            ],
            getBoundingClientRect: () => ({ top: 100, bottom: 600 }),
        }
        assert.equal(applyScrollState(feed, st), true)
        assert.equal(feed.scrollTop, 780)

        // 2. Fallback to clamped scrollTop when anchor no longer exists
        const fallbackState = { ...createRoomScrollState(), follow: false, scrollTop: 900, anchorId: 'missing', anchorRelTop: 0 }
        const feedNoAnchor = { clientHeight: 500, scrollHeight: 1200, scrollTop: 0, children: [] }
        assert.equal(applyScrollState(feedNoAnchor, fallbackState), true)
        assert.equal(feedNoAnchor.scrollTop, 700)

        // 3. Follow mode always scrolls to latest edge
        const followState = createRoomScrollState()
        const feedFollow = { clientHeight: 500, scrollHeight: 2400, scrollTop: 0, children: [] }
        assert.equal(applyScrollState(feedFollow, followState), true)
        assert.equal(feedFollow.scrollTop, 2400)
    })

    it('reconcileRoomMessagesState marks unseen only when new message arrives while scrolled up', async () => {
        const { createRoomScrollState, reconcileRoomMessagesState } = await import('./commons.js')
        const st = createRoomScrollState()
        // Initial load does not mark unseen
        reconcileRoomMessagesState(st, [{ id: 'm1' }, { id: 'm2' }], { roomInitialized: false })
        assert.equal(st.lastMsgId, 'm2')
        assert.equal(st.unseen, false)

        // User scrolls up; same latest id (e.g. reaction or presence update) does not mark unseen
        st.follow = false
        reconcileRoomMessagesState(st, [{ id: 'm1' }, { id: 'm2' }], { roomInitialized: true })
        assert.equal(st.unseen, false)

        // New message arrives while scrolled up -> marks unseen
        reconcileRoomMessagesState(st, [{ id: 'm1' }, { id: 'm2' }, { id: 'm3' }], { roomInitialized: true })
        assert.equal(st.lastMsgId, 'm3')
        assert.equal(st.unseen, true)
    })
})

describe('Commons structured reply_to UI contracts', () => {
    it('commons.js wires hover Reply button, clickable quote bar, composer reply slot, and jump-to-message', () => {
        const js = readFileSync(join(__dirname, 'commons.js'), 'utf8')
        const css = readFileSync(join(__dirname, '..', 'app.css'), 'utf8')
        assert.match(js, /data-act="commons-reply"/)
        assert.match(js, /data-act="commons-reply-cancel"/)
        assert.match(js, /data-act="commons-jump-msg"/)
        assert.match(js, /class="cm-reply-ref"/)
        assert.match(js, /class="cm-reply-slot"/)
        assert.match(js, /reply_to:\s*pendingReply\.id/)
        assert.match(css, /\.cm-reply-ref\s*\{/)
        assert.match(css, /\.cm-reply-bar\s*\{/)
        assert.match(css, /\.cm-msg-flash\s*\{/)
    })
})

describe('Commons collapsible shared-file tree and filter', () => {
    it('builds nested directory tree, compacts single-child folders, and orders dirs by latest update before root files', async () => {
        const { buildSharedFileTree } = await import('./commons.js')
        const files = [
            { path: 'notes/accept_414_last.py', size: 2700, updated: 300 },
            { path: 'notes/accept_414_final.md', size: 3500, updated: 250 },
            { path: 'archive/2026/old_report.md', size: 1200, updated: 100 },
            { path: 'tree_self_ab_experiment.md', size: 12000, updated: 200 },
            { path: 'demo_trial/batch_1.md', size: 1100, updated: 150 },
        ]
        const tree = buildSharedFileTree(files)
        assert.equal(tree.totalFiles, 5)
        assert.equal(tree.matchedFiles, 5)
        // Folders sorted by newest descendant updated desc: notes (300), demo_trial (150), archive/2026 (100)
        assert.deepEqual(tree.dirs.map((d) => [d.name, d.path, d.count]), [
            ['notes', 'notes', 2],
            ['demo_trial', 'demo_trial', 1],
            ['archive/2026', 'archive/2026', 1],
        ])
        assert.deepEqual(tree.files.map((f) => [f.name, f.path]), [
            ['tree_self_ab_experiment.md', 'tree_self_ab_experiment.md'],
        ])
        assert.deepEqual(tree.dirs[0].files.map((f) => f.name), ['accept_414_last.py', 'accept_414_final.md'])

        // Query filters across full path and keeps only matching branches
        const filtered = buildSharedFileTree(files, { query: 'batch_1' })
        assert.equal(filtered.matchedFiles, 1)
        assert.deepEqual(filtered.dirs.map((d) => d.path), ['demo_trial'])
        assert.equal(filtered.files.length, 0)
    })

    it('auto-collapses folders when total files > 8, honors explicit toggles, and auto-expands on search or selected ancestor', async () => {
        const { isSharedDirExpanded, renderFilesListHtml } = await import('./commons.js')
        const manyFiles = [
            ...Array.from({ length: 9 }, (_, i) => ({ path: `notes/item_${i}.md`, size: 1024, updated: 100 - i })),
            { path: 'root_note.md', size: 512, updated: 50 },
        ]
        // Default collapsed for >8 files
        assert.equal(isSharedDirExpanded('notes', { stateMap: new Map(), selectedPath: null, query: '', totalFiles: manyFiles.length }), false)
        // Default expanded for <=8 files
        assert.equal(isSharedDirExpanded('notes', { stateMap: new Map(), selectedPath: null, query: '', totalFiles: 4 }), true)
        // Selected file inside notes expands it when no explicit collapse override exists
        assert.equal(isSharedDirExpanded('notes', { stateMap: new Map(), selectedPath: 'notes/item_0.md', query: '', totalFiles: manyFiles.length }), true)
        // Explicit user collapse overrides selectedPath so user can still fold the folder
        assert.equal(isSharedDirExpanded('notes', { stateMap: new Map([['notes', false]]), selectedPath: 'notes/item_0.md', query: '', totalFiles: manyFiles.length }), false)
        // Active filter query always expands matching folders
        assert.equal(isSharedDirExpanded('notes', { stateMap: new Map([['notes', false]]), selectedPath: null, query: 'item_3', totalFiles: manyFiles.length }), true)

        // Collapsed render hides notes/* children and keeps root file visible
        const collapsedHtml = renderFilesListHtml(manyFiles, { stateMap: new Map(), selectedPath: null, query: '' })
        assert.ok(collapsedHtml.includes('data-act="commons-dir-toggle" data-arg="notes" aria-expanded="false"'))
        assert.ok(!collapsedHtml.includes('item_0.md'))
        assert.ok(collapsedHtml.includes('root_note.md'))

        // Expanded render shows clean basenames (no repeated "notes/" prefix in visible label) with full path in title/data-arg
        const expandedHtml = renderFilesListHtml(manyFiles, { stateMap: new Map([['notes', true]]), selectedPath: 'notes/item_0.md', query: '' })
        assert.ok(expandedHtml.includes('data-act="commons-dir-toggle" data-arg="notes" aria-expanded="true"'))
        assert.ok(expandedHtml.includes('data-arg="notes/item_0.md" title="notes/item_0.md"'))
        assert.ok(expandedHtml.includes('<span class="cm-file-name">item_0.md</span>'))
        assert.ok(!expandedHtml.includes('<span class="cm-file-name">notes/item_0.md</span>'))
    })

    it('wires section fold, folder toggle, collapse-all, filter controls, and valid CSS tokens', () => {
        const js = readFileSync(join(__dirname, 'commons.js'), 'utf8')
        const css = readFileSync(join(__dirname, '..', 'app.css'), 'utf8')
        assert.match(js, /on\('commons-files-toggle'/)
        assert.match(js, /on\('commons-dir-toggle'/)
        assert.match(js, /on\('commons-dirs-collapse'/)
        assert.match(js, /on\('commons-files-filter-toggle'/)
        assert.match(css, /\.cm-rail-toggle\s*\{/)
        assert.match(css, /\.cm-dir-btn\s*\{/)
        assert.match(css, /\.cm-files-filter\s*\{/)
    })
})

describe('Commons room/message management and desktop interaction parity', () => {
    it('exports room/message/file management actions and wires hover menus, keyboard shortcuts, and multiline composer', async () => {
        const mod = await import('./commons.js')
        for (const fn of [
            'renameRoom', 'deleteRoom', 'deleteMessage', 'replyToMessage',
            'mentionMember', 'copyRoomName', 'openSharedFile', 'deleteSharedFile',
            'insertComposerText', 'getRoomById', 'getMessageById', 'getFileByPath',
        ]) {
            assert.equal(typeof mod[fn], 'function', `expected commons.js to export ${fn}`)
        }
        const js = readFileSync(join(__dirname, 'commons.js'), 'utf8')
        const css = readFileSync(join(__dirname, '..', 'app.css'), 'utf8')
        assert.match(js, /class="cm-room-row/)
        assert.match(js, /act:\s*'commons-room-menu'/)
        assert.match(js, /data-act="commons-msg-copy"/)
        assert.match(js, /data-act="commons-msg-delete"/)
        assert.match(js, /<textarea class="cm-input" name="text" rows="1"/)
        assert.match(js, /on\('commons-room-menu'/)
        assert.match(js, /on\('commons-msg-copy'/)
        assert.match(js, /on\('commons-msg-delete'/)
        assert.match(css, /\.cm-room-row\s*\{/)
        assert.match(css, /\.cm-room-more\s*\{/)
        assert.match(css, /\.cm-qdel:hover\s*\{/)
    })
})

describe('shared feeds surface', () => {
    it('lists and changes shared feeds without sending an identity', () => {
        const api = readFileSync(join(__dirname, 'api.js'), 'utf8')
        assert.match(api, /feeds:\s*\(id = ''\) => get\('\/api\/agent\/feeds', id \? \{ scope: 'shared', id \} : \{ scope: 'shared' \}\)/)
        assert.doesNotMatch(api, /feeds:\s*\(identity/)
        assert.match(api, /feedsAct:\s*\(action, body = \{\}\) => post\('\/api\/agent\/feeds', \{ \.\.\.body, scope: 'shared', action \}\)/)
        assert.doesNotMatch(api, /feedsAct:\s*\(identity/)
    })

    it('labels webpage snapshots, shows returned counts, and does not poll', () => {
        const src = readFileSync(join(__dirname, 'commons.js'), 'utf8')
        assert.match(src, /网页快照/)
        assert.match(src, /feedsData\.counts/)
        assert.equal(src.includes('feeds-poll'), false)
        assert.match(src, /agent\.feeds\(\)/)
        assert.doesNotMatch(src, /agent\.feeds\(ident/)
    })
})
