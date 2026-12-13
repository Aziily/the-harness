// Starlight's root locale has no URL prefix. Community translations may be partial.
export const chinese = "zh-cn";
export const locales = {
  root: { label: "English", lang: "en" },
  [chinese]: { label: "简体中文", lang: "zh-CN" },
};

export const prefixes = Object.keys(locales).filter((key) => key !== "root");

export function splitLocale(path: string, known = prefixes) {
  const first = path.split("/")[0];
  return known.includes(first)
    ? { locale: first, page: path.slice(first.length + 1) }
    : { locale: "root", page: path };
}

// Compare sources before Starlight can fill missing pages with English.
export function checkCoverage(paths: string[], known = prefixes) {
  const english = new Set<string>();
  const translated = new Set<string>();
  for (const path of paths) {
    const { locale, page } = splitLocale(path, known);
    if (locale === "root") english.add(page);
    if (locale === chinese) translated.add(page);
  }
  for (const page of english) {
    if (!translated.has(page)) throw new Error("Missing Chinese translation: " + page);
  }
  for (const page of translated) {
    if (!english.has(page)) throw new Error("Missing English source: " + page);
  }
}
