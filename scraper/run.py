"""Entry point: scrape every configured site, update persisted state, write feeds.

Usage:
    python -m scraper.run              # process every sites/*.yaml
    python -m scraper.run anthropic-news   # process just one site, by id
"""
from __future__ import annotations

import datetime as dt
import glob
import html as html_mod
import logging
import os
import re
import sys

import yaml

from . import extract
from . import feedgen_util
from . import patreon
from . import state as state_mod

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("run")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SITES_DIR = os.path.join(ROOT, "sites")
DATA_DIR = os.path.join(ROOT, "data")
DOCS_DIR = os.path.join(ROOT, "docs")
DOCS_FEEDS_DIR = os.path.join(DOCS_DIR, "feeds")


# The id names data/<id>.json and docs/feeds/<id>.xml, so it must be a plain
# slug: no path separators, dots or anything else that could escape those dirs.
SITE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")


def load_site_config(path: str) -> dict:
    """Read and check one sites/*.yaml file; raise ValueError naming it if it's unusable."""
    name = os.path.basename(path)
    try:
        with open(path, encoding="utf-8") as f:
            cfg = yaml.safe_load(f)
    except yaml.YAMLError as exc:
        raise ValueError(f"{name}: not valid YAML: {exc}") from exc
    if not isinstance(cfg, dict):
        raise ValueError(f"{name}: expected a mapping of settings, got {type(cfg).__name__}")
    if not isinstance(cfg.get("id"), str) or not SITE_ID_RE.match(cfg["id"]):
        raise ValueError(f"{name}: id must match {SITE_ID_RE.pattern}, got {cfg.get('id')!r}")
    # Used for the index entry even on runs where the site itself isn't scraped.
    for key in ("name", "listing_url"):
        if not isinstance(cfg.get(key), str) or not cfg[key]:
            raise ValueError(f"{name}: missing required {key!r}")
    if not isinstance(cfg.get("enabled", True), bool):
        raise ValueError(f"{name}: enabled must be true or false, got {cfg['enabled']!r}")
    cfg["_path"] = path
    return cfg


def load_site_configs() -> tuple[list[dict], list[str]]:
    """Load every sites/*.yaml. Returns (good configs, names of files skipped as unusable).

    A bad file is logged and skipped rather than raised, so one broken config
    can't stop every other site from being scraped.
    """
    configs, bad = [], []
    for path in sorted(glob.glob(os.path.join(SITES_DIR, "*.yaml"))):
        try:
            configs.append(load_site_config(path))
        except (OSError, ValueError) as exc:
            log.error("Skipping site config: %s", exc)
            bad.append(os.path.basename(path))
    return configs, bad


SOURCE_TYPES = ("html", "patreon")


def process_site(cfg: dict) -> dict:
    site_id = cfg["id"]
    source_type = cfg.get("type", "html")
    if source_type not in SOURCE_TYPES:
        raise ValueError(
            f"{cfg['_path']}: unknown type {source_type!r} (expected one of: {', '.join(SOURCE_TYPES)})"
        )
    log.info("Scraping %s (%s)", site_id, cfg["listing_url"])

    posts_by_url: dict[str, patreon.Post] = {}
    if source_type == "patreon":
        posts = patreon.fetch_posts(cfg)
        posts_by_url = {p.item["url"]: p for p in posts}
        scraped = [p.item for p in posts]
        log.info("  found %d post(s) on Patreon", len(scraped))
        if not scraped:
            log.warning("  0 posts returned for Patreon vanity %r (%s)", cfg.get("vanity"), cfg["_path"])
    else:
        html = extract.fetch(cfg["listing_url"], cfg.get("user_agent"))
        scraped = extract.extract_items(html, cfg)
        log.info("  found %d item(s) on the listing page", len(scraped))
        if not scraped:
            log.warning(
                "  0 items matched item_selector %r — the site's markup likely changed; "
                "re-check the selectors in %s",
                cfg["item_selector"],
                cfg["_path"],
            )

    state_path = os.path.join(DATA_DIR, f"{site_id}.json")
    state = state_mod.load_state(state_path)
    new_urls = state_mod.merge_items(state, scraped, max_items=cfg.get("max_items", 100))
    log.info("  %d new item(s) since last run", len(new_urls))

    if source_type == "patreon":
        for url in new_urls:
            if url not in state["items"]:  # new, but already trimmed by max_items
                continue
            state["items"][url] = patreon.enrich_new(state["items"][url], posts_by_url[url], cfg)
        # A post that was public when first seen may have been locked since:
        # drop the body we stored. No requests; locked content is never fetched.
        for url, post in posts_by_url.items():
            if url in state["items"] and url not in new_urls and patreon.relock_summary(state["items"][url], post):
                log.info("  Patreon post %s is now locked; removed its stored body", url)
    elif cfg.get("fetch_detail", True):
        for url in new_urls:
            log.info("  fetching detail page for new item: %s", url)
            state["items"][url] = extract.enrich_with_detail(state["items"][url], cfg)

    state_mod.save_state(state_path, state)

    os.makedirs(DOCS_FEEDS_DIR, exist_ok=True)
    feed = feedgen_util.build_feed(cfg, list(state["items"].values()))
    feed_path = os.path.join(DOCS_FEEDS_DIR, f"{site_id}.xml")
    feed.rss_file(feed_path, pretty=True)
    log.info("  wrote %s", feed_path)

    return {
        "id": site_id,
        "name": cfg["name"],
        "listing_url": cfg["listing_url"],
        "count": len(state["items"]),
        "new": len(new_urls),
        "last_updated": state_mod.last_updated(state),
    }


