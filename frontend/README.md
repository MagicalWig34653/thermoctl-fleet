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

The Svelte components consume the authenticated read-only JSON endpoints at
`/ui/api/v1/shell` and `/ui/api/v1/apartments`. Each endpoint returns the same
view data as the server-rendered page. The templates pass their existing data to
Svelte on first render, avoiding a second read of the Fleet database. Templates and ordinary HTML form actions
support browsers with JavaScript disabled and keep the original URLs and
permission checks.

To run the Chromium check locally, install the `docs` extra alongside the usual
development extras, run `playwright install chromium`, then run
`pytest --no-cov tests/test_ui_theme_browser.py`.
