#!/usr/bin/env node
/**
 * Publishes a release the safe way round: the files first, the release last.
 *
 * HACS and Home Assistant install what is on a release. So the release is made as a DRAFT nobody
 * can install, gets its files, the files are read back and compared, and only then it is
 * published. If anything fails before that, nothing is public.
 *
 * The same file is in both repositories, `anyvac-card` and `anyvac`; keep the copies identical.
 *   card         version from package.json, the file dist/anyvac-card.js is attached
 *   integration  version from manifest.json, nothing to attach (HACS takes the tagged repository)
 *
 * Run by .github/workflows/release.yml, after the build and the tests:
 *   node tools/release.js check          is this version ready to be released? changes nothing
 *   node tools/release.js publish        the text comes from the version's section in CHANGELOG.md
 *   node tools/release.js attach <tag>   (re)attach the file of a release that is already public
 * Needs the gh CLI with GH_TOKEN; GITHUB_SHA is the commit that gets the tag.
 */
"use strict";
const { spawnSync } = require("child_process");
const fs = require("fs");
const os = require("os");
const path = require("path");

const ROOT = path.join(__dirname, "..");
const WAIT = Number(process.env.RELEASE_WAIT || 10000);
const MANIFEST = "custom_components/anyvac/manifest.json";
const CARD = !fs.existsSync(path.join(ROOT, MANIFEST));
const ASSET = "anyvac-card.js";

const read = (f) => fs.readFileSync(path.join(ROOT, f), "utf8");
const die = (msg) => {
  console.error("::error::" + msg);
  process.exit(1);
};
const gh = (args) => {
  const r = spawnSync("gh", args, { cwd: ROOT, encoding: "utf8" });
  return { ok: r.status === 0, out: (r.stdout || "").trim(), err: (r.stderr || String(r.error || "")).trim() };
};
const sleep = (ms) => Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms);
// GitHub answers 5xx now and then.
const retry = (what, args) => {
  let r;
  for (let i = 1; i <= 5; i++) {
    r = gh(args);
    if (r.ok) return r;
    console.log(`${what}: attempt ${i} failed: ${r.err}`);
    if (i < 5) sleep(WAIT * i);
  }
  return die(`${what} failed: ${r.err}`);
};

const [mode, arg] = process.argv.slice(2);
const version = JSON.parse(read(CARD ? "package.json" : MANIFEST)).version;
const tag = mode === "attach" ? arg : "v" + version;
const pre = version.includes("-");

/** What is on GitHub under this tag: null, "draft" or "public". */
function state() {
  const r = gh(["release", "view", tag, "--json", "isDraft", "--jq", ".isDraft"]);
  if (r.ok) return r.out === "true" ? "draft" : "public";
  if (/not found/i.test(r.err)) return null;
  return die("GitHub does not answer: " + r.err);
}

/** The version's section of CHANGELOG.md, without its heading. */
function notes() {
  const lines = read("CHANGELOG.md").split(/\r?\n/);
  const isVersion = (l) => /^## \[?[^\]\s]+/.test(l);
  const from = lines.findIndex((l) => isVersion(l) && l.match(/^## \[?([^\]\s]+)/)[1] === version);
  if (from < 0) die(`CHANGELOG.md has no section ${version}`);
  let to = lines.findIndex((l, i) => i > from && isVersion(l));
  if (to < 0) to = lines.length;
  const text = lines.slice(from + 1, to).join("\n").trim();
  if (!text) die(`The section ${version} in CHANGELOG.md is empty`);
  return text;
}

/** The version the built card says it is must be the released one (1.51.0 went out with the
 *  1.50.0 file). */
function distSays(v) {
  if (!fs.existsSync(path.join(ROOT, "dist", ASSET))) die(`dist/${ASSET} is missing: run npm run build`);
  return read(`dist/${ASSET}`).includes(`"${v}"`);
}

function ready() {
  if (CARD) {
    const code = (read("src/const.ts").match(/CARD_VERSION = "([^"]+)"/) || [])[1];
    if (code !== version) die(`src/const.ts says version ${code}, package.json ${version}`);
    if (!distSays(version)) die(`dist/${ASSET} is not version ${version}: run npm run build and commit it`);
  }
  notes();
  const s = state();
  if (s === "public") die(`${tag} is already released: raise the version first`);
  // A tag that is there already would win over the commit being released, and HACS would install
  // the code it points to.
  const sha = process.env.GITHUB_SHA;
  if (sha) {
    const r = spawnSync("git", ["ls-remote", "origin", `refs/tags/${tag}`, `refs/tags/${tag}^{}`], { cwd: ROOT, encoding: "utf8" });
    if (r.status !== 0) die("GitHub does not answer: " + r.stderr);
    // An annotated tag lists its commit on the second line.
    const at = r.stdout.trim().split("\n").pop().split("\t")[0];
    if (at && at !== sha) die(`The tag ${tag} exists on another commit (${at.slice(0, 7)}): delete it first`);
  }
  return s;
}

function upload() {
  retry("Upload", ["release", "upload", tag, `dist/${ASSET}`, "--clobber"]);
  // Read it back: a file can be attached and still be cut short or the wrong one.
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "avc-"));
  retry("Download", ["release", "download", tag, "-p", ASSET, "-D", tmp, "--clobber"]);
  if (!fs.readFileSync(path.join(tmp, ASSET)).equals(fs.readFileSync(path.join(ROOT, "dist", ASSET)))) {
    die(`The attached ${ASSET} is not the one in dist/`);
  }
  console.log(`${ASSET} attached and verified`);
}

if (mode === "check") {
  ready();
  console.log(`${tag} is ready to be released`);
} else if (mode === "attach" && CARD) {
  if (!tag) die("attach needs a tag");
  if (!distSays(tag.replace(/^v/, ""))) {
    const msg = `dist/${ASSET} at ${tag} says another version`;
    // Old tags do not always match; a new release has to.
    if (process.env.GITHUB_EVENT_NAME === "release") die(msg);
    console.log("::warning::" + msg);
  }
  if (state() === null) die(`There is no release ${tag}`);
  upload();
} else if (mode === "publish") {
  const text = notes();
  if (ready() === "draft") retry("Removing the draft of an earlier attempt", ["release", "delete", tag, "--yes"]);
  const file = path.join(fs.mkdtempSync(path.join(os.tmpdir(), "avc-")), "notes.md");
  fs.writeFileSync(file, text + "\n");
  retry("Draft", [
    "release", "create", tag, "--draft", "--title", tag, "--notes-file", file,
    ...(process.env.GITHUB_SHA ? ["--target", process.env.GITHUB_SHA] : []),
    ...(pre ? ["--prerelease"] : []),
  ]);
  if (CARD) upload();
  retry("Publishing", ["release", "edit", tag, "--draft=false", ...(pre ? [] : ["--latest"])]);
  console.log(`${tag} is out`);
} else {
  die(`usage: release.js check | publish${CARD ? " | attach <tag>" : ""}`);
}
