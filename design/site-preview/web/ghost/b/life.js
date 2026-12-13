/* Between the homepage's two statements: four things Ghost Bot does, one row each. A row is a short
   heading and two lines of text beside one small element in the app's own look (tokens from archive.css).
   The elements keep the app's own structure (calendar, learned page, approval card) and only their key words;
   grey bars stand where an example's text would be.
   Styles are in b.css (.life-mid). ghost.js draws the empty section; this file fills it. */
window.ghostReady.then(msg => {
const host = document.querySelector('[data-life-mid]');
if (!host) return;
const hh = h => String(h).padStart(2, '0') + ':00';

/* 1 · the calendar, cut down to two hours: one block of each kind, back to back */
const day = () => {
  const ev = (cls, from, name) => `<div class="lc-ev ${cls}" style="--from:${from}"><b>${name}</b><span>${hh(from)}–${hh(from + 1)}</span></div>`;
  return `<div class="lc lc-cal">
  <div class="lc-head"><b>${msg('life.date')}</b><span>${msg('life.day')}</span></div>
  <div class="lc-grid">${[14, 15, 16].map(h => `<i style="--h:${h}"><span>${hh(h)}</span></i>`).join('')}
    ${ev('sched', 14, msg('life.scheduled'))}${ev('auto', 15, msg('life.autonomous'))}</div>
  <div class="lc lc-budget"><b>${msg('life.budget')}</b><div class="lc-bar"><i></i></div><span>${msg('life.breakdown')}</span></div></div>`;
};

/* 2 · a memory is a note to read; an ability is a new branch on the growing behavior tree.
   Left: a page of grey text lines. Right: the tree, its newest branch lit and runnable. */
const learn = () => {
  const lines = [msg('life.preferences'), msg('life.habits'), msg('life.progress'), msg('life.project'), msg('life.names')].map(t => `<span>${t}</span>`).join('');
  const n = (x, y, cls = '') => `<rect class="${cls}" x="${x - 15}" y="${y - 7}" width="30" height="14" rx="5"/>`;
  const e = (x1, y1, x2, y2, cls = '') => `<path class="${cls}" d="M${x1} ${y1 + 7}V${(y1 + y2) / 2}H${x2}V${y2 - 7}"/>`;
  return `<div class="lc-pair">
  <div class="lc lc-mem"><p class="lc-k">${msg('life.others')}</p><b class="lc-t">${msg('life.memory')}</b><div class="lc-note">${lines}</div></div>
  <div class="lc lc-skill"><p class="lc-k">Ghost Bot</p><b class="lc-t">${msg('life.ability')}</b>
    <svg class="lc-tree" viewBox="0 0 200 128" aria-hidden="true">
      <g class="ed">${e(100, 14, 42, 62)}${e(100, 14, 100, 62)}${e(42, 62, 20, 110)}${e(42, 62, 64, 110)}${e(100, 14, 158, 62)}</g>${e(158, 62, 158, 110, 'new')}
      <g class="nd">${n(100, 14)}${n(42, 62)}${n(100, 62)}${n(158, 62)}${n(20, 110)}${n(64, 110)}</g>
      <rect class="new" x="120" y="98" width="76" height="24" rx="7"/><path class="play" d="M131 104.5v11l9-5.5z"/><text x="146" y="114.5">${msg('life.ability')}</text>
    </svg><em class="lc-pass">${msg('life.testPassed')}</em></div></div>`;
};

/* 3 · the night's runs as the app's list: each one done, grey bars where its name would be,
   and the model counter at the foot staying at zero */
const night = () => `<div class="lc lc-log">
  <div class="lc-lh"><b>${msg('life.autonomous')}</b></div>
  ${[msg('life.backup'), msg('life.downloads'), msg('life.services'), msg('life.sync')].map(job => `<div class="lc-r"><i class="lc-ok">✓</i><span class="lc-run"><i></i>${job}</span><em>${msg('life.done')}</em></div>`).join('')}
  <div class="lc-foot"><span>${msg('life.calls')}</span><b>0</b></div></div>`;

/* 4 · yours waits on the app's approval card; its own is simply done */
const ask = () => `<div class="lc-stack">
  <div class="lc lc-ask"><b class="lc-at">${msg('life.account')}</b><p class="lc-aq">${msg('life.allow')}</p>
    <div class="lc-opt"><kbd>1</kbd>${msg('life.once')}</div><div class="lc-opt"><kbd>2</kbd>${msg('life.session')}</div><div class="lc-opt"><kbd>3</kbd>${msg('life.deny')}</div></div>
  <div class="lc lc-done"><svg viewBox="0 0 120 120" aria-hidden="true"><circle cx="60" cy="60" r="50"/><path d="M40 61l14 14 27-30"/></svg>
    <b>${msg('life.own')}</b><span>${msg('life.allDone')}</span></div></div>`;

const ROWS = [
  {k: msg('life.calendar'), v: day,
   h: msg('life.calendarTitle'),
   p: msg('life.calendarBody')},
  {k: msg('life.abilities'), v: learn,
   h: msg('life.abilitiesTitle'),
   p: msg('life.abilitiesBody')},
  {k: msg('life.away'), v: night,
   h: msg('life.awayTitle'),
   p: msg('life.awayBody')},
  {k: msg('life.approvals'), v: ask,
   h: msg('life.approvalsTitle'),
   p: msg('life.approvalsBody')},
];

host.innerHTML = ROWS.map(r => `<div class="lm-row">
<div class="lm-text"><p class="ar-meta">${r.k}</p><h2>${r.h}</h2><p class="lm-p">${r.p}</p></div>
<div class="lm-vis">${r.v()}</div></div>`).join('');

/* rows fade in as they arrive */
const seen = new IntersectionObserver(es => es.forEach(e => { if (e.isIntersecting) { e.target.classList.add('in'); seen.unobserve(e.target); } }), {threshold: .25});
host.querySelectorAll('.lm-row').forEach(r => seen.observe(r));
});
