#!/usr/bin/env node
// Fast-tier frontend gate: scoped lint, typecheck and related jest for the Nx
// frontend projects the diff touches. Serial and CPU-light; the full
// `nx run-many` (tooling/nx/pre-push.mjs) still runs on GitHub.
import { execFileSync, spawnSync } from "node:child_process";
import { existsSync, readFileSync } from "node:fs";
import { dirname, join, relative, resolve } from "node:path";

const root = process.cwd();
const out = (c, a, o = {}) => execFileSync(c, a, { encoding: "utf8", cwd: root, ...o });
const base = out("sh", ["tooling/nx/pre-push-base.sh"]).trim();
const plan = JSON.parse(
  out(process.execPath, ["tooling/nx/affected-plan.mjs"], {
    env: { ...process.env, NX_BASE: base, NX_HEAD: "HEAD", GITHUB_OUTPUT: "", NX_DAEMON: "false" },
  }),
);
const changed = out("git", ["diff", "--name-only", "--diff-filter=d", `${base}...HEAD`]).split("\n").filter(Boolean);

const pkgOf = (file) => {
  let d = dirname(file);
  while (d && d !== ".") {
    if (existsSync(join(root, d, "package.json"))) return d;
    d = dirname(d);
  }
  return null;
};
const projects = new Map();
for (const f of changed) {
  const dir = pkgOf(f);
  if (!dir) continue;
  const pkg = JSON.parse(readFileSync(join(root, dir, "package.json"), "utf8"));
  if (!plan.frontend.includes(pkg.name)) continue;
  if (!projects.has(dir)) projects.set(dir, { name: pkg.name, scripts: pkg.scripts ?? {}, files: [] });
  projects.get(dir).files.push(relative(dir, f));
}
let failed = 0;
if (process.env.ADW_OXFMT_CHECK !== "off" && existsSync(join(root, ".oxfmtrc.json")) && changed.length) {
  const fmtFiles = changed.filter((f) => existsSync(join(root, f)) && !/(?:^|\/)pnpm-lock\.yaml$|\.(?:snap|svg|png|jpg|jpeg|gif|ico|woff2?)$/i.test(f));
  if (fmtFiles.length) {
    console.log(`\n--- oxfmt: pnpm oxfmt --check (${fmtFiles.length} changed file(s))`);
    const fr = spawnSync("pnpm", ["oxfmt", "--check", "--threads=1", "--no-error-on-unmatched-pattern", ...fmtFiles], {
      cwd: root, stdio: "inherit", env: { ...process.env, CI: "1" },
    });
    if (fr.status !== 0) {
      failed++;
      console.log("--- FAILED: oxfmt (run `pnpm oxfmt <files>` to fix formatting before push)");
    }
  }
}
if (!projects.size) {
  console.log(`no changed files in affected frontend projects (${plan.frontend.join(", ") || "none"}); nothing to check`);
  process.exit(failed ? 1 : 0);
}

const SRC = /\.(?:[cm]?[jt]sx?)$/;
const run = (label, dir, args) => {
  console.log(`\n--- ${label}: ${args.join(" ")}  (${dir})`);
  const r = spawnSync("pnpm", ["exec", ...args], { cwd: join(root, dir), stdio: "inherit", env: { ...process.env, NX_DAEMON: "false", CI: "1" } });
  if (r.status !== 0) { failed++; console.log(`--- FAILED: ${label} ${dir}`); }
};
const runScript = (label, dir) => {
  console.log(`\n--- ${label}: pnpm run ${label}  (${dir})`);
  const r = spawnSync("pnpm", ["run", label], { cwd: join(root, dir), stdio: "inherit" });
  if (r.status !== 0) { failed++; console.log(`--- FAILED: ${label} ${dir}`); }
};
for (const [dir, p] of projects) {
  const src = p.files.filter((f) => SRC.test(f));
  console.log(`\n=== ${p.name} (${dir}): ${p.files.length} changed file(s)`);
  if (p.scripts.lint?.includes("oxlint") && src.length) run("lint", dir, ["oxlint", ...src]);
  if (p.scripts.typecheck) runScript("typecheck", dir);
  if (p.scripts.test?.startsWith("jest") && src.length)
    run("test", dir, ["jest", "--findRelatedTests", "--passWithNoTests", "--maxWorkers=2", ...src]);
}
process.exit(failed ? 1 : 0);
