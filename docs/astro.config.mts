import { locales } from "./src/locales.ts";
import { readFileSync } from "node:fs";
import process from "node:process";
import starlight from "@astrojs/starlight";
import { defineConfig, passthroughImageService } from "astro/config";
import { inlineCspHashes } from "./src/integrations/inline-csp-hashes.ts";
import { satteri } from "@astrojs/markdown-satteri";
import { snippets } from "./src/integrations/snippets.ts";

// Astro finds integrations that import astro:* virtual modules by crawling
// package.json, which this Deno project does not have. Bundle them explicitly.
const astroIntegrationPackages = [
  "@astrojs/starlight",
  "@astrojs/mdx",
  "@astrojs/sitemap",
  "astro-expressive-code",
  "cookie",
];

// The navigation. tests/test_docs.py reads the same file: every page is in it, and every
// entry names a page.
const sidebar = JSON.parse(readFileSync(new URL("./src/sidebar.json", import.meta.url), "utf8"));

// The site is served below /docs on its own domain (the root redirects there), as The
// Simulator's documentation is, so every generated path carries the /docs base and the
// build lands in dist/docs to match it. tools/site.ts builds other versions of the
// documentation under their own base (/docs/dev, /docs/0.82.0) with HARNESS_DOCS_BASE.
const base = process.env.HARNESS_DOCS_BASE || "/docs";

export default defineConfig({
  site: "https://harness.lmms-lab.com",
  base,
  outDir: `./dist${base}`,
  trailingSlash: "always",
  prefetch: { prefetchAll: false, defaultStrategy: "hover" },
  // No raster processing; this keeps the native sharp dependency out.
  image: { service: passthroughImageService() },
  // `--8<-- "path"` inside a code block shows that repository file, so examples cannot drift.
  markdown: { processor: satteri({ mdastPlugins: [snippets] }) },
  vite: {
    // The layer figure is imported from the project page sources beside this directory.
    server: { fs: { allow: [".."] } },
    environments: {
      ssr: { resolve: { noExternal: astroIntegrationPackages } },
      prerender: { resolve: { noExternal: astroIntegrationPackages } },
    },
  },
  security: {
    csp: {
      directives: [
        "default-src 'self'",
        "img-src 'self' data: https:",
        "media-src 'self'",
        "font-src 'self' data:",
        "connect-src 'self' https://cloudflareinsights.com https://www.lmms-lab.com",
        "object-src 'none'",
        "base-uri 'self'",
        "form-action 'self'",
      ],
      // Pagefind compiles its search index reader from WebAssembly. The zone injects
      // Cloudflare Web Analytics.
      scriptDirective: {
        resources: [
          "'self'",
          "'wasm-unsafe-eval'",
          "https://static.cloudflareinsights.com",
        ],
      },
      // Starlight and Expressive Code set style attributes; scripts stay hashed.
      styleDirective: {
        resources: ["'self'", { resource: "'unsafe-inline'", kind: "attribute" }],
      },
    },
  },
  integrations: [
    starlight({
      title: "The Harness",
      description: "The Harness: Automatic Control for intelligence in action.",
      favicon: "/favicon.svg",
      // The banner draws its own Discord, GitHub and X icons and takes the repository link
      // from here; Footer.astro lists these as text links under every page, and the phone
      // menu shows them as icons.
      social: [
        { icon: "discord", label: "Discord", href: "https://discord.gg/JbxU88aZyZ" },
        { icon: "github", label: "GitHub", href: "https://github.com/EvolvingLMMs-Lab/the-harness" },
        { icon: "x.com", label: "X", href: "https://x.com/lmmslab" },
      ],
      defaultLocale: "root",
      locales,
      // The archive standard (fonts, tokens, CRT layer) is needed before the first paint.
      head: [{ tag: "link", attrs: { rel: "stylesheet", href: "/archive.css" } }],
      customCss: [
        "./src/styles/theme.css",
      ],
      sidebar,
      // "Edit this page" under every page, and when it last changed (from git).
      editLink: { baseUrl: "https://github.com/EvolvingLMMs-Lab/the-harness/edit/main/docs/" },
      lastUpdated: true,
      components: {
        // The header is the lab banner; the sidebar carries the product name and home link.
        Header: "./src/components/Header.astro",
        Sidebar: "./src/components/Sidebar.astro",
        Footer: "./src/components/Footer.astro",
        ThemeProvider: "./src/components/ThemeProvider.astro",
        Search: "./src/components/search/Search.astro",
      },
      // Code follows the quiet archive surfaces in both reading themes.
      expressiveCode: {
        themes: ["github-dark-default", "github-light-default"],
        useStarlightUiThemeColors: true,
        styleOverrides: {
          borderRadius: "2px",
          borderWidth: "0px",
          codeFontFamily: "var(--__sl-font-mono)",
          codeFontSize: "0.8125rem",
          uiFontFamily: "var(--__sl-font)",
          frames: {
            frameBoxShadowCssValue: "none",
            editorActiveTabIndicatorTopColor: "transparent",
            editorActiveTabIndicatorBottomColor: "var(--sl-color-white)",
          },
        },
      },
    }),
    inlineCspHashes(),
  ],
});
