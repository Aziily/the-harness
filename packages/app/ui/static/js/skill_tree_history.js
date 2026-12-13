// Read-only history data and portable snapshots of the rendered tree.
export function historyCommits(log) {
    if (!Array.isArray(log)) return []
    const seen = new Set()
    return log.filter((row) => {
        if (!row || typeof row.sha !== 'string' || !/^[0-9a-f]{40}(?:[0-9a-f]{24})?$/i.test(row.sha) || seen.has(row.sha)) return false
        seen.add(row.sha)
        return true
    }).map(({ sha, message, date, nodes }) => ({
        sha,
        message: typeof message === 'string' ? message : '',
        date: typeof date === 'string' ? date.slice(0, 10) : '',
        nodes: [...new Set(Array.isArray(nodes) ? nodes.filter((name) => typeof name === 'string' && name.length) : [])],
    }))
}

export function snapshotDimensions({ x, y, width, height }) {
    if (![x, y, width, height].every(Number.isFinite) || width <= 0 || height <= 0) {
        throw new Error('Empty snapshot')
    }
    const pad = 24
    const w = Math.ceil(width) + 2 * pad
    const h = Math.ceil(height) + 2 * pad
    // Bound both the longest edge and the canvas allocation.
    const scale = Math.min(2, 4096 / Math.max(w, h), Math.sqrt(8_000_000 / (w * h)))
    return {
        viewBox: [x - pad, y - pad, w, h].join(' '),
        width: w, height: h,
        pngWidth: Math.max(1, Math.floor(w * scale)),
        pngHeight: Math.max(1, Math.floor(h * scale)),
    }
}

const SVG_NS = 'http://www.w3.org/2000/svg'
const PAINT = [
    'fill', 'fill-opacity', 'fill-rule', 'stroke', 'stroke-opacity', 'stroke-width',
    'stroke-dasharray', 'stroke-dashoffset', 'stroke-linecap', 'stroke-linejoin',
    'stroke-miterlimit', 'opacity', 'visibility', 'display', 'filter', 'font-size',
    'font-weight', 'font-style', 'letter-spacing', 'text-anchor', 'dominant-baseline',
    'vector-effect', 'paint-order',
]

export function skillTreeSnapshot(svg, background) {
    // Export the current projection (including folds and highlights), not the
    // viewport transform: a panned or zoomed canvas can have clipped branches.
    const viewport = svg.querySelector('[data-st-viewport]')
    const dimensions = snapshotDimensions(viewport.getBBox())
    const doc = svg.ownerDocument
    const view = doc.defaultView
    const copy = svg.cloneNode(true)
    const sources = svg.querySelectorAll('*')
    copy.querySelectorAll('*').forEach((target, index) => {
        const css = view.getComputedStyle(sources[index])
        for (const key of PAINT) {
            const value = css.getPropertyValue(key)
            if (value && !value.includes('url(')) target.style.setProperty(key, value)
        }
        if (target.localName === 'text') target.style.fontFamily = 'system-ui, sans-serif'
        for (const attr of [...target.attributes]) {
            if (attr.name.startsWith('data-') || ['tabindex', 'role'].includes(attr.name)) target.removeAttribute(attr.name)
        }
    })
    copy.firstElementChild.removeAttribute('transform')
    copy.removeAttribute('data-layout-w')
    copy.removeAttribute('data-layout-h')
    copy.setAttribute('viewBox', dimensions.viewBox)
    copy.setAttribute('width', dimensions.width)
    copy.setAttribute('height', dimensions.height)
    const bg = doc.createElementNS(SVG_NS, 'rect')
    const [x, y, width, height] = dimensions.viewBox.split(' ')
    for (const [key, value] of Object.entries({ x, y, width, height, fill: background })) bg.setAttribute(key, value)
    copy.prepend(bg)
    return {
        ...dimensions,
        blob: new Blob([new XMLSerializer().serializeToString(copy)], { type: 'image/svg+xml;charset=utf-8' }),
    }
}

export async function skillTreePng({ blob, pngWidth, pngHeight }, doc = document) {
    const href = URL.createObjectURL(blob)
    try {
        const image = new Image()
        image.src = href
        await image.decode()
        const canvas = doc.createElement('canvas')
        canvas.width = pngWidth
        canvas.height = pngHeight
        canvas.getContext('2d').drawImage(image, 0, 0, pngWidth, pngHeight)
        return await new Promise((resolve, reject) => canvas.toBlob(
            (png) => png ? resolve(png) : reject(new Error('PNG encoding failed')),
            'image/png',
        ))
    } finally {
        URL.revokeObjectURL(href)
    }
}
