// Single pure Markdown + offline KaTeX math rendering pipeline (`renderMarkdown(raw)`).
// Exports both `renderMarkdown` and `markdown` (alias) so every surface shares one pipeline:
//   1. Render Markdown natively via ESM Marked v18 with native block & inline KaTeX tokenizer
//      extensions (`$$...$$`, `\[...\]`, `$...$`, `\(...\)`) and `emStrongMask` hook.
//      Because GFM block/table parsing runs before inline tokenization, math delimiters never
//      cross table cell boundaries (`|`), break blockquotes/lists, or collide with code spans.
//   2. Render matched math tokens with offline vendored KaTeX (`throwOnError: false`, `trust: false`)
//      wrapped in horizontally scrollable `.math-block` containers for display math or `.math-inline`.
//   3. Highlight code blocks with highlight.js + header/copy button, wire clickable file paths,
//      wrap tables in `.tbl`, and decode Marked v18 pre-escaped codespans.
//   4. Sanitize final HTML via ESM DOMPurify when DOM is available, preserving KaTeX HTML/MathML/SVG
//      and code-block copy buttons while stripping XSS.
import { Marked } from '../vendor/marked.js'
import DOMPurify from '../vendor/dompurify.js'

let defaultKatex = (typeof globalThis !== 'undefined' && globalThis.katex) || null
if (!defaultKatex && typeof process !== 'undefined' && process.versions && process.versions.node) {
    const nodeMod = 'node:module'
    const { createRequire } = await import(nodeMod)
    defaultKatex = createRequire(import.meta.url)('../vendor/katex/katex.min.js')
}

const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]))
const unescBasic = (s) => String(s ?? '').replace(/&(?:#39|apos|quot|gt|lt|amp);/g, (m) => ({
    '&amp;': '&', '&lt;': '<', '&gt;': '>', '&quot;': '"', '&#39;': "'", '&apos;': "'",
}[m] || m))

const labelCopy = () => {
    try {
        const lang = (typeof document !== 'undefined' && document.documentElement.lang) || ''
        return lang.toLowerCase().startsWith('zh') ? '复制' : 'Copy'
    } catch { return 'Copy' }
}
const labelCode = () => {
    try {
        const lang = (typeof document !== 'undefined' && document.documentElement.lang) || ''
        return lang.toLowerCase().startsWith('zh') ? '代码' : 'code'
    } catch { return 'code' }
}

const FILE_EXTS = 'py|js|mjs|cjs|ts|tsx|jsx|rs|go|c|h|cc|cpp|hpp|java|kt|swift|rb|php|json|jsonl|toml|ya?ml|md|markdown|mdx|css|scss|less|html?|xml|svg|sh|bash|zsh|ps1|bat|cmd|sql|pdf|txt|log|csv|tsv|ini|cfg|conf|env|lock|vue|svelte|png|jpe?g|webp|gif|bmp|ico|avif|mp4|webm|ogv|mov|mp3|wav|m4a|ogg|flac'
const FILE_PATH = new RegExp(
    `^((?:\\.{1,2}[\\\\/])?[a-z0-9_.-]+(?:[\\\\/][a-z0-9_. -]+)+\\.[a-z0-9]{1,10}|(?:\\.{1,2}[\\\\/])?[a-z0-9_.-]+\\.(?:${FILE_EXTS}))(?::(\\d+)(?::\\d+)?|#L(\\d+)(?:-L?\\d+)?)?$`,
    'i',
)
const SAFE_HREF = /^(https?:\/\/|mailto:)/i
const IMAGE_MEDIA_EXT = /\.(?:png|jpe?g|webp|gif|svg|bmp|ico|avif)$/i
const VIDEO_MEDIA_EXT = /\.(?:mp4|webm|ogv|mov)$/i

