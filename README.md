# thermoctl-fleet deployment

Docker Compose runs Fleet from the published container image. The agent runs
on the base stations provisioned from `image/`.

Run from the root of your `deploy` checkout. Replace `<IMAGE_TAG>` with a
published release version or a `sha-…` tag.

```bash
./deploy/compose/setup.sh '<IMAGE_TAG>'
# Fill in the public URL and proxy settings in deploy/compose/.env.
./deploy/compose/update.sh
```

See the [operations guide](docs/BETRIEB.md) for the first UI account, the TLS
proxy, updates, database recovery and rollback. Changes to these files are
maintained on `main`.

[AGPL-3.0-only](LICENSE)
