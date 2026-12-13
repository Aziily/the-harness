import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import vm from 'node:vm';

const GHOST_JS = path.resolve('design/site-preview/web/ghost/ghost.js');
const SOURCE = fs.readFileSync(GHOST_JS, 'utf8');

const fallback = SOURCE.match(/^const version = '([^']+)';/m)[1];
const installer = `https://github.com/EvolvingLMMs-Lab/the-harness/releases/download/v${fallback}/The.Harness_${fallback}_aarch64.dmg`;
const catalog = code => JSON.parse(fs.readFileSync(path.join(path.dirname(GHOST_JS), 'locales', code + '.json'), 'utf8'));

async function runGhost({ source = SOURCE, community, platform = 'MacIntel', search = '', fetchImpl, storage = new Map() } = {}) {
  const downloadLinks = [
    { href: '', title: '', osHtml: '', label: '', querySelector(sel) {
      if (sel === '.os') return { set innerHTML(v) { downloadLinks[0].osHtml = v; } };
      if (sel === '[data-download-label]') return { set textContent(v) { downloadLinks[0].label = v; } };
      return null;
    }},
  ];
  const releaseLinks = [{ href: '', textContent: '' }];
  const appEl = { innerHTML: '' };
  const mastheadEl = {};
  const selectors = [];
  const location = {
    href: `https://www.lmms-lab.com/agent/${search}#faq`, pathname: '/agent/', search,
    assign(url) { this.href = url.href; },
  };
  const sessionStorage = {
    getItem: (k) => (storage.has(k) ? storage.get(k) : null),
    setItem: (k, v) => storage.set(k, String(v)),
  };
  const context = {
    URL,
    URLSearchParams,
    Date,
    Math,
    JSON,
    Object,
    Array,
    RegExp,
    String,
    setTimeout: () => 0,
    fetch: async (url, options) => {
      if (!url.startsWith('/agent/locales/')) return fetchImpl(url, options);
      const code = path.basename(url, '.json');
      return { ok: code !== 'ja' || !!community, json: async () => code === 'ja' ? community : catalog(code) };
    },
    sessionStorage,
    localStorage: { getItem: () => null, setItem: () => {} },
    matchMedia: () => ({ matches: false }),
    location,
    Option: class {
      constructor(label, value, defaultSelected, selected) {
        Object.assign(this, { label, value, selected });
      }
    },
    navigator: { platform, userAgent: platform },
    window: { HARNESS_LOGOS: { apple: '<svg ></svg>', windows: '<svg ></svg>', linux: '<svg ></svg>', github: '<svg ></svg>' } },
    ArchiveBanner: {
      html: () => '',
      mount: () => {},
      theme: { get: () => null, set: () => {} },
    },
    document: {
      createElement(tag) {
        assert.equal(tag, 'select');
        return {
          options: [], setAttribute() {},
          add(option) {
            this.options.push(option);
            if (option.selected) this.value = option.value;
          },
        };
      },
      documentElement: { lang: 'en', style: {}, dataset: {} },
      body: { dataset: { page: 'b' }, className: '' },
      currentScript: { src: 'https://www.lmms-lab.com/agent/ghost.js?v=17' },
      title: '',
      querySelector(sel) {
        if (sel === '#app') return appEl;
        if (sel === '.ar-masthead') return mastheadEl;
        return null;
      },
      querySelectorAll(sel) {
        if (sel === '.ar-masthead [data-ar-lang]') {
          return ['desktop', 'mobile'].map(className => ({
            className, replaceWith(select) { selectors.push(select); },
          }));
        }
        if (sel === '[data-download]') return downloadLinks;
        if (sel === '[data-release-link]') return releaseLinks;
        return [];
      },
      getElementById: () => null,
    },
  };
  const msg = await vm.runInNewContext(source, context, { filename: 'ghost.js' });
  return { selectors, location, msg, downloadLinks, releaseLinks, appEl, storage };
}

