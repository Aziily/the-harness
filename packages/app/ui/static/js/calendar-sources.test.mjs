import test from 'node:test'
import assert from 'node:assert/strict'
import { calendarSources, readCalendars } from './calendar-sources.js'

const current = { id: 'home', name: 'Study' }
const other = { id: 'work', name: 'Study' }
const sources = calendarSources([current, other, { id: 'old', moved: true }, current])

test('the calendar picker skips retired identities and disambiguates matching names', () => {
    assert.deepEqual(sources, [{ id: 'home', label: 'Study (home)' }, { id: 'work', label: 'Study (work)' }])
    assert.deepEqual(calendarSources([{ id: 'solo' }]), [{ id: 'solo', label: 'solo' }])
})

test('overlay keeps colliding entries separate and does not change the source calendars', async () => {
    const entry = Object.freeze({ id: 'e1', title: 'Call', start: 12, planned: true })
    const calls = []
    const read = async (identity) => {
        calls.push(identity)
        return { entries: [entry, { id: 'log-2', title: 'Prep', start: 3 }], paused_own: true }
    }
    const result = await readCalendars(sources, read)
    assert.deepEqual(calls, ['home', 'work'])
    assert.deepEqual(result.entries.map(e => e.start), [3, 3, 12, 12])
    assert.equal(new Set(result.entries.map(e => e.id)).size, 4)
    assert.equal(result.entries.filter(e => e.id.startsWith('log-')).length, 2)
    assert.deepEqual(result.entries.slice(2).map(e => e.title), ['Study (home) · Call', 'Study (work) · Call'])
    assert.equal(result.paused_own, undefined)
    assert.equal(entry.title, 'Call')
})

test('a failed calendar read identifies the missing source instead of reporting an empty agenda', async () => {
    const result = await readCalendars(sources, async (id) => id === 'work' ? null : { entries: [] })
    assert.deepEqual(result.unavailable, ['Study (work)'])
    assert.equal(result.entries, undefined)
})

test('generated labels cannot shadow literal names regardless of picker order', () => {
    const identities = [
        { id: 'alpha', name: 'Study' },
        { id: 'beta', name: 'Study' },
        { id: 'gamma', name: 'Study (alpha)' },
        { id: 'delta', name: 'Study (alpha) #2' },
    ]
    for (const list of [identities, identities.slice().reverse()]) {
        const labels = new Map(calendarSources(list).map(({ id, label }) => [id, label]))
        assert.equal(new Set(labels.values()).size, identities.length)
        assert.equal(labels.get('gamma'), 'Study (alpha)')
        assert.equal(labels.get('delta'), 'Study (alpha) #2')
        assert.equal(labels.get('beta'), 'Study (beta)')
    }
})
