/** Copies the published Ghost Bot pages (web/ghost/: the homepage with its short, posts and FAQ)
 * with the shared files they load into one folder that another site serves under `base`.
 *
 *   node ghost-export.mjs <out-dir> [base]     base defaults to /agent/
 *
 * The lab site (www.lmms-lab.com) serves the result as website/public/agent/. The pages' root
 * paths to shared files are rewritten to `base`; three folders still come from the host site's
 * root, as on every LMMs-Lab site: /archive-fonts/ (archive.css), /animation/ (logo-motion.js)
 * and /assets/logo-neon.png. The homepage options (a/, b/, c/, d/, options/) and the old film with its
 * app pages (film/) are not copied. */
import {cpSync, existsSync, mkdirSync, readFileSync, rmSync, writeFileSync} from 'node:fs';
import {dirname, join} from 'node:path';
import {fileURLToPath} from 'node:url';

const here = dirname(fileURLToPath(import.meta.url));
const web = join(here, 'web');
const [out, base = '/agent/'] = process.argv.slice(2);
if (!out || !/^\/(?:[\w-]+\/)*$/.test(base)) {
  console.error('usage: node ghost-export.mjs <out-dir> [base, e.g. /agent/]');
  process.exit(2);
}

const ghost = ['index.html', 'posts/index.html', 'faq/index.html', 'ghost.js', 'locales', 'b/b.css', 'b/life.js', 'share-card.png', 'demo'];
const shared = ['archive.css', 'archive-banner.js', 'style.css', 'home.css', 'logos.js', 'LOGOS-LICENSE.md',
  'logo-motion.js', 'home-figures.js', 'figures/harness.js', 'figures/hairline-kernel.js', 'figures/HAIRLINE-LICENSE'];
// [source, path in the export]
const files = [...ghost.map(p => [join(web, 'ghost', p), p]), ...shared.map(p => [join(web, p), p]),
  [join(here, '..', '..', 'docs', 'public', 'favicon.svg'), 'favicon.svg']];
// Root paths the pages use besides /ghost/, and where each is in the export.
const moved = new Map([['/docs/favicon.svg', 'favicon.svg'], ...shared.map(p => ['/' + p, p])]);
const hostRoot = ['/archive-fonts/', '/animation/', '/assets/logo-neon.png'];

rmSync(out, {recursive: true, force: true});
for (const [src, p] of files) {
  if (!existsSync(src)) throw new Error(`missing ${src}`);
  mkdirSync(dirname(join(out, p)), {recursive: true});
  cpSync(src, join(out, p), {recursive: true});
}
for (const page of ['index.html', 'posts/index.html', 'faq/index.html']) {
  const file = join(out, page);
  const html = readFileSync(file, 'utf8').replace(/(href|src)="(\/[^"?#]*)([^"]*)"/g, (all, attr, path, rest) => {
    const to = path.startsWith('/ghost/') ? path.slice('/ghost/'.length) : moved.get(path);
    if (to === undefined) throw new Error(`${page}: no export path for ${path}`);
    return `${attr}="${base}${to}${rest}"`;
  });
  writeFileSync(file, html);
}
console.log(`exported to ${out} for ${base}; the host site serves ${hostRoot.join(', ')}`);
