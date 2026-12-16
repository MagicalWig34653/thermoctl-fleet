# Fleet frontend

The Fleet wheel ships built Svelte assets, so installing the service needs Python
only. From the repository root, reproduce the bundled assets with Node.js 26.

```sh
npm --prefix frontend ci
npm --prefix frontend run build
npm --prefix frontend run check
```

The build pulls a checksum-verified thermoctl source revision and compiles the same
base typography, theme declarations, Button, Card and Input components. Update the source
revision and checksum together in `prepare-thermoctl.mjs`, rebuild, and commit
the three generated `fleet/static/ui/thermoctl-ui*` files. CI checks the bundle
against a fresh build.

Svelte draws only the appearance switch (`Appearance.svelte`), which has no
server version. Navigation, portfolio numbers and the apartment list are Jinja
templates alone; utilities only they use are listed in `src/app.css`
(`@source inline`).

To run the Chromium check locally, install the `docs` extra alongside the usual
development extras, run `playwright install chromium`, then run
`pytest --no-cov tests/test_ui_theme_browser.py`.
