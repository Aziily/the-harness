import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const script = readFileSync(new URL('../docs/site/versions.js', import.meta.url), 'utf8');

async function switchVersion(value, available) {
  const location = { pathname: '/docs/dev/ja/guide/' };
  const requests = [];
  const versions = [{ path: '/docs/' }, { path: '/docs/dev/' }];
  let change;
  const document = {
    documentElement: { lang: 'en' },
    createElement: () => ({ value, append() {}, addEventListener(_, handler) { change = handler; } }),
    querySelector: () => null,
  };
  async function fetch(path) {
    if (path === '/docs/versions.json') return { ok: true, json: () => ({ versions, prefixes: ['ja'] }) };
    requests.push(path);
    return { ok: path === available };
  }
  await vm.runInNewContext(script, { document, location, fetch });
  await change();
  return { requests, href: location.href };
}

test('version navigation ignores values outside the manifest', async () => {
  assert.deepEqual(await switchVersion('/unknown/'), { requests: [], href: undefined });
});

test('use the translated page, localized home, or version root in that order', async () => {
  for (const target of ['/docs/ja/guide/', '/docs/ja/', '/docs/']) {
    assert.equal((await switchVersion('/docs/', target)).href, target);
  }
});
