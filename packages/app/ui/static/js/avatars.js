// Shared minimal flat Ghost / Soul avatar SVG generator (Ghost-in-the-Shell inspired
// big-headed soul wisp with trailing tail and dual vertical sensor cutouts), custom hex
// color tinting, client-side 256x256 PNG crop/upload, and reusable Avatar Picker component.
import { esc, tt } from './i18n.js'
import { sessionKey } from './api.js'

export const GHOST_PRESETS = [
    { id: 'ghost-cyan', label: { zh: '霓虹青', en: 'Cyan' }, body: '#06b6d4' },
    { id: 'ghost-lavender', label: { zh: '紫罗兰', en: 'Lavender' }, body: '#8b5cf6' },
    { id: 'ghost-peach', label: { zh: '琥珀橙', en: 'Orange' }, body: '#f97316' },
    { id: 'ghost-mint', label: { zh: '电波绿', en: 'Mint' }, body: '#10b981' },
    { id: 'ghost-sky', label: { zh: '天青蓝', en: 'Sky' }, body: '#38bdf8' },
    { id: 'ghost-coral', label: { zh: '珊瑚红', en: 'Coral' }, body: '#f43f5e' },
    { id: 'ghost-amber', label: { zh: '警戒黄', en: 'Amber' }, body: '#eab308' },
    { id: 'ghost-moon', label: { zh: '钛灰', en: 'Slate' }, body: '#94a3b8' },
]

const HEX_RE = /^#[0-9a-fA-F]{6}$/

export function resolveGhostColors(preset) {
    const raw = String(preset || '').trim()
    const hit = GHOST_PRESETS.find((p) => p.id === raw)
    if (hit) return { ...hit, hex: hit.body }
    const hex = HEX_RE.test(raw) ? raw.toLowerCase() : (raw.startsWith('ghost-#') && HEX_RE.test(raw.slice(6)) ? raw.slice(6).toLowerCase() : null)
    if (hex) {
        return { id: hex, body: hex, hex }
    }
    return { ...GHOST_PRESETS[0], hex: GHOST_PRESETS[0].body }
}

export function defaultPresetForId(id) {
    const s = String(id || 'default')
    let h = 0
    for (let i = 0; i < s.length; i++) h = ((h * 31) + s.charCodeAt(i)) >>> 0
    return GHOST_PRESETS[h % GHOST_PRESETS.length].id
}

// Centered perfect circle (r=26.5, equal 5.5px margins on all 4 sides) with a
// silky calligraphic sine-wave (~) soul tail tucked flush in the bottom-right corner
// and dual slender vertical sensor cutouts using true transparent evenodd negative space.
const SOUL_PATH =
    'M41.50 56.74 A26.5 26.5 0 1 1 48.69 52.58 '
    + 'C48.61 52.70 48.24 53.13 48.20 53.26 '
    + 'C48.16 53.40 47.65 53.66 48.46 53.41 '
    + 'C49.26 53.16 52.04 52.05 53.05 51.76 '
    + 'C54.07 51.46 54.10 51.62 54.55 51.66 '
    + 'C54.99 51.70 55.38 51.84 55.72 51.99 '
    + 'C56.06 52.14 56.31 52.33 56.58 52.58 '
    + 'C56.84 52.82 56.85 52.61 57.31 53.48 '
    + 'C57.76 54.34 58.95 57.04 59.28 57.75 '
    + 'C59.10 57.65 58.78 57.62 58.22 57.11 '
    + 'C57.66 56.60 56.46 55.18 55.94 54.71 '
    + 'C55.41 54.24 55.47 54.28 55.08 54.30 '
    + 'C54.69 54.32 54.56 54.24 53.58 54.82 '
    + 'C52.61 55.40 50.25 57.18 49.20 57.79 '
    + 'C48.15 58.41 47.96 58.41 47.28 58.51 '
    + 'C46.60 58.61 45.93 58.68 45.14 58.40 '
    + 'C44.36 58.12 43.19 57.10 42.58 56.83 '
    + 'C41.97 56.55 41.68 56.75 41.50 56.74 Z '
    + 'M23.4 23.2 A1.6 1.6 0 0 1 25.0 24.8 V37.2 A1.6 1.6 0 0 1 23.4 38.8 A1.6 1.6 0 0 1 21.8 37.2 V24.8 A1.6 1.6 0 0 1 23.4 23.2 Z '
    + 'M40.6 23.2 A1.6 1.6 0 0 1 42.2 24.8 V37.2 A1.6 1.6 0 0 1 40.6 38.8 A1.6 1.6 0 0 1 39.0 37.2 V24.8 A1.6 1.6 0 0 1 40.6 23.2 Z'

