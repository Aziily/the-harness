import { readdirSync } from "node:fs";
import { checkCoverage } from "../src/locales.ts";

const files = readdirSync(new URL("../src/content/docs/", import.meta.url), { recursive: true });
checkCoverage(files.map(String).filter((file) => /\.mdx?$/.test(file))
  .map((file) => file.replaceAll("\\", "/").replace(/\.mdx?$/, "")));
