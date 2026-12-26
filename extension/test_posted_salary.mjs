#!/usr/bin/env node
// Checks postedSalary() in fill.js: the posted range replaces the profile's own range only
// when it tops out higher. Run: node extension/test_posted_salary.mjs
import { readFileSync } from "fs";

const src = readFileSync(new URL("./fill.js", import.meta.url), "utf8");
const i = src.indexOf("function postedSalary(");
let depth = 0, j = src.indexOf("{", i);
for (; j < src.length; j++) {
  if (src[j] === "{") depth++;
  else if (src[j] === "}" && --depth === 0) break;
}
const postedSalary = new Function(`${src.slice(i, j + 1)}; return postedSalary;`)();

const OWN = "$90,000 - $110,000 base";
const cases = [
  ["$180,000 - $240,000", "$180,000 - $240,000"],
  ["$180K-$240K", "$180,000 - $240,000"],
  ["$90,000 - $110,000", null],
  ["$80,000 — $100,000", null],
  ["$50 - $70", null],
  [undefined, null],
  ["$180,000 - $240,000", null, "FILL_ME"],
  ["$180,000 - $240,000", null, undefined],
];
let fails = 0;
for (const [comp, want, ...own] of cases) {
  const got = postedSalary(comp, own.length ? own[0] : OWN);
  if (got !== want) { fails++; console.log(`FAIL ${comp} -> ${got} (wanted ${want})`); }
}
console.log(`posted salary: ${cases.length - fails}/${cases.length} checks passed`);
process.exit(fails ? 1 : 0);