export function ghostSvg(preset, size = 26) {
    const c = resolveGhostColors(preset)
    return `<svg class="gh-svg" width="${size}" height="${size}" viewBox="0 0 64 64" fill="none" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">`
        + `<path fill-rule="evenodd" d="${SOUL_PATH}" fill="${esc(c.body)}"/>`
        + `</svg>`
}

export function avatarUrl(identity) {
    if (!identity || !identity.id || !identity.has_avatar) return ''
    const q = new URLSearchParams({ identity: identity.id })
    if (identity.avatar_mtime) q.set('v', String(identity.avatar_mtime))
    const tok = sessionKey()
    if (tok) q.set('token', tok)
    return `/api/app/avatar?${q.toString()}`
}

export function renderAvatarHtml(identity, { size = 26, previewDataUrl = '' } = {}) {
    if (previewDataUrl) {
        return `<img class="gh-img" src="${esc(previewDataUrl)}" width="${size}" height="${size}" alt="">`
    }
    const url = avatarUrl(identity)
    if (url) {
        return `<img class="gh-img" src="${esc(url)}" width="${size}" height="${size}" alt="">`
    }
    const preset = (identity && identity.avatar_preset) || defaultPresetForId(identity && identity.id)
    return ghostSvg(preset, size)
}

// Center-crop any user-selected image (PNG/JPEG/WebP/GIF) onto a 256x256 PNG data URL
// so uploads are crisp, lightweight, and 100% compatible with Character Card V3 PNG export.
export function imageFileToPngDataUrl(file, size = 256) {
    return new Promise((resolve, reject) => {
        if (!file || !String(file.type || '').startsWith('image/')) {
            return reject(new Error(tt('请选择图片文件（PNG / JPG / WebP）', 'Select an image file (PNG, JPG, or WebP)')))
        }
        const reader = new FileReader()
        reader.onerror = () => reject(new Error(tt('无法读取该图片', 'Could not read image file')))
        reader.onload = () => {
            const img = new Image()
            img.onerror = () => reject(new Error(tt('不支持的图片格式', 'Unsupported image format')))
            img.onload = () => {
                const canvas = document.createElement('canvas')
                canvas.width = size
                canvas.height = size
                const ctx = canvas.getContext('2d')
                const side = Math.min(img.naturalWidth || img.width, img.naturalHeight || img.height)
                const sx = Math.max(0, ((img.naturalWidth || img.width) - side) / 2)
                const sy = Math.max(0, ((img.naturalHeight || img.height) - side) / 2)
                ctx.clearRect(0, 0, size, size)
                ctx.drawImage(img, sx, sy, side, side, 0, 0, size, size)
                resolve(canvas.toDataURL('image/png'))
            }
            img.src = String(reader.result || '')
        }
        reader.readAsDataURL(file)
    })
}

