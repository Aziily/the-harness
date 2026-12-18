// Pure multi-project Rules grouping & key helpers (zero DOM dependencies).

export function ruleKey(file) {
    if (!file) return ''
    return file.scope === 'project'
        ? `project:${file.place || ''}:${file.name}`
        : `${file.scope}:${file.name}`
}

export function collectRuleGroups(got, { includePersona = false, labels = {} } = {}) {
    const rawFiles = Array.isArray(got && got.files) ? got.files : []
    const globalLabel = labels.global || 'Global'
    const projectPrefix = labels.project || 'Project'
    const personaLabel = labels.persona || 'Persona'

    const groups = []
    const globalItems = rawFiles.filter((f) => f && f.scope === 'global')
    if (globalItems.length) {
        groups.push({ id: 'global', label: globalLabel, items: globalItems })
    }

    const projects = Array.isArray(got && got.projects) ? got.projects : null
    if (projects && projects.length) {
        for (const proj of projects) {
            const pFiles = (proj && Array.isArray(proj.files) ? proj.files : []).filter((f) => f && f.scope === 'project')
            if (!pFiles.length) continue
            const title = proj.title || proj.place || ''
            groups.push({
                id: `project:${proj.place || title}`,
                label: title ? `${projectPrefix} · ${title}` : projectPrefix,
                items: pFiles,
            })
        }
    } else {
        const legacyProj = rawFiles.filter((f) => f && f.scope === 'project')
        if (legacyProj.length) {
            groups.push({
                id: 'project',
                label: got && got.project ? `${projectPrefix} · ${got.project}` : projectPrefix,
                items: legacyProj,
            })
        }
    }

    if (includePersona) {
        const personaItems = rawFiles.filter((f) => f && f.scope === 'persona' && f.name !== 'MEMORY.md')
        if (personaItems.length) {
            groups.push({ id: 'persona', label: personaLabel, items: personaItems })
        }
    }

    const flat = groups.flatMap((g) => g.items)
    return { groups, flat }
}
