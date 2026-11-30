import { execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

const revision = 'e4906317449faad02519f3a7201240f8b24ea02a';
const checksum = '12208d7612f8b2449e374c82fb25b761ed705b0f9cb52f14b711fc4b90e78178';
const root = new URL('.thermoctl/', import.meta.url);
const files = [
  'app.css',
  'styles/base.css',
  'lib/utils.ts',
  'lib/components/ui/button/button.svelte',
  'lib/components/ui/card/card.svelte',
  'lib/components/ui/input/input.svelte',
];

const url = `https://codeload.github.com/MagicalWig34653/thermoctl/tar.gz/${revision}`;
const response = await fetch(url);
if (!response.ok) throw new Error(`thermoctl source download failed: ${response.status}`);
const archive = Buffer.from(await response.arrayBuffer());
if (createHash('sha256').update(archive).digest('hex') !== checksum) {
  throw new Error('thermoctl source archive checksum mismatch');
}

await mkdir(root, { recursive: true });
const staging = await mkdtemp(join(tmpdir(), 'fleet-thermoctl-'));
try {
  const bundle = join(staging, 'source.tar.gz');
  await writeFile(bundle, archive);
  const prefix = `thermoctl-${revision}/frontend/src/`;
  for (const name of files) {
    const target = new URL(name, root);
    await mkdir(new URL('.', target), { recursive: true });
    const data = execFileSync('tar', ['-xOzf', bundle, prefix + name]);
    await writeFile(target, data);
  }
} finally {
  await rm(staging, { recursive: true, force: true });
}

// Keep the declarations verbatim and use the system preference when JS is unavailable.
// The upstream Tailwind aliases and base typography are used by both Fleet and its Svelte widgets.
const upstream = await readFile(new URL('app.css', root), 'utf8');
const theme = upstream.match(/@theme inline \{[^}]+\}/)?.[0];
const light = upstream.match(/:root \{[^}]+\}/)?.[0];
const dark = upstream.match(/\.dark \{([^}]+)\}/)?.[1];
if (!theme || !light || !dark) throw new Error('thermoctl token declarations moved');

await writeFile(new URL('theme.css', root), `
${theme}
${light}
:root { color-scheme: light; }
:root[data-theme="dark"] { color-scheme: dark; ${dark} }
@media (prefers-color-scheme: dark) {
  :root:not([data-theme]) { color-scheme: dark; ${dark} }
}
`);
