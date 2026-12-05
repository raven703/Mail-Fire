# Updating from main without local source overlays

Application source, the category-risk implementation, ML threshold provenance,
blank-document handling, rule-editor fixes and the deployed migration join are
tracked in `main`. Do not copy application files from older running containers.
`records.0013_merge_deployed_category_risk` joins the already deployed risk and
artifact migration branches without changing data.

Keep the machine's private `.env`, `compose.yaml`, database, volumes and staged
models. The local deployment compose file is intentionally not committed.
Existing Ubuntu dependency images must be installed locally; this update does
not download packages, models or base images. A new machine needs those images
and its own deployment configuration before it can perform an offline update.

1. Fetch and fast-forward `main`, preserving local deployment configuration.
2. Compare running component source files with `main`. Do not rebuild system
   images or components whose relevant source files are already identical.
3. Use the existing source-only builder, selecting only stale components and
   supplying local image references for their installed dependency environment:

   ```sh
   python scripts/build_offline_images.py --output .ml-performance/main-build \
     --components runtime neural nginx \
     --base runtime=LOCAL_RUNTIME_IMAGE \
     --base neural=LOCAL_NEURAL_IMAGE \
     --base nginx=LOCAL_NGINX_IMAGE
   ```

   Builds always use `--network=none --pull=false` and committed `git archive`
   input. Local `compose.yaml` changes are allowed but never enter the context.
   The manifest records image IDs, dependency seed IDs and source digests.
   Repeating the same inputs reuses matching images without rebuilding. Reuse
   the original `seed` reference from the manifest, not the resulting image,
   when checking the same build again. Keep one local dependency seed per
   component for future offline builds; seed images are not application releases.

4. Select the resulting image tags in the private compose configuration. Back up
   the DB, inspect `manage.py migrate --plan`, then run migration using the new
   runtime image with `docker compose run --rm --no-deps --pull never migrate`.
5. Recreate only affected enabled services with
   `docker compose up -d --no-deps --no-build --pull never SERVICE...`, adding
   their existing profiles when necessary. Do not mount source code into them.
6. Check health, image revision/source digests, migration state, source checksums
   and Nginx-served static. Delete only old application tags not referenced by
   any container, active compose service or retained offline dependency seed.
   Never use volume pruning or delete databases/models during image cleanup.

Closed pull requests remain as repository history. Obsolete merged branches can
be deleted after their commits/fixes are reachable from `main`. Preserve stash
entries until their owner explicitly requests removal.