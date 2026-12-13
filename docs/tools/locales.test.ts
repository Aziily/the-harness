import { strict as assert } from "node:assert";
import { test } from "node:test";
import { checkCoverage, splitLocale } from "../src/locales.ts";

const known = ["zh-cn", "ja"];

test("only registered locale prefixes are stripped", () => {
  assert.deepEqual(splitLocale("ja/guide/", known), { locale: "ja", page: "guide/" });
  assert.deepEqual(splitLocale("ja", known), { locale: "ja", page: "" });
  assert.deepEqual(splitLocale("java/api/", known), { locale: "root", page: "java/api/" });
});

test("community pages are optional, English and Chinese must match", () => {
  const pages = ["index", "zh-cn/index", "guide", "zh-cn/guide", "ja/guide"];
  checkCoverage(pages, known);
  assert.throws(() => checkCoverage(pages.slice(1), known), /Missing English source: index/);
  assert.throws(() => checkCoverage(pages.slice(0, 3), known), /Missing Chinese translation: guide/);
});

test("a partial translation cannot mask a missing official page", () => {
  assert.throws(() => checkCoverage(["guide", "ja/guide"], known), /Missing Chinese/);
  assert.throws(() => checkCoverage(["zh-cn/guide", "ja/guide"], known), /Missing English/);
});