export function renderAvatarPickerHtml({ preset = 'ghost-cyan', previewDataUrl = '', existingIdentity = null } = {}) {
    const resolved = resolveGhostColors(preset)
    const isCustomHex = HEX_RE.test(String(preset || '').trim())
    const hasCustomImg = !!(previewDataUrl || (existingIdentity && existingIdentity.has_avatar))
    const previewHtml = renderAvatarHtml(
        previewDataUrl ? null : (hasCustomImg ? existingIdentity : { avatar_preset: preset }),
        { size: 52, previewDataUrl },
    )
    return `<div class="av-pick" data-av-pick>`
        + `<div class="av-prev" data-av-prev>${previewHtml}</div>`
        + `<div class="av-body">`
        + `<div class="av-swatches" role="radiogroup" aria-label="${tt('鬼魂头像颜色', 'Ghost avatar color')}">`
        + GHOST_PRESETS.map((p) => {
            const on = !hasCustomImg && preset === p.id
            return `<button type="button" class="av-dot${on ? ' on' : ''}" data-av-preset="${esc(p.id)}" role="radio" aria-checked="${on}" title="${esc(tt(p.label.zh, p.label.en))}" style="--dot:${esc(p.body)}"></button>`
        }).join('')
        + `<label class="av-dot av-custom${!hasCustomImg && isCustomHex ? ' on' : ''}" title="${tt('自定义颜色', 'Custom color')}" style="--dot:${esc(resolved.hex)}">`
        + `<input type="color" data-av-color value="${esc(resolved.hex)}" aria-label="${tt('自定义颜色', 'Custom color')}">`
        + `<span class="av-plus" aria-hidden="true">+</span></label>`
        + `</div>`
        + `<div class="av-acts">`
        + `<label class="lb av-up"><span>${tt('上传头像', 'Upload image')}</span><input type="file" accept="image/*" data-av-file hidden></label>`
        + `<button type="button" class="lb av-reset" data-av-reset${hasCustomImg ? '' : ' hidden'}>${tt('恢复鬼魂头像', 'Use ghost avatar')}</button>`
        + `</div></div></div>`
}

export function wireAvatarPicker(root, state, { onChange } = {}) {
    const wrap = root.querySelector('[data-av-pick]')
    if (!wrap) return
    const prev = wrap.querySelector('[data-av-prev]')
    const colorInput = wrap.querySelector('[data-av-color]')
    const customLabel = colorInput && colorInput.closest('.av-custom')
    const fileInput = wrap.querySelector('[data-av-file]')
    const resetBtn = wrap.querySelector('[data-av-reset]')

    const refresh = () => {
        const hasImg = !!(state.avatarDataUrl || (state.existingHasAvatar && !state.clearCustomAvatar))
        prev.innerHTML = renderAvatarHtml(
            state.avatarDataUrl ? null : (hasImg ? state.existingIdentity : { avatar_preset: state.avatarPreset }),
            { size: 52, previewDataUrl: state.avatarDataUrl || '' },
        )
        const isHex = HEX_RE.test(String(state.avatarPreset || ''))
        wrap.querySelectorAll('[data-av-preset]').forEach((b) => {
            const on = !hasImg && b.dataset.avPreset === state.avatarPreset
            b.classList.toggle('on', on)
            b.setAttribute('aria-checked', on ? 'true' : 'false')
        })
        if (customLabel) {
            const c = resolveGhostColors(state.avatarPreset)
            customLabel.classList.toggle('on', !hasImg && isHex)
            customLabel.style.setProperty('--dot', c.hex)
            if (colorInput && colorInput.value.toLowerCase() !== c.hex.toLowerCase()) colorInput.value = c.hex
        }
        if (resetBtn) resetBtn.hidden = !hasImg
    }

    wrap.querySelectorAll('[data-av-preset]').forEach((b) => {
        b.onclick = () => {
            state.avatarPreset = b.dataset.avPreset
            state.avatarDataUrl = ''
            state.clearCustomAvatar = true
            refresh()
            if (onChange) onChange(state)
        }
    })
    if (colorInput) {
        const applyColor = () => {
            state.avatarPreset = colorInput.value.toLowerCase()
            state.avatarDataUrl = ''
            state.clearCustomAvatar = true
            refresh()
            if (onChange) onChange(state)
        }
        colorInput.oninput = applyColor
        colorInput.onchange = applyColor
    }
    if (fileInput) {
        fileInput.onchange = async () => {
            const file = fileInput.files && fileInput.files[0]
            fileInput.value = ''
            if (!file) return
            try {
                state.avatarDataUrl = await imageFileToPngDataUrl(file, 256)
                state.clearCustomAvatar = false
                refresh()
                if (onChange) onChange(state)
            } catch (err) {
                if (onChange) onChange(state, err)
            }
        }
    }
    if (resetBtn) {
        resetBtn.onclick = () => {
            state.avatarDataUrl = ''
            state.clearCustomAvatar = true
            refresh()
            if (onChange) onChange(state)
        }
    }
    refresh()
}