test('ghost.js upgrades download links and preview badge from latest GitHub release and caches', async () => {
  let fetches = 0;
  const payload = {
    tag_name: 'v0.91.0',
    html_url: 'https://github.com/EvolvingLMMs-Lab/the-harness/releases/tag/v0.91.0',
    assets: [
      { name: 'The.Harness_0.91.0_aarch64.dmg', browser_download_url: 'https://github.com/EvolvingLMMs-Lab/the-harness/releases/download/v0.91.0/The.Harness_0.91.0_aarch64.dmg' },
      { name: 'The.Harness_0.91.0_x64-setup.exe', browser_download_url: 'https://github.com/EvolvingLMMs-Lab/the-harness/releases/download/v0.91.0/The.Harness_0.91.0_x64-setup.exe' },
      { name: 'The.Harness_0.91.0_amd64.AppImage', browser_download_url: 'https://github.com/EvolvingLMMs-Lab/the-harness/releases/download/v0.91.0/The.Harness_0.91.0_amd64.AppImage' },
    ],
  };
  const storage = new Map();
  const fetchImpl = async () => {
    fetches += 1;
    return { ok: true, json: async () => payload };
  };

  const first = await runGhost({ platform: 'MacIntel', search: '?lang=zh', fetchImpl, storage });
  await new Promise((r) => setImmediate(r));
  assert.equal(fetches, 1);
  assert.equal(first.downloadLinks[0].href, payload.assets[0].browser_download_url);
  assert.equal(first.releaseLinks[0].href, payload.html_url);
  assert.equal(first.releaseLinks[0].textContent, '预览版 0.91.0');

  // Second visit within TTL uses sessionStorage cache with zero extra API calls
  const second = await runGhost({ platform: 'Win32', search: '', fetchImpl, storage });
  await new Promise((r) => setImmediate(r));
  assert.equal(fetches, 1);
  assert.equal(second.downloadLinks[0].href, payload.assets[1].browser_download_url);
  assert.equal(second.releaseLinks[0].textContent, 'PREVIEW 0.91.0');
});

test('ghost.js keeps fallback version while platform installer is still uploading (notarization window)', async () => {
  const partialPayload = {
    tag_name: 'v0.91.0',
    html_url: 'https://github.com/EvolvingLMMs-Lab/the-harness/releases/tag/v0.91.0',
    assets: [
      { name: 'The.Harness_0.91.0_x64-setup.exe', browser_download_url: 'https://github.com/EvolvingLMMs-Lab/the-harness/releases/download/v0.91.0/The.Harness_0.91.0_x64-setup.exe' },
    ],
  };
  const fetchImpl = async () => ({ ok: true, json: async () => partialPayload });

  // macOS installer missing -> stays on the bundled fallback instead of 404ing
  const mac = await runGhost({ platform: 'MacIntel', fetchImpl });
  await new Promise((r) => setImmediate(r));
  assert.equal(mac.downloadLinks[0].href, installer);
  assert.equal(mac.releaseLinks[0].textContent, '');

  // Windows installer present -> upgrades immediately to 0.91.0
  const win = await runGhost({ platform: 'Win32', fetchImpl });
  await new Promise((r) => setImmediate(r));
  assert.equal(win.downloadLinks[0].href, partialPayload.assets[0].browser_download_url);
  assert.equal(win.releaseLinks[0].textContent, 'PREVIEW 0.91.0');
});

test('ghost.js ignores untrusted foreign download URLs and fetch failures', async () => {
  const evilPayload = {
    tag_name: 'v0.99.0',
    html_url: 'https://evil.example/releases/v0.99.0',
    assets: [
      { name: 'The.Harness_0.99.0_aarch64.dmg', browser_download_url: 'https://evil.example/malware.dmg' },
    ],
  };
  const res = await runGhost({
    platform: 'MacIntel',
    fetchImpl: async () => ({ ok: true, json: async () => evilPayload }),
  });
  await new Promise((r) => setImmediate(r));
  assert.equal(res.downloadLinks[0].href, installer);
  assert.equal(res.releaseLinks[0].textContent, '');
});

test('both official catalogs cover the homepage and life section', () => {
  const en = catalog('en');
  const zh = catalog('zh');
  const life = fs.readFileSync(path.join(path.dirname(GHOST_JS), 'b/life.js'), 'utf8');
  for (const [, key] of (SOURCE + life).matchAll(/msg\('([^']+)'\)/g)) {
    assert.equal(typeof en[key], 'string', key);
    assert.equal(typeof zh[key], 'string', key);
  }
});

test('partial and unavailable community catalogs fall back to English', async () => {
  const source = SOURCE.replace("languages = {", "languages = { ja: '日本語',");
  const options = { source, search: '?lang=ja', fetchImpl: async () => ({ ok: false }) };
  const partial = await runGhost({ ...options, community: { documentation: 'ドキュメント' } });
  assert.equal(partial.msg('documentation'), 'ドキュメント');
  assert.equal(partial.msg('faq.intro'), catalog('en')['faq.intro']);
  assert.match(partial.appEl.innerHTML, /posts\/\?lang=ja/);
  const missing = await runGhost(options);
  assert.equal(missing.msg('documentation'), 'Documentation');
  const unknown = await runGhost({ ...options, search: '?lang=constructor' });
  assert.doesNotMatch(unknown.appEl.innerHTML, /lang=constructor/);
});

test('both selectors preserve theme and fragment and omit the English query', async () => {
  const { selectors, location } = await runGhost({ search: '?lang=zh&theme=dark', fetchImpl: async () => ({ ok: false }) });
  assert.deepEqual(selectors.map(select => select.className), ['desktop', 'mobile']);
  for (const select of selectors) {
    assert.equal(select.value, 'zh');
    select.value = 'en';
    select.onchange();
    assert.equal(location.href, 'https://www.lmms-lab.com/agent/?theme=dark#faq');
  }
});
