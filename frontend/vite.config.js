import { fileURLToPath } from 'node:url';
import { svelte } from '@sveltejs/vite-plugin-svelte';
import tailwindcss from '@tailwindcss/vite';
import { defineConfig } from 'vite';

const path = (name) => fileURLToPath(new URL(name, import.meta.url));

export default defineConfig({
  plugins: [svelte(), tailwindcss()],
  resolve: { alias: { $lib: path('.thermoctl/lib') } },
  build: {
    outDir: path('../fleet/static/ui'),
    emptyOutDir: false,
    cssMinify: false,
    license: { fileName: 'thermoctl-ui-licenses.md' },
    lib: {
      entry: path('src/main.ts'),
      formats: ['es'],
      fileName: 'thermoctl-ui',
      cssFileName: 'thermoctl-ui',
    },
    rollupOptions: { output: { entryFileNames: 'thermoctl-ui.js' } },
  },
});
