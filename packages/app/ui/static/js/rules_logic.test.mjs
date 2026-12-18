import test from 'node:test'
import assert from 'node:assert/strict'
import { ruleKey, collectRuleGroups } from './rules_logic.js'

test('ruleKey disambiguates AGENTS.md across multiple projects', () => {
    assert.equal(ruleKey({ scope: 'global', name: 'AGENTS.md' }), 'global:AGENTS.md')
    assert.equal(ruleKey({ scope: 'project', place: 'p-alpha', name: 'AGENTS.md' }), 'project:p-alpha:AGENTS.md')
    assert.equal(ruleKey({ scope: 'project', place: 'p-beta', name: 'AGENTS.md' }), 'project:p-beta:AGENTS.md')
    assert.notEqual(
        ruleKey({ scope: 'project', place: 'p-alpha', name: 'AGENTS.md' }),
        ruleKey({ scope: 'project', place: 'p-beta', name: 'AGENTS.md' }),
    )
})

test('collectRuleGroups lists global, all registered projects, and optional persona', () => {
    const payload = {
        project: 'alpha',
        files: [
            { scope: 'global', name: 'AGENTS.md', exists: true },
            { scope: 'project', place: 'p-alpha', name: 'AGENTS.md', exists: true },
            { scope: 'persona', name: 'SOUL.md', exists: true },
            { scope: 'persona', name: 'MEMORY.md', exists: true },
            { scope: 'memory', name: 'note.md', exists: true },
        ],
        projects: [
            {
                place: 'p-alpha',
                title: 'Alpha',
                active: true,
                files: [
                    { scope: 'project', place: 'p-alpha', name: 'AGENTS.md', exists: true },
                    { scope: 'project', place: 'p-alpha', name: 'CLAUDE.md', exists: false },
                ],
            },
            {
                place: 'p-beta',
                title: 'Beta',
                active: false,
                files: [
                    { scope: 'project', place: 'p-beta', name: 'AGENTS.md', exists: false },
                    { scope: 'project', place: 'p-beta', name: 'CLAUDE.md', exists: true },
                ],
            },
        ],
    }

    const withPersona = collectRuleGroups(payload, {
        includePersona: true,
        labels: { global: 'Global', project: 'Project', persona: 'Persona' },
    })
    assert.deepEqual(withPersona.groups.map((g) => g.label), [
        'Global',
        'Project · Alpha',
        'Project · Beta',
        'Persona',
    ])
    assert.deepEqual(withPersona.flat.map(ruleKey), [
        'global:AGENTS.md',
        'project:p-alpha:AGENTS.md',
        'project:p-alpha:CLAUDE.md',
        'project:p-beta:AGENTS.md',
        'project:p-beta:CLAUDE.md',
        'persona:SOUL.md',
    ])

    const withoutPersona = collectRuleGroups(payload, { includePersona: false })
    assert.equal(withoutPersona.groups.some((g) => g.id === 'persona'), false)
})

test('collectRuleGroups falls back to legacy single-project files when projects[] is omitted', () => {
    const payload = {
        project: 'legacy-repo',
        files: [
            { scope: 'global', name: 'AGENTS.md', exists: true },
            { scope: 'project', name: 'AGENTS.md', exists: true },
            { scope: 'project', name: 'CLAUDE.md', exists: false },
        ],
    }
    const { groups, flat } = collectRuleGroups(payload)
    assert.deepEqual(groups.map((g) => g.label), ['Global', 'Project · legacy-repo'])
    assert.equal(flat.length, 3)
})
