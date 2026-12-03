# Canonical WSL deployment

The only working MICE repository is `/home/user/Mice`. The only active Compose
definition is `/home/user/Mice/compose.yaml`, project `mice`. Credentials and the
built `MICE_IMAGE_REVISION` are in `/home/user/Mice/.env` (not tracked).

Build committed application layers without network access or package downloads:

```sh
cd /home/user/Mice
python3 scripts/build_offline_images.py --output /home/user/mice-archives/current-build
# Set MICE_IMAGE_REVISION to the source-revision.txt value (first 12 characters).
docker compose -f /home/user/Mice/compose.yaml --env-file /home/user/Mice/.env up -d --no-build --pull never
```

The local protected `mice-security-pr50-*` and `mice-offline-seed/*` images are
dependency seeds; retain them. Builds use Git archive, not local secrets/models.
All application sources, templates, static assets and resource-probe scripts
are inside revision-labelled images. No source/static/config bind mounts are used.
Static URLs carry SHA-256 content versions.

Existing `mice_*` data volumes are external and must never be deleted. Models
are read-only data binds from `/home/user/Mice/data/base-models`; trained model
files are retained under `/home/user/Mice/data/trained-models`. Optional import
and SMTP profiles may bind input data/TLS certificates, never application code.

Historical archives are not live deployments. Pre-consolidation source trees,
Git bundles, credentials, database dump and inventory are preserved in
`/home/user/mice-archives/wsl-consolidation-20261203` (private; contains secrets).
Do not run archived Compose definitions against the production project.