def _format_updated(iso: str | None) -> str:
    if not iso:
        return "never updated"
    when = dt.datetime.fromisoformat(iso).astimezone(dt.timezone.utc)
    return f"updated {when:%Y-%m-%d %H:%M} UTC"


def write_index(results: list[dict]) -> None:
    os.makedirs(DOCS_DIR, exist_ok=True)
    esc = html_mod.escape  # name/listing_url come from the scraped site; never trust them
    rows = "\n".join(
        f'    <li><a href="feeds/{esc(r["id"])}.xml">{esc(r["name"])}</a> '
        f'— {r["count"]} items — {_format_updated(r.get("last_updated"))} '
        f'— <a href="{esc(r["listing_url"])}">source</a></li>'
        for r in results
    )
    html = f"""<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>Personal RSS feeds</title></head>
<body>
<h1>Personal RSS feeds</h1>
<p>Unofficial feeds generated for sites that don't publish their own, refreshed on a schedule.</p>
<ul>
{rows}
</ul>
<p>Adding a site? Use the <a href="bookmarklet.html">selector-picker bookmarklet</a>.</p>
</body>
</html>
"""
    with open(os.path.join(DOCS_DIR, "index.html"), "w", encoding="utf-8") as f:
        f.write(html)


def main() -> None:
    only_id = sys.argv[1] if len(sys.argv) > 1 else None
    all_configs, bad_files = load_site_configs()
    if only_id:
        # Naming a site runs it even if it is disabled, e.g. for a manual run.
        configs = [c for c in all_configs if c["id"] == only_id]
    else:
        configs = [c for c in all_configs if c.get("enabled", True)]
        for c in all_configs:
            if not c.get("enabled", True):
                log.info("Skipping %s: enabled: false", c["id"])
    if not configs:
        log.error("No usable site configs found (looked in %s, filter=%r)", SITES_DIR, only_id)
        sys.exit(1)

    results = []
    had_error = bool(bad_files)
    for cfg in configs:
        try:
            results.append(process_site(cfg))
        except Exception:
            had_error = True
            log.exception("Failed to process site %r", cfg.get("id"))

    # Always regenerate the index from whatever sites currently have state,
    # even if this run only targeted one site.
    done_ids = {r["id"] for r in results}
    for cfg in all_configs:
        site_id = cfg["id"]
        if site_id in done_ids:
            continue
        state_path = os.path.join(DATA_DIR, f"{site_id}.json")
        if os.path.exists(state_path):
            state = state_mod.load_state(state_path)
            results.append(
                {
                    "id": site_id,
                    "name": cfg["name"],
                    "listing_url": cfg["listing_url"],
                    "count": len(state.get("items", {})),
                    "new": 0,
                    "last_updated": state_mod.last_updated(state),
                }
            )

    write_index(results)

    if had_error:
        sys.exit(1)


if __name__ == "__main__":
    main()
