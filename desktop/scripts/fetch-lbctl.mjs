// Downloads the lbctl release binary that Tauri bundles as the `lbctl`
// sidecar, verifies it against the release checksums.txt, and writes it to
// src-tauri/binaries/lbctl-<target-triple>[.exe] as Tauri expects.
//
// Usage: node scripts/fetch-lbctl.mjs [--target <rust-triple>] [--version vX.Y.Z]
// Defaults: the host triple (from `rustc -vV`) and LBCTL_VERSION or the
// version pinned below.
import { createHash } from 'node:crypto';
import { execFileSync } from 'node:child_process';
import { chmodSync, mkdirSync, writeFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const PINNED_VERSION = 'v0.6.10';

const ASSETS = {
  'aarch64-apple-darwin': 'lbctl_darwin_arm64',
  'x86_64-apple-darwin': 'lbctl_darwin_amd64',
  'x86_64-pc-windows-msvc': 'lbctl_windows_amd64.exe',
  'aarch64-pc-windows-msvc': 'lbctl_windows_arm64.exe',
  'x86_64-unknown-linux-gnu': 'lbctl_linux_amd64',
  'aarch64-unknown-linux-gnu': 'lbctl_linux_arm64',
};

function arg(name) {
  const index = process.argv.indexOf(name);
  return index > 0 ? process.argv[index + 1] : undefined;
}

const target =
  arg('--target') ??
  execFileSync('rustc', ['-vV'], { encoding: 'utf8' })
    .split('\n')
    .find((line) => line.startsWith('host:'))
    .slice(5)
    .trim();
const version = arg('--version') ?? process.env.LBCTL_VERSION ?? PINNED_VERSION;
const asset = ASSETS[target];
if (!asset) {
  console.error(`No lbctl build for target ${target}`);
  process.exit(1);
}

const base = `https://github.com/langbot-app/langbot-cli/releases/download/${version}`;

async function fetchBytes(url) {
  const response = await fetch(url, { redirect: 'follow' });
  if (!response.ok) throw new Error(`${url}: HTTP ${response.status}`);
  return Buffer.from(await response.arrayBuffer());
}

const checksums = (await fetchBytes(`${base}/checksums.txt`)).toString('utf8');
const expected = checksums
  .split('\n')
  .map((line) => line.trim().split(/\s+/))
  .find(([, name]) => name === asset)?.[0];
if (!expected) throw new Error(`${asset} is not listed in checksums.txt of ${version}`);

const binary = await fetchBytes(`${base}/${asset}`);
const actual = createHash('sha256').update(binary).digest('hex');
if (actual !== expected) throw new Error(`checksum mismatch for ${asset}: ${actual} != ${expected}`);

const root = join(dirname(fileURLToPath(import.meta.url)), '..', 'src-tauri', 'binaries');
mkdirSync(root, { recursive: true });
const out = join(root, `lbctl-${target}${target.includes('windows') ? '.exe' : ''}`);
writeFileSync(out, binary);
chmodSync(out, 0o755);
console.log(`lbctl ${version} (${asset}) -> ${out}`);