function localPdfPath(value, link = false) {
    const uri = /^file:\/\/(?:localhost)?(\/[^?#]*)(?:[?#].*)?$/i.exec(value)
    let path = uri ? uri[1] : value
    if (link || uri) {
        try { path = decodeURIComponent(path) } catch { return null }
    }
    path = path.replaceAll('\\', '/')
    if (uri) path = path.replace(/^\/(?=[a-z]:\/)/i, '')
    if (!/^(?:\/(?!\/)|[a-z]:\/)[^:\x00-\x1f\x7f]*\.pdf$/i.test(path)) return null
    return uri ? value : path
}

function splitPathLineFragment(raw) {
    let str = String(raw || '').trim()
    let line = null
    const hashLine = /#L(\d+)(?:-L?\d+)?$/i.exec(str)
    if (hashLine) {
        line = hashLine[1]
        str = str.slice(0, hashLine.index)
    } else {
        const hashAny = /#[^/\\]*$/.exec(str)
        if (hashAny) str = str.slice(0, hashAny.index)
    }
    const colonLine = /:(\d+)(?::\d+)?$/.exec(str)
    if (colonLine && colonLine.index > 1) {
        if (!line) line = colonLine[1]
        str = str.slice(0, colonLine.index)
    }
    return { path: str, line }
}

function parseLocalFileRef(value, { allowRelative = false, isLink = false } = {}) {
    const raw = String(value || '').trim()
    if (!raw || raw.startsWith('#') || raw.startsWith('?')) return null
    if (/[\x00-\x1f\x7f]/.test(raw)) return null
    if (SAFE_HREF.test(raw)) return null

    const uri = /^file:\/\/([^/]*)(\/[^?#]*)(?:\?[^#]*)?(?:#(.*))?$/i.exec(raw)
    if (uri) {
        const host = (uri[1] || '').toLowerCase()
        if (host && host !== 'localhost') return null
        let path
        try { path = decodeURIComponent(uri[2]) } catch { return null }
        if (/[\x00-\x1f\x7f]/.test(path)) return null
        path = path.replaceAll('\\', '/')
        if (path.startsWith('//')) return null
        path = path.replace(/^\/(?=[a-z]:\/)/i, '')
        if (!/^(?:\/(?!\/)|[a-z]:\/)/i.test(path)) return null
        let line = null
        if (uri[3]) {
            const m = /^L(\d+)(?:-L?\d+)?$/i.exec(uri[3])
            if (m) line = m[1]
        }
        return { path, line }
    }

    if (/^[a-z][a-z0-9+.-]*:/i.test(raw) && !/^[a-z]:[/\\]/i.test(raw)) return null

    const { path: rawPath, line } = splitPathLineFragment(raw)
    let path = rawPath
    if (isLink && path.includes('%')) {
        try { path = decodeURIComponent(path) } catch { return null }
    }
    if (!path || /[\x00-\x1f\x7f]/.test(path)) return null
    path = path.replaceAll('\\', '/')
    if (path.startsWith('//')) return null

    // Absolute local path (POSIX or Windows drive)
    if (/^(?:\/(?!\/)|[a-z]:\/)/i.test(path)) {
        if (!/^[^:\x00-\x1f\x7f]*$/.test(path.replace(/^[a-z]:/i, ''))) return null
        if (path === '/' || /^[a-z]:\/$/i.test(path)) return null
        return { path, line }
    }

    if (!allowRelative) return null
    // Relative local file reference (e.g. `src/foo.py`, `./bar.md`, `../AGENTS.md`, `README.md`)
    if (path.startsWith('/')) return null
    if (!/^(?:\.{1,2}\/)*[^<>:"|?*\x00-\x1f\x7f]+$/.test(path)) return null
    if (path === '.' || path === '..' || path.endsWith('/')) return null
    return { path, line }
}

const localPathButton = (path, label) => `<button type="button" class="md-file" data-act="open-local-path" data-arg="${esc(path)}">${label}</button>`
const openFileButton = (path, label, line = null) => `<button type="button" class="md-file" data-act="open-file" data-arg="${esc(path)}"${line ? ` data-line="${esc(line)}"` : ''}>${label}</button>`

const PURIFY_CONFIG = {
    USE_PROFILES: { html: true, mathMl: true, svg: true, svgFilters: true },
    ADD_TAGS: ['button', 'video', 'semantics', 'annotation'],
    ADD_ATTR: ['data-act', 'data-arg', 'data-line', 'data-path', 'data-local-media', 'controls', 'preload', 'playsinline', 'loading', 'target', 'rel', 'type', 'encoding', 'xmlns', 'aria-hidden', 'focusable'],
}

function isEscaped(src, idx) {
    let slashes = 0
    for (let i = idx - 1; i >= 0 && src[i] === '\\'; i--) slashes++
    return (slashes % 2) === 1
}

function isSpace(ch) {
    return ch === ' ' || ch === '\t' || ch === '\n' || ch === '\r'
}

function findUnescapedClose(src, from, closeStr) {
    const limit = src.length - closeStr.length
    for (let k = from; k <= limit; k++) {
        if (src.startsWith(closeStr, k) && !isEscaped(src, k)) return k
    }
    return -1
}

function matchBlockMath(src) {
    let lead = 0
    while (lead < 3 && lead < src.length && src[lead] === ' ') lead++
    let closeStr = ''
    if (src[lead] === '$' && src[lead + 1] === '$') closeStr = '$$'
    else if (src[lead] === '\\' && src[lead + 1] === '[') closeStr = '\\]'
    else return null

    const found = findUnescapedClose(src, lead + 2, closeStr)
    if (found === -1) return null

    const after = src.slice(found + 2)
    const trail = after.match(/^[ \t]*(?:\n+|$)/)
    if (!trail) return null

    const tex = src.slice(lead + 2, found).trim()
    if (!tex) return null
    return { raw: src.slice(0, found + 2 + trail[0].length), tex }
}

function matchInlineDollar(src, start, prevCh) {
    if (src[start] !== '$' || src[start + 1] === '$' || start + 1 >= src.length) return null
    if (isSpace(src[start + 1]) || /[A-Za-z0-9_]/.test(prevCh)) return null

    const n = src.length
    for (let k = start + 1; k < n; k++) {
        if (src[k] === '\n' && src[k + 1] === '\n') break
        if (src[k] === '`' && !isEscaped(src, k)) break
        if (src[k] === '$' && !isEscaped(src, k)) {
            if (src[k + 1] === '$') break
            const prev = src[k - 1]
            const next = src[k + 1] || ''
            if (!isSpace(prev) && !/[A-Za-z0-9_]/.test(next)) {
                const tex = src.slice(start + 1, k).trim()
                return tex ? { end: k + 1, tex } : null
            }
            break
        }
    }
    return null
}

function maskMathForEmStrong(src) {
    if (!src || !src.includes('$')) return src
    const n = src.length
    let out = ''
    let i = 0
    while (i < n) {
        if (src[i] === '$' && src[i + 1] === '$') {
            const found = findUnescapedClose(src, i + 2, '$$')
            if (found !== -1 && src.slice(i + 2, found).trim()) {
                out += 'a'.repeat(found + 2 - i)
                i = found + 2
                continue
            }
            out += '$$'
            i += 2
            continue
        }
        if (src[i] === '$') {
            const prevCh = i > 0 ? src[i - 1] : ''
            const match = matchInlineDollar(src, i, prevCh)
            if (match) {
                out += 'a'.repeat(match.end - i)
                i = match.end
                continue
            }
        }
        out += src[i]
        i++
    }
    return out
}

let activeKatex = null
let activeMediaResolver = null

function renderMath(tex, display) {
    const lib = activeKatex || (typeof globalThis !== 'undefined' && globalThis.katex) || defaultKatex
    let rendered
    if (lib && typeof lib.renderToString === 'function') {
        try {
            rendered = lib.renderToString(tex, { displayMode: display, throwOnError: false, trust: false, strict: 'ignore' })
        } catch {
            rendered = `<code>${esc(display ? `$$${tex}$$` : `$${tex}$`)}</code>`
        }
    } else {
        rendered = `<code>${esc(display ? `$$${tex}$$` : `$${tex}$`)}</code>`
    }
    return display ? `<div class="math-block">${rendered}</div>` : `<span class="math-inline">${rendered}</span>`
}

const mathBlockExtension = {
    name: 'mathBlock',
    level: 'block',
    start(src) {
        const re = /\n {0,3}(?:\$\$|\\\[)/g
        let m
        while ((m = re.exec(src)) !== null) {
            if (matchBlockMath(src.slice(m.index + 1))) return m.index
        }
        return undefined
    },
    tokenizer(src) {
        const match = matchBlockMath(src)
        if (!match) return undefined
        return { type: 'mathBlock', raw: match.raw, tex: match.tex }
    },
    renderer(token) {
        return renderMath(token.tex, true)
    },
}

const mathInlineExtension = {
    name: 'mathInline',
    level: 'inline',
    start(src) {
        const m = src.match(/\$|\\[\(\[]/)
        return m ? m.index : undefined
    },
    tokenizer(src, tokens) {
        if (src[0] === '\\' && src[1] === '[') {
            const found = findUnescapedClose(src, 2, '\\]')
            if (found !== -1) {
                const tex = src.slice(2, found).trim()
                if (tex) return { type: 'mathInline', raw: src.slice(0, found + 2), tex, display: true }
            }
            return undefined
        }
        if (src[0] === '\\' && src[1] === '(') {
            const found = findUnescapedClose(src, 2, '\\)')
            if (found !== -1) {
                const tex = src.slice(2, found).trim()
                if (tex) return { type: 'mathInline', raw: src.slice(0, found + 2), tex, display: false }
            }
            return undefined
        }
        if (src[0] === '$' && src[1] === '$') {
            const found = findUnescapedClose(src, 2, '$$')
            if (found !== -1) {
                const tex = src.slice(2, found).trim()
                if (tex) return { type: 'mathInline', raw: src.slice(0, found + 2), tex, display: true }
            }
            return { type: 'text', raw: '$$', text: '$$' }
        }
        if (src[0] === '$') {
            const prevTok = tokens.length ? tokens[tokens.length - 1] : null
            const prevRaw = prevTok ? String(prevTok.raw || '') : ''
            const prevCh = prevRaw ? prevRaw[prevRaw.length - 1] : ''
            if (prevCh === '$' && prevTok && prevTok.type === 'text') return undefined
            const match = matchInlineDollar(src, 0, prevCh)
            if (match) return { type: 'mathInline', raw: src.slice(0, match.end), tex: match.tex, display: false }
        }
        return undefined
    },
    renderer(token) {
        return renderMath(token.tex, Boolean(token.display))
    },
}

function renderCodeBlock(body, lang) {
    const cleanLang = String(lang || '').trim().split(/\s+/)[0] || ''
    let rendered = esc(body), cls = ''
    if (typeof window !== 'undefined' && window.hljs) {
        try {
            if (cleanLang && window.hljs.getLanguage(cleanLang)) {
                rendered = window.hljs.highlight(body, { language: cleanLang, ignoreIllegals: true }).value
                cls = ' class="hljs"'
            } else if (!cleanLang && body.length < 20000) {
                rendered = window.hljs.highlightAuto(body).value
                cls = ' class="hljs"'
            }
        } catch { /* fallback */ }
    }
    return `<div class="cb"><div class="cb-h"><span class="cb-lang">${esc(cleanLang || labelCode())}</span><button type="button" data-act="copy-code">${esc(labelCopy())}</button></div><pre><code${cls}>${rendered}</code></pre></div>`
}

function renderCodespan(codeText) {
    const text = String(codeText ?? ''), trimmed = text.trim(), fm = trimmed.match(FILE_PATH)
    if (fm) {
        const cleanPath = fm[1].replaceAll('\\', '/')
        const line = fm[2] || fm[3] || null
        return openFileButton(cleanPath, `<code>${esc(trimmed)}</code>`, line)
    }
    const localPdf = localPdfPath(trimmed)
    if (localPdf) return localPathButton(localPdf, `<code>${esc(trimmed)}</code>`)
    const absFile = parseLocalFileRef(trimmed, { allowRelative: false, isLink: false })
    if (absFile) return openFileButton(absFile.path, `<code>${esc(trimmed)}</code>`, absFile.line)
    return `<code>${esc(text)}</code>`
}

function decodeCodespanToken(token) {
    if (typeof token === 'string') return unescBasic(token)
    return unescBasic(token && token.text != null ? token.text : '')
}

const markedInstance = new Marked({
    gfm: true,
    breaks: false,
    hooks: {
        emStrongMask: maskMathForEmStrong,
    },
    extensions: [mathBlockExtension, mathInlineExtension],
    renderer: {
        code(token) { return renderCodeBlock(typeof token === 'string' ? token : (token.text || ''), typeof token === 'string' ? '' : (token.lang || '')) },
        codespan(token) { return renderCodespan(decodeCodespanToken(token)) },
        table(token) {
            const header = `<tr>${(token.header || []).map((cell) => `<th${cell.align ? ` style="text-align:${cell.align}"` : ''}>${this.parser.parseInline(cell.tokens || [])}</th>`).join('')}</tr>`
            const rows = (token.rows || []).map((row) => `<tr>${row.map((cell) => `<td${cell.align ? ` style="text-align:${cell.align}"` : ''}>${this.parser.parseInline(cell.tokens || [])}</td>`).join('')}</tr>`).join('')
            return `<div class="tbl"><table><thead>${header}</thead><tbody>${rows}</tbody></table></div>`
        },
        image(token) {
            const href = String((token && token.href) || '').trim()
            const alt = unescBasic(String((token && token.text) || ''))
            if (/^https?:\/\//i.test(href)) {
                return `<img class="md-img" src="${esc(href)}" alt="${esc(alt)}" loading="lazy">`
            }
            const local = parseLocalFileRef(href, { allowRelative: true, isLink: true })
            if (!local) return esc(alt)
            const target = local.path
            const isVideo = VIDEO_MEDIA_EXT.test(target)
            const isImage = IMAGE_MEDIA_EXT.test(target)
            if (!isVideo && !isImage) return esc(alt)
            if (typeof activeMediaResolver === 'function') {
                const resolved = String(activeMediaResolver(target, { kind: isVideo ? 'video' : 'image' }) || '').trim()
                if (!resolved) return esc(alt)
                if (isVideo) return `<video class="md-vid" src="${esc(resolved)}" controls preload="metadata" playsinline></video>`
                return `<img class="md-img" src="${esc(resolved)}" alt="${esc(alt)}" loading="lazy">`
            }
            if (isVideo) return `<video class="md-vid" data-local-media="${esc(target)}" controls preload="metadata" playsinline></video>`
            return `<img class="md-img" data-local-media="${esc(target)}" alt="${esc(alt)}" loading="lazy">`
        },
        link(token) {
            const href = String((token && token.href) || '')
            const localPdf = localPdfPath(href, true)
            if (localPdf) return localPathButton(localPdf, esc(unescBasic(token.text || href)))
            const text = this.parser.parseInline(token.tokens || [])
            if (SAFE_HREF.test(href)) {
                return `<a href="${esc(href)}" target="_blank" rel="noopener noreferrer">${text}</a>`
            }
            const localFile = parseLocalFileRef(href, { allowRelative: true, isLink: true })
            if (localFile) return openFileButton(localFile.path, text || esc(unescBasic(token.text || href)), localFile.line)
            return text
        },
        html() { return '' },
    },
})

function sanitizeHtml(html, purifyLib) {
    const lib = purifyLib || DOMPurify
    if (lib && lib.isSupported && typeof lib.sanitize === 'function') return lib.sanitize(html, PURIFY_CONFIG)
    return html
}

const MD_CACHE_MAX_ENTRIES = 256
const MD_CACHE_MAX_CHARS = 4_000_000
const MD_CACHE_ENTRY_MAX_CHARS = 500_000
const mdCache = new Map()
let mdCacheChars = 0

function mdCachePrefix() {
    let lang = 'en'
    try {
        const raw = (typeof document !== 'undefined' && document.documentElement.lang) || ''
        if (raw.toLowerCase().startsWith('zh')) lang = 'zh'
    } catch { /* default en */ }
    const hasKatex = ((typeof globalThis !== 'undefined' && globalThis.katex) || defaultKatex) ? '1' : '0'
    const hasHljs = (typeof window !== 'undefined' && window.hljs) ? '1' : '0'
    const hasPurify = (DOMPurify && DOMPurify.isSupported && typeof DOMPurify.sanitize === 'function') ? '1' : '0'
    return `${lang}:${hasKatex}${hasHljs}${hasPurify}:`
}

export function clearMarkdownCache() {
    mdCache.clear()
    mdCacheChars = 0
}

export function renderMarkdown(raw, opts = {}) {
    const src = String(raw ?? '').replace(/\r\n?/g, '\n')
    const cacheable = opts.cache !== false && !opts.katex && !opts.purify && typeof opts.resolveMediaSrc !== 'function' && src.length <= MD_CACHE_ENTRY_MAX_CHARS
    let cacheKey = ''
    if (cacheable) {
        cacheKey = mdCachePrefix() + src
        const hit = mdCache.get(cacheKey)
        if (hit !== undefined) {
            // Refresh LRU order.
            mdCache.delete(cacheKey)
            mdCache.set(cacheKey, hit)
            return hit
        }
    }
    const prevKatex = activeKatex
    const prevMedia = activeMediaResolver
    activeKatex = opts.katex || null
    activeMediaResolver = typeof opts.resolveMediaSrc === 'function' ? opts.resolveMediaSrc : null
    let parsed
    try {
        parsed = String(markedInstance.parse(src) || '')
    } finally {
        activeKatex = prevKatex
        activeMediaResolver = prevMedia
    }
    const clean = sanitizeHtml(parsed, opts.purify)
    if (cacheable && clean.length <= MD_CACHE_ENTRY_MAX_CHARS) {
        mdCache.set(cacheKey, clean)
        mdCacheChars += clean.length
        while (mdCache.size > MD_CACHE_MAX_ENTRIES || mdCacheChars > MD_CACHE_MAX_CHARS) {
            const oldestKey = mdCache.keys().next().value
            if (oldestKey === undefined) break
            const oldestVal = mdCache.get(oldestKey)
            mdCache.delete(oldestKey)
            if (typeof oldestVal === 'string') mdCacheChars -= oldestVal.length
        }
    }
    return clean
}

export const markdown = renderMarkdown
