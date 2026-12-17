/* Ghost Bot pages: four homepage options, the posts page and the FAQ page.
   Styling comes only from the shared LMMs-Lab archive standard (archive.css) and the
   Harness homepage (style.css, home.css); this file adds content and behaviour, no styles. */
window.ghostReady = (async () => {
const params = new URLSearchParams(location.search);
const page = document.body.dataset.page;
// The folder these pages live in, from this script's own address (/ghost/ here, /agent/ on the
// lab site). A host that serves the folder at its root (agent.lmms-lab.com) links from '/'.
const base = new URL('.', document.currentScript.src).pathname;
const root = location.pathname.startsWith(base) ? base : '/';
// Register a language here and add locales/<code>.json. Community catalogs may omit keys.
const languages = { en: 'English', zh: '简体中文' };
const requested = params.get('lang');
const language = requested && Object.hasOwn(languages, requested) ? requested : 'en';
const zh = language === 'zh';
document.documentElement.lang = zh ? 'zh-CN' : language;
const load = async code => {
  const response = await fetch(base + 'locales/' + code + '.json');
  if (!response.ok) throw new Error('Cannot load language: ' + code);
  return response.json();
};
const [english, messages] = await Promise.all([
  load('en'), language === 'en' ? {} : load(language).catch(() => ({})),
]);
const msg = key => typeof messages?.[key] === 'string' ? messages[key] : english[key];
const href = path => root + path + (language === 'en' ? '' : '?lang=' + language);
const repo = 'https://github.com/EvolvingLMMs-Lab/the-harness';
const latestApi = 'https://api.github.com/repos/EvolvingLMMs-Lab/the-harness/releases/latest';
const releaseCacheKey = 'ghost-latest-release-v1';
const releaseCacheTtl = 5 * 60 * 1000;
// Fallback Preview release version (live pages upgrade automatically from GitHub's latest release API
// once the visitor's platform installer asset is published, so patch/minor releases need no site redeploy).
const version = '0.93.0';
const releases = `${repo}/releases/tag/v${version}`;
const asset = file => `${repo}/releases/download/v${version}/${file}`;
const platforms = [
  {id: 'mac', name: 'macOS', logo: 'apple', file: `The.Harness_${version}_aarch64.dmg`, suffix: '_aarch64.dmg', note: msg('appleSilicon')},
  {id: 'windows', name: 'Windows', logo: 'windows', file: `The.Harness_${version}_x64-setup.exe`, suffix: '_x64-setup.exe', note: '.exe · .msi'},
  {id: 'linux', name: 'Linux', logo: 'linux', file: `The.Harness_${version}_amd64.AppImage`, suffix: '_amd64.AppImage', note: '.AppImage · .deb'},
];
const detectOS = () => { const p = ((navigator.userAgentData && navigator.userAgentData.platform) || navigator.platform || navigator.userAgent).toLowerCase(); return p.includes('win') ? 'windows' : p.includes('linux') || p.includes('x11') ? 'linux' : 'mac'; };
const harness = 'https://harness.lmms-lab.com/';
const docs = harness + (zh ? 'docs/zh-cn/' : 'docs/');
const ext = 'target="_blank" rel="noopener"';
const arrow = '<span aria-hidden="true">↗</span>';
const overlay = '<div class="archive-overlay" aria-hidden="true"><span class="archive-scan"></span><span class="archive-axis"></span><span class="archive-register"></span><span class="archive-barcode"></span><span class="archive-index"><i></i><i></i><i></i><i></i></span></div>';
const frame = '<span class="ar-frame" aria-hidden="true"><span class="ar-frame-scan"></span><span class="ar-frame-register"></span><span class="ar-frame-tick"></span></span>';
const capture = '<span class="ar-capture" aria-hidden="true"><i></i><i></i><i></i><i></i></span>';
const rail = n => `<span class="ar-rail" aria-hidden="true">${[0, 1, 2].map(i => `<i${i === n ? ' class="on"' : ''}></i>`).join('')}</span>`;
const logo = key => (window.HARNESS_LOGOS || {})[key] || '';

/* ── Content ── */
const firstMessage = msg('firstMessage');
const activity = [
  ['09:41', msg('activity.read'), ''],
  ['09:41', msg('activity.run'), msg('activity.failed')],
  ['09:43', msg('activity.fix'), ''],
  ['09:44', msg('activity.retry'), msg('activity.passed')],
];
const scenarios = [
  {title: msg('firstLaunch'), video: msg('firstLaunch'),
   text: msg('firstLaunchDescription')},
  {title: msg('projectMaintenance'), video: msg('repoVideo'),
   text: msg('maintenanceDescription')},
  {title: msg('background'), video: msg('reactionVideo'),
   text: msg('backgroundDescription')},
  {title: msg('idleTime'), video: msg('skillVideo'),
   text: msg('idleDescription')},
];
const authority = [
  [msg('workspace'), msg('workspaceDescription')],
  [msg('approval'), msg('approvalDescription')],
  [msg('sharedSpaces'), msg('sharedSpacesDescription')],
  [msg('autonomy'), msg('autonomyDescription')],
  [msg('audit'), msg('auditDescription')],
];
const limits = [
  [msg('permissions'), msg('permissionsDescription')],
  [msg('desktopYield'), msg('desktopYieldDescription')],
  [msg('budget'), msg('budgetDescription')],
  [msg('untrustedText'), msg('untrustedTextDescription')],
];
const works = [
  [msg('localService'), msg('localServiceDescription')],
  [msg('localTree'), msg('localTreeDescription')],
  [msg('gitSkills'), msg('gitSkillsDescription')],
  [msg('portableIdentity'), msg('portableIdentityDescription')],
];
const layers = [
  [0, msg('onDemand'), msg('languageModel'), msg('languageModelDescription')],
  [1, msg('verifiedScripts'), msg('policies'), msg('policiesDescription')],
  [2, msg('alwaysOn'), msg('reactionTree'), msg('reactionTreeDescription')],
  [3, msg('boundary'), msg('safetyLayer'), msg('safetyLayerDescription')],
];
const compare = [
  [msg('operatingModel'), msg('personalModel'), msg('autonomousModel')],
  [msg('betweenTasks'), msg('personalIdle'), msg('autonomousIdle')],
  [msg('accumulated'), msg('personalHistory'), msg('autonomousHistory')],
  [msg('authority'), msg('personalAuthority'), msg('autonomousAuthority')],
  [msg('identity'), msg('personalIdentity'), msg('autonomousIdentity')],
];
// "What is an autonomous agent?" is answered by the Agent Automaton post on sihanxu.me, in the page's language.
const automaton = zh ? 'https://sihanxu.me/agent-automaton/zh.html' : 'https://sihanxu.me/agent-automaton';
const postHref = p => p.soon ? 'href="#"' : p.url ? `href="${p.url}" ${ext}` : `href="${href('posts/')}"`;
const posts = [
  {slug: 'introducing-ghost-bot', date: '2026-12', tag: msg('announcement'),
   title: msg('announcementTitle'),
   text: msg('announcementSummary')},
  {slug: 'what-is-an-autonomous-agent', url: automaton, date: '2026-12', tag: msg('concept'),
   title: msg('conceptTitle'),
   text: msg('conceptSummary')},
];
const faq = [
  [msg('faq.intro'), msg('faq.introAnswer')],
  [msg('faq.free'), msg('faq.freeAnswer')],
  [msg('faq.models'), msg('faq.modelsAnswer')],
  [msg('faq.authority'), msg('faq.authorityAnswer')],
  [msg('faq.cost'), msg('faq.costAnswer')],
  [msg('faq.online'), msg('faq.onlineAnswer')],
  [msg('faq.storage'), msg('faq.storageAnswer')],
  [msg('faq.pause'), msg('faq.pauseAnswer')],
];

/* ── Pieces ── */
// The Ghost Bot soul mark, the same path the app draws its avatars with (packages/app/ui/static/js/avatars.js).
const soulPath = 'M41.50 56.74 A26.5 26.5 0 1 1 48.69 52.58 C48.61 52.70 48.24 53.13 48.20 53.26 C48.16 53.40 47.65 53.66 48.46 53.41 C49.26 53.16 52.04 52.05 53.05 51.76 C54.07 51.46 54.10 51.62 54.55 51.66 C54.99 51.70 55.38 51.84 55.72 51.99 C56.06 52.14 56.31 52.33 56.58 52.58 C56.84 52.82 56.85 52.61 57.31 53.48 C57.76 54.34 58.95 57.04 59.28 57.75 C59.10 57.65 58.78 57.62 58.22 57.11 C57.66 56.60 56.46 55.18 55.94 54.71 C55.41 54.24 55.47 54.28 55.08 54.30 C54.69 54.32 54.56 54.24 53.58 54.82 C52.61 55.40 50.25 57.18 49.20 57.79 C48.15 58.41 47.96 58.41 47.28 58.51 C46.60 58.61 45.93 58.68 45.14 58.40 C44.36 58.12 43.19 57.10 42.58 56.83 C41.97 56.55 41.68 56.75 41.50 56.74 Z M23.4 23.2 A1.6 1.6 0 0 1 25.0 24.8 V37.2 A1.6 1.6 0 0 1 23.4 38.8 A1.6 1.6 0 0 1 21.8 37.2 V24.8 A1.6 1.6 0 0 1 23.4 23.2 Z M40.6 23.2 A1.6 1.6 0 0 1 42.2 24.8 V37.2 A1.6 1.6 0 0 1 40.6 38.8 A1.6 1.6 0 0 1 39.0 37.2 V24.8 A1.6 1.6 0 0 1 40.6 23.2 Z';
const ghostMark = `<svg viewBox="0 0 64 64" width="22" height="22" aria-hidden="true"><path fill-rule="evenodd" fill="currentColor" d="${soulPath}"/></svg>`;
const osIcon = key => logo(key).replace('<svg ', '<svg width="18" height="18" ');
const download = () => `<a class="ar-btn ar-btn--hero" data-download href="${releases}" ${ext} style="gap:16px;min-width:0"><span class="os" style="display:inline-flex">${osIcon('apple')}</span><span data-download-label>${msg('downloadMac')}</span> <span aria-hidden="true">↓</span></a><a class="ar-btn ar-btn--hero plain" href="${repo}" ${ext}>${logo('github')}${msg('github')}</a>`;
const readPost = () => `<a class="ar-link" href="${href('posts/')}">${msg('readAnnouncement')} <span>${arrow}</span></a>`;
const kicker = `<p class="ar-meta">THE HARNESS AGENT · ${msg('autonomousAgent')}</p>`;
const head = (title, n, lead = '') => `<div class="ar-section-head"><h2 class="ar-h2">${title}</h2>${rail(n)}</div>${lead ? `<p class="section-lead">${lead}</p>` : ''}`;

const videoPanel = (s, i) => `<div class="ar-panel ar-panel--md" style="padding:18px">${frame}<div class="ar-screen" style="display:flex;flex-direction:column;justify-content:space-between;padding:24px 28px">${capture}<span class="ar-barcode" aria-hidden="true"></span><p class="ar-meta">${msg('video')} ${i + 1} · ${s.video}</p><h3 class="ar-h3" style="margin:0;max-width:80%">${s.title}</h3><p class="ar-meta">${msg('upcoming')}</p></div></div>`;

const chat = () => `<div class="ar-panel" style="padding:30px 34px 30px 26px">${frame}<div style="position:relative;z-index:3;display:flex;flex-direction:column;gap:18px;min-height:430px">
<div class="ar-meta" style="display:flex;justify-content:space-between;border-bottom:1px solid var(--ar-line);padding-bottom:12px"><span>GHOST BOT · ${msg('main')}</span><span style="color:var(--ar-accent)">● ${msg('awake')}</span></div>
<div style="display:flex;gap:14px;align-items:flex-start"><span class="ar-plate" style="flex:none;width:38px;height:38px;display:grid;place-items:center;color:var(--ar-accent)">${ghostMark}</span><div class="ar-plate" style="padding:14px 16px 22px;flex:1"><p class="ar-copy" style="color:var(--ar-fg);font-size:15px;line-height:1.7" data-type="${firstMessage.replace(/"/g, '&quot;')}"></p></div></div>
<div style="margin-left:52px">${activity.map(([t, what, result]) => `<div class="ar-record ar-meta" data-step style="display:grid;grid-template-columns:52px 1fr auto;gap:10px;padding:9px 0;opacity:0;transition:opacity .5s"><span>${t}</span><span style="color:var(--ar-fg)">${what}</span><span style="color:${/fail|失败/.test(result) ? 'var(--ar-magenta)' : 'var(--ar-accent)'};padding-right:72px">${result}</span></div>`).join('')}</div>
<div class="ar-plate ar-meta" style="margin-top:auto;padding:13px 16px 20px;display:flex;justify-content:space-between"><span>${msg('message')}</span><span style="color:var(--ar-magenta)">${msg('noMessage')}</span></div>
</div></div>`;

const scenarioTabs = () => `<div class="ar-tabs" role="tablist" aria-label="${msg('scenes')}">${scenarios.map((s, i) => `<button type="button" class="ar-tab" role="tab" id="scene-tab-${i}" aria-controls="scene-${i}" aria-selected="${i === 0}" tabindex="${i ? -1 : 0}" data-scene="${i}">${s.title}</button>`).join('')}</div>${scenarios.map((s, i) => `<div class="ar-feature" role="tabpanel" id="scene-${i}" aria-labelledby="scene-tab-${i}"${i ? ' style="display:none"' : ''}><div class="ar-block"><h3 class="ar-h3">${s.title}</h3><p class="ar-copy">${s.text}</p></div>${videoPanel(s, i)}</div>`).join('')}`;
const scenarioRows = () => `<div style="display:flex;flex-direction:column;gap:90px">${scenarios.map((s, i) => `<div class="ar-feature${i % 2 ? ' ar-feature--reverse' : ''}">${i % 2 ? videoPanel(s, i) : ''}<div class="ar-block"><p class="ar-meta" style="color:var(--ar-magenta);margin-bottom:12px">0${i + 1}</p><h3 class="ar-h3">${s.title}</h3><p class="ar-copy">${s.text}</p></div>${i % 2 ? '' : videoPanel(s, i)}</div>`).join('')}</div>`;
const scenarioGrid = () => `<div class="ar-grid" style="--ar-columns:2;gap:44px 34px">${scenarios.map((s, i) => `<div>${videoPanel(s, i)}<div style="margin-top:30px"><h3 class="ar-h4">${s.title}</h3><p class="ar-copy" style="margin-top:10px;font-size:15px">${s.text}</p></div></div>`).join('')}</div>`;

const recordList = (items, accent) => `<div>${items.map(([t, d]) => `<div class="ar-record" style="padding:20px 80px 22px 0"><h3 class="ar-h4"${accent ? ` style="color:${accent}"` : ''}>${t}</h3><p class="ar-copy" style="font-size:14px;margin-top:6px">${d}</p></div>`).join('')}</div>`;
const authoritySection = n => `<section class="ar-section" id="authority">${head(msg('authorityAndSafety'), n, msg('authoritySummary'))}<div class="ar-feature ar-feature--reverse" style="align-items:start">${recordList(authority)}<div><p class="ar-meta" style="margin-bottom:14px">${msg('limits')}</p>${recordList(limits, 'var(--ar-magenta)')}</div></div></section>`;

const worksCards = () => `<div class="ar-grid">${works.map(([t, d]) => `<article class="ar-card ar-panel--sm" style="background:var(--ar-surface)"><div class="ar-card-body"><h3 class="ar-h4">${t}</h3><p class="ar-copy" style="font-size:14px">${d}</p></div></article>`).join('')}</div>`;
const layerCards = () => `<div class="home-layer-grid">${layers.map(([n, when, t, d]) => `<article class="layer-card${n === 2 ? ' layer-reflex' : ''}"><div data-home-figure="${n}"></div><span class="layer-when">${when}</span><h3>${t}</h3><p>${d}</p></article>`).join('')}</div>`;

const compareTable = () => `<div role="table" aria-label="${msg('comparison')}"><div role="row" class="ar-meta" style="display:grid;grid-template-columns:1fr 1.2fr 1.4fr;gap:24px;padding:0 0 12px"><span role="columnheader"></span><span role="columnheader">PERSONAL AGENT</span><span role="columnheader" style="color:var(--ar-accent)">AUTONOMOUS AGENT · GHOST BOT</span></div>${compare.map(([k, a, b]) => `<div role="row" class="ar-record" style="display:grid;grid-template-columns:1fr 1.2fr 1.4fr;gap:24px;padding:18px 80px 18px 0"><span role="rowheader" class="ar-h4" style="font-size:16px">${k}</span><span role="cell" class="ar-copy" style="font-size:14px;margin:0">${a}</span><span role="cell" class="ar-copy" style="font-size:14px;margin:0;color:var(--ar-fg)">${b}</span></div>`).join('')}</div>`;

const postCard = p => `<a class="ar-card ar-panel--sm" style="background:${p.soon ? 'transparent' : 'var(--ar-surface)'};${p.soon ? 'box-shadow:none;border:1px dashed var(--ar-line)' : ''}" ${postHref(p)}${p.soon ? ' aria-disabled="true"' : ''}><div class="ar-card-body" style="gap:14px"><p class="ar-meta" style="display:flex;justify-content:space-between"><span>${p.tag}</span><span>${p.date}</span></p><h3 class="ar-h4" style="font-size:22px${p.soon ? ';color:var(--ar-muted)' : ''}">${p.title}</h3><p class="ar-copy" style="font-size:14px">${p.text}</p></div></a>`;
const postsSection = n => `<section class="ar-section" id="posts">${head(msg('posts'), n)}<div class="ar-grid" style="--ar-columns:2">${posts.map(postCard).join('')}</div><a class="ar-link ar-link--accent" style="margin-top:22px" href="${href('posts/')}">${msg('allPosts')} <span>${arrow}</span></a></section>`;
const postList = () => `<div>${posts.map(p => `<a class="ar-record" style="display:grid;grid-template-columns:150px 1fr;gap:28px;padding:26px 90px 28px 0" ${postHref(p)}><span class="ar-meta">${p.date}<br>${p.tag}</span><span><span class="ar-h3" style="display:block;margin:0 0 8px${p.soon ? ';color:var(--ar-muted)' : ''}">${p.title}</span><span class="ar-copy" style="display:block;font-size:15px">${p.text}</span></span></a>`).join('')}</div>`;

const faqList = (items = faq) => `<div>${items.map(([q, a]) => `<details class="ar-record" style="padding:0 80px 0 0"><summary class="ar-h4" style="cursor:pointer;padding:22px 0;list-style-position:outside">${q}</summary><p class="ar-copy" style="padding:0 0 24px;max-width:760px">${a}</p></details>`).join('')}</div>`;
const faqSection = (n, split) => `<section class="ar-section" id="faq">${head(msg('faq'), n)}${split ? `<div class="ar-grid" style="--ar-columns:2;gap:0 56px">${faqList(faq.slice(0, 4))}${faqList(faq.slice(4))}</div>` : faqList(faq.slice(0, 6))}<a class="ar-link ar-link--accent" style="margin-top:22px" href="${href('faq/')}">${msg('allQuestions')} <span>${arrow}</span></a></section>`;

const ctaSection = () => `<section class="ar-section"><div class="ar-panel" style="padding:56px 60px 60px">${frame}<div class="ar-hero" style="min-height:0;padding:0;position:relative;z-index:3"><div><h2 class="ar-h2">${msg('install')}</h2><p class="ar-tagline" style="font-size:22px">${msg('takeover')}</p></div><div class="ar-actions" style="margin-top:0;justify-content:flex-end">${download()}</div></div></div></section>`;

const footer = `<footer class="wrap"><a class="lab-logo" href="https://lmms-lab.com/" ${ext}><img src="/assets/logo-neon.png" alt="LMMS Lab"></a><span>Ghost Bot · The Harness Agent</span><div style="flex-wrap:wrap"><a href="${href('posts/')}">${msg('posts')}</a><a href="${href('faq/')}">${msg('faq')}</a><a href="${docs}">${msg('documentation')}</a><a href="${repo}" ${ext}>GitHub</a><a href="${harness}">The Harness</a><a href="#">${msg('backToTop')}</a></div></footer>`;

/* ── Pages ── */
const heroCopy = tagline => `<div>${kicker}<h1 class="ar-h1" style="margin-top:14px">Ghost Bot</h1><p class="ar-tagline">${tagline}</p><div class="ar-actions" style="margin-top:36px">${download()}${readPost()}</div></div>`;

const pages = {
  // A · The first message: the hero is the conversation Ghost Bot opens.
  a: () => `<section class="ar-hero">${heroCopy(msg('waiting'))}<div class="ar-hero-side">${chat()}</div></section>
<section class="ar-section" id="life">${head(msg('life'), 0)}${scenarioTabs()}</section>
${authoritySection(1)}
<section class="ar-section">${head(msg('howItWorks'), 2)}${worksCards()}</section>
${postsSection(0)}${faqSection(1)}${ctaSection()}`,

  // B · Single full-width 24-hour demo, statement, Features, FAQ.
  b: () => {
    const features = [
      [msg('feature.events'), msg('feature.eventsBody')],
      [msg('feature.growth'), msg('feature.growthBody')],
      [msg('feature.identity'), msg('feature.identityBody')],
      [msg('feature.boundaries'), msg('feature.boundariesBody')],
      [msg('feature.safety'), msg('feature.safetyBody')],
      [msg('feature.models'), msg('feature.modelsBody')],
    ];
    // Two ways out of Ghost Bot: an agent it talks to, which does its own work, and a model it calls.
    const node = (name, line, cls = '') => `<div class="how-node ${cls}"><b>${name}</b><span>${line}</span></div>`;
    const wire = label => `<div class="how-wire"><span>${label}</span><i aria-hidden="true"></i></div>`;
    return `<div class="gb-b">
<section class="hero"><div class="mark" aria-hidden="true"><svg viewBox="0 0 64 64"><path fill-rule="evenodd" fill="currentColor" d="${soulPath}"/></svg></div>
<h1 class="ar-h1">Ghost Bot</h1>
<p class="ar-tagline">${msg('stronger')}</p>
<div class="hero-cta">${download()}</div>
<p class="alt ar-meta">THE HARNESS AGENT · <a data-release-link href="${releases}" ${ext}>${msg('previewVersion').replace('{version}', version)}</a> · ${msg('free')}</p>
<div class="demo-wrap"><figure class="ar-panel window app-frame"><video data-stronger muted loop playsinline preload="metadata" aria-label="${msg('strongerTitle')}"></video></figure></div></section>
<section class="models"><p class="ar-meta">${msg('worksWith')}</p><ul>${[['claudecode', 'Claude Code'], ['codex', 'Codex'], ['gemini', 'Antigravity'], ['openrouter', 'OpenRouter'], ['openai', 'OpenAI'], ['claude', 'Anthropic'], ['deepseek', 'DeepSeek'], ['qwen', 'Qwen'], ['ollama', 'Ollama']].map(([k, n]) => `<li>${logo(k)}${n}</li>`).join('')}</ul></section>
<section class="statement"><p class="ar-h2 life-title">${msg('introduction')}</p><a class="ar-link ar-link--accent" href="${automaton}" ${ext}>${msg('conceptTitle')} <span>${arrow}</span></a></section>
<section class="life-mid" data-life-mid aria-label="${msg('capabilities')}"></section>
<section class="statement"><p class="ar-h2 life-title"><span class="muted">${msg('personalAgent')}</span><br>${msg('lifeTitle')}</p><a class="ar-link ar-link--accent" href="${automaton}" ${ext}>${msg('conceptTitle')} <span>${arrow}</span></a></section>
<section id="features"><div class="head"><h2 class="ar-h2">${msg('features')}</h2>${rail(0)}</div><div class="features-grid">${features.map(([title, line], i) => `<div class="ar-record"><p class="feat-num">0${i + 1}</p><h3 class="ar-h4">${title}</h3><p class="ar-copy">${line}</p></div>`).join('')}</div></section>
<section id="how"><div class="head"><h2 class="ar-h2">${msg('howItWorks')}</h2>${rail(1)}</div>
<p class="ar-copy how-lead">${msg('compatibility')}</p>
<div class="how-map">${node('Ghost Bot', msg('capabilitiesList'), 'self')}<div class="how-lane">${wire('ACP')}${node(msg('yourAgent'), 'Claude Code · Codex · Antigravity', 'agent')}${wire('')}${node(msg('service'), msg('signIn'), 'far')}</div><div class="how-lane">${wire('API')}${node(msg('model'), msg('modelSource'), 'far')}</div></div>
<p class="ar-meta how-terms">${msg('modelChoice')}</p></section>
<section id="faq" class="faq"><h2 class="ar-h2">${msg('faq')}</h2>${faq.slice(0, 6).map(([q, a]) => `<details class="ar-record"><summary class="ar-h4">${q}</summary><p class="ar-copy">${a}</p></details>`).join('')}</section>
<section class="close"><div class="mark small" aria-hidden="true"><svg viewBox="0 0 64 64"><path fill-rule="evenodd" fill="currentColor" d="${soulPath}"/></svg></div><h2 class="ar-h2">${msg('sayHello')}</h2><div class="hero-cta">${download()}</div></section>
</div>`;
  },

  // C · The mechanism: the Harness four-layer figure in the hero, a passive / active split, the layers.
  c: () => `<section class="ar-hero">${heroCopy(msg('lifeHeadline'))}<div class="ar-hero-side"><div class="archive-panel hero-stack">${overlay}<div data-home-figure="-1" aria-label="${msg('layersTitle')}"></div></div></div></section>
<section class="ar-section">${head(msg('triggers'), 0)}<div class="ar-grid" style="--ar-columns:2;gap:0">${[[msg('external'), msg('externalDescription')], [msg('internal'), msg('internalDescription')]].map(([t, d], i) => `<div class="ar-record" style="padding:30px ${i ? '0 34px 34px' : '34px 34px 0'};${i ? 'border-left:1px solid var(--ar-line)' : ''}"><p class="ar-meta" style="color:${i ? 'var(--ar-magenta)' : 'var(--ar-accent)'}">${i ? msg('active') : msg('passive')}</p><h3 class="ar-h3" style="margin-top:12px">${t}</h3><p class="ar-copy">${d}</p></div>`).join('')}</div></section>
<section class="ar-section" id="life">${head(msg('life'), 1)}${scenarioGrid()}</section>
<section class="ar-section">${head(msg('layers'), 2, msg('runtime'))}${layerCards()}</section>
${authoritySection(0)}
<section class="ar-section">${head(msg('comparisonTitle'), 1)}${compareTable()}</section>
${postsSection(2)}${faqSection(0)}${ctaSection()}`,

  // D · The statement: one column, numbered cards, posts as a list.
  d: () => `<section class="ar-section" style="padding-block:90px 70px">${kicker}<h1 class="ar-h1" style="margin-top:22px"><span style="color:var(--ar-muted)">${msg('personalAgent')}</span><br>${msg('lifeAccent')}</h1><div class="ar-actions" style="margin-top:48px">${download()}${readPost()}</div></section>
<section class="ar-section">${head(msg('meaning'), 0)}<div class="ar-grid" style="--ar-columns:3;gap:34px">${[...scenarios.map(s => [s.title, s.text]), ...works.slice(1, 3)].map(([t, d], i) => `<article class="ar-card ar-panel--sm" style="background:var(--ar-surface)"><div class="ar-card-body"><p class="ar-meta" style="color:var(--ar-magenta)">#${i + 1}</p><h3 class="ar-h4">${t}</h3><p class="ar-copy" style="font-size:14px">${d}</p></div></article>`).join('')}</div></section>
<section class="ar-section">${head(msg('seeIt'), 1)}${videoPanel({title: msg('dayTitle'), video: msg('daySummary')}, 0)}</section>
${authoritySection(2)}
<section class="ar-section" id="posts">${head(msg('posts'), 0)}${postList()}<a class="ar-link ar-link--accent" style="margin-top:22px" href="${href('posts/')}">${msg('allPosts')} <span>${arrow}</span></a></section>
${faqSection(1)}${ctaSection()}`,

  posts: () => `<section class="ar-section" style="padding-block:80px 30px">${kicker}<h1 class="ar-h1" style="margin-top:14px">${msg('posts')}</h1></section><section class="ar-section" style="padding-top:0">${postList()}</section>`,
  faq: () => `<section class="ar-section" style="padding-block:80px 30px">${kicker}<h1 class="ar-h1" style="margin-top:14px">${msg('faq')}</h1></section><section class="ar-section" style="padding-top:0">${faqList()}</section>${ctaSection()}`,

  index: () => `<section class="ar-section" style="padding-block:80px 40px">${kicker}<h1 class="ar-h1" style="margin-top:14px">${msg('options')}</h1></section><section class="ar-section" style="padding-top:0"><div class="ar-grid" style="--ar-columns:2;gap:34px">${[
    ['a', msg('optionA'), msg('optionADescription')],
    ['b', msg('optionB'), msg('optionBDescription')],
    ['c', msg('optionC'), msg('optionCDescription')],
    ['d', msg('optionD'), msg('optionDDescription')],
    ['posts', msg('postsPage'), msg('postsDescription')],
    ['faq', msg('faqPage'), msg('faqDescription')],
  ].map(([k, t, d]) => `<a class="ar-card ar-panel--sm" style="background:var(--ar-surface)" href="${href(k + '/')}"><div class="ar-card-body"><h3 class="ar-h4">${t}</h3><p class="ar-copy" style="font-size:14px">${d}</p></div></a>`).join('')}</div></section>`,
};

document.querySelector('#app').innerHTML = `<header class="ar-masthead">${ArchiveBanner.html({origin: 'https://www.lmms-lab.com', locale: zh ? 'zh' : 'en', github: repo})}</header><main class="home-content ar-wrap">${(pages[page] || pages.index)()}</main>${footer}`;
for (const link of document.querySelectorAll('.ar-masthead [data-ar-lang]')) {
  const select = document.createElement('select');
  select.className = link.className;
  select.setAttribute('aria-label', msg('language'));
  for (const [code, label] of Object.entries(languages)) {
    const option = new Option(label, code, false, code === language);
    option.lang = code === 'zh' ? 'zh-CN' : code;
    select.add(option);
  }
  select.onchange = () => {
    const url = new URL(location.href);
    if (select.value === 'en') url.searchParams.delete('lang');
    else url.searchParams.set('lang', select.value);
    location.assign(url);
  };
  link.replaceWith(select);
}
document.title = `Ghost Bot — ${page === 'posts' ? msg('posts') : page === 'faq' ? msg('faq') : 'The Harness Agent'}`;

/* ── Behaviour ── */
const systemTheme = () => matchMedia('(prefers-color-scheme: light)').matches ? 'day' : 'night';
const readTheme = () => { const q = params.get('theme'); if (q === 'light' || q === 'dark') return q === 'light' ? 'day' : 'night'; try { const shared = ArchiveBanner.theme.get(); const own = localStorage.getItem('starlight-theme'); const v = shared || own; if (v) return v === 'light' ? 'day' : v === 'dark' ? 'night' : systemTheme(); } catch {} return systemTheme(); };
let theme = readTheme();
// The short has a black-background cut for the light page and the original light cut for the dark page;
// switching the theme swaps it in place and keeps it playing if it was.
const syncShort = () => {
  const v = document.querySelector('[data-stronger]');
  const name = `${root}demo/stronger${theme === 'day' ? '.dark' : ''}.${zh ? 'zh' : 'en'}`;
  if (!v || v.dataset.cut === name) return;
  const playing = !v.paused;
  v.dataset.cut = name; v.poster = `${name}.jpg`; v.src = `${name}.mp4`;
  if (playing) v.play().catch(() => {});
};
const applyTheme = (next, persist) => { theme = next; document.body.className = next === 'day' ? 'pearl' : 'midnight'; document.documentElement.style.colorScheme = next === 'day' ? 'light' : 'dark'; document.documentElement.dataset.theme = next === 'day' ? 'light' : 'dark'; syncShort(); if (persist) { try { localStorage.setItem('starlight-theme', next === 'day' ? 'light' : 'dark'); } catch {} ArchiveBanner.theme.set(next === 'day' ? 'light' : 'dark'); } };
applyTheme(theme);
ArchiveBanner.mount(document.querySelector('.ar-masthead'), {toggleTheme: () => applyTheme(theme === 'day' ? 'night' : 'day', true)});

const tablist = (buttons, select) => buttons.forEach((tab, i) => {
  tab.addEventListener('click', () => select(i));
  tab.addEventListener('keydown', e => { const n = buttons.length; const next = {ArrowRight: (i + 1) % n, ArrowDown: (i + 1) % n, ArrowLeft: (i - 1 + n) % n, ArrowUp: (i - 1 + n) % n, Home: 0, End: n - 1}[e.key]; if (next === undefined) return; e.preventDefault(); select(next); buttons[next].focus(); });
});
const os = platforms.find(p => p.id === detectOS());
document.querySelectorAll('[data-download]').forEach(a => { a.href = asset(os.file); a.title = `${os.name} · ${os.note}`; a.querySelector('.os').innerHTML = osIcon(os.logo); a.querySelector('[data-download-label]').textContent = msg('downloadForPlatform').replace('{platform}', os.name); });
const parseLatestRelease = data => {
  if (!data || typeof data !== 'object') return null;
  const tag = String(data.tag_name || '').trim();
  const ver = tag.replace(/^v/, '');
  if (!/^\d+\.\d+\.\d+/.test(ver)) return null;
  const assets = Array.isArray(data.assets) ? data.assets : [];
  const urls = {};
  for (const p of platforms) {
    const hit = assets.find(a => a && typeof a.name === 'string' && a.name.endsWith(p.suffix)
      && typeof a.browser_download_url === 'string' && a.browser_download_url.startsWith(`${repo}/releases/download/`));
    if (hit) urls[p.id] = hit.browser_download_url;
  }
  if (!Object.keys(urls).length) return null;
  const htmlUrl = typeof data.html_url === 'string' && data.html_url.startsWith(`${repo}/releases/`) ? data.html_url : `${repo}/releases/tag/${tag}`;
  return {version: ver, htmlUrl, urls};
};
const applyLatestRelease = info => {
  if (!info || !info.urls || !info.urls[os.id]) return;
  document.querySelectorAll('[data-download]').forEach(a => { a.href = info.urls[os.id]; });
  document.querySelectorAll('[data-release-link]').forEach(a => {
    a.href = info.htmlUrl;
    a.textContent = msg('previewVersion').replace('{version}', info.version);
  });
};
const loadLatestRelease = () => {
  try {
    const raw = sessionStorage.getItem(releaseCacheKey);
    if (raw) {
      const cached = JSON.parse(raw);
      if (cached && cached.ts && Date.now() - cached.ts < releaseCacheTtl && cached.info) {
        applyLatestRelease(cached.info);
        return;
      }
    }
  } catch {}
  if (typeof fetch !== 'function') return;
  fetch(latestApi, {headers: {Accept: 'application/vnd.github+json'}})
    .then(r => r.ok ? r.json() : null)
    .then(data => {
      const info = parseLatestRelease(data);
      if (!info) return;
      try { sessionStorage.setItem(releaseCacheKey, JSON.stringify({ts: Date.now(), info})); } catch {}
      applyLatestRelease(info);
    })
    .catch(() => {});
};
loadLatestRelease();
// The short plays while it is on screen, from the start each time it comes into view.
const stronger = document.querySelector('[data-stronger]');
if (stronger) {
  if (matchMedia('(prefers-reduced-motion: reduce)').matches) stronger.controls = true;
  else new IntersectionObserver(([e]) => {
    if (e.isIntersecting) { stronger.currentTime = 0; stronger.play().catch(() => { stronger.controls = true; }); }
    else stronger.pause();
  }, {threshold: 0.1}).observe(stronger);
}
const sceneTabs = [...document.querySelectorAll('button[data-scene]')];
tablist(sceneTabs, index => { sceneTabs.forEach((t, i) => { t.setAttribute('aria-selected', String(i === index)); t.tabIndex = i === index ? 0 : -1; document.getElementById(`scene-${i}`).style.display = i === index ? '' : 'none'; }); });

// The first message types itself, then the work it did appears line by line.
const typed = document.querySelector('[data-type]');
if (typed) {
  const text = typed.dataset.type, steps = [...document.querySelectorAll('[data-step]')];
  const reduced = matchMedia('(prefers-reduced-motion: reduce)').matches;
  if (reduced) { typed.textContent = text; steps.forEach(s => s.style.opacity = 1); }
  else {
    let i = 0;
    const tick = () => { typed.textContent = text.slice(0, i += zh ? 1 : 2); if (i < text.length) setTimeout(tick, zh ? 55 : 28); else steps.forEach((s, k) => setTimeout(() => s.style.opacity = 1, 700 + k * 900)); };
    setTimeout(tick, 600);
  }
}
return msg;
})().catch(error => {
  document.querySelector('#app').textContent = error.message;
  throw error;
});
