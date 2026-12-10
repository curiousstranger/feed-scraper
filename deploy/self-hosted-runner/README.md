# Self-hosted runner for the scrape job

Patreon (via Cloudflare) blocks requests from GitHub's hosted-runner IPs but
not from a residential connection, so the `scrape` job of
`.github/workflows/update-feeds.yml` runs on a self-hosted runner: the
container in `docker-compose.yml`, on any always-on x86-64 Docker host. Only
scraping moves: the job still commits `data/` and `docs/` to `main`, and the
`deploy` job, on GitHub's runners, still publishes to GitHub Pages. Feed URLs
are unchanged.

The runner only makes outbound HTTPS connections to GitHub: it long-polls for
jobs. No port forwarding or inbound access is needed.

## 1. Lock down outside pull requests first

This repository is public. Any workflow whose `runs-on` matches the runner's
labels can run on it, including one edited in a fork's pull request. Before
the runner goes online:

- Settings → Actions → General → "Approval for running fork pull request
  workflows from contributors": **Require approval for all external
  contributors**. Never approve a fork PR run that touches `.github/`.

## 2. Create the token

GitHub → Settings → Developer settings → Fine-grained personal access tokens →
Generate new token:

- Repository access: **Only select repositories** → `feed-scraper`
- Repository permissions: **Administration: Read and write** (needed to mint
  runner registration tokens; Metadata: read is added automatically)
- Expiration: your choice; when it expires the runner stops registering and
  scheduled runs queue until you replace it

## 3. Create the container

Use `docker-compose.yml` with the placeholder `ACCESS_TOKEN` replaced by the
token, in your local copy only. Give it about 2 GB of memory and 2 CPUs.

## 4. Check it registered

Repository → Settings → Actions → Runners should list a `feed-scraper-…`
runner with the `feed-scraper` label, status **Idle**, and the container log
should end with `Listening for Jobs`.

## Behaviour

- `UNSET_CONFIG_VARS`: the image un-exports `ACCESS_TOKEN` before starting
  the runner anyway; this also unsets it outright once registration is done.
  Not yet verified alongside `RUN_AS_ROOT=false`: if the container fails to
  start or register, remove that line.
- Actions in the workflows are pinned to commit SHAs (with the version in a
  comment), because the scrape job runs them on this host: a moved tag
  can't change what runs here. To update one, resolve the new tag with
  `git ls-remote --tags https://github.com/<owner>/<action>`.

- `EPHEMERAL`: the runner takes one job, deregisters, and the container
  restarts and registers anew, so no state carries over between runs.
- If the host is off, runs queue and fail after 24 hours; no feed updates
  happen meanwhile. Nothing else breaks.
- Job logs of a public repository are public, and they name the runner, so
  keep `RUNNER_NAME_PREFIX` generic.
- Update the image occasionally (pull `latest` and recreate); GitHub stops
  accepting runner versions that are too old.
