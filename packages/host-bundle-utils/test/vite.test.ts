// Copyright (c) 2026 Brendan Bank
// SPDX-License-Identifier: BSD-2-Clause

// @vitest-environment node

import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

import { afterEach, describe, expect, it } from 'vitest';

import { hostBundleConfig } from '../src/vite/index';

type Log = { code?: string; message?: string };

const dirs: string[] = [];

afterEach(() => {
  for (const d of dirs.splice(0)) rmSync(d, { recursive: true, force: true });
});

// Build a two-module bundle: one module starts with "use client" (the
// directive every Mantine / TanStack Query module carries), the other
// uses `eval`, which the bundler warns about with a different code.
async function buildFixture(): Promise<Log[]> {
  const dir = mkdtempSync(join(tmpdir(), 'atrium-vite-'));
  dirs.push(dir);
  writeFileSync(join(dir, 'client.js'), '"use client";\nexport const a = 1;\n');
  writeFileSync(join(dir, 'evil.js'), 'export const b = eval("2");\n');
  writeFileSync(
    join(dir, 'main.js'),
    'import { a } from "./client.js";\nimport { b } from "./evil.js";\nexport default a + b;\n',
  );

  const seen: Log[] = [];
  const config = await hostBundleConfig({
    entry: join(dir, 'main.js'),
    outDir: join(dir, 'dist'),
    sourcemap: false,
    extraConfig: {
      root: dir,
      logLevel: 'silent',
      build: {
        rolldownOptions: {
          // A host's own handler must still run after the preset's filter.
          onLog(_level: string, log: Log) {
            seen.push(log);
          },
        },
      },
    },
  });

  const { build } = await import('vite');
  await build({ ...config, configFile: false });
  return seen;
}

describe('hostBundleConfig log filter', () => {
  it('drops "use client" directive warnings and passes the rest to the host onLog', async () => {
    const seen = await buildFixture();
    const codes = seen.map((l) => l.code);

    expect(codes).not.toContain('MODULE_LEVEL_DIRECTIVE');
    expect(codes).toContain('EVAL');
  }, 30_000);
});
