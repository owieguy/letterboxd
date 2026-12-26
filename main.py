#!/usr/bin/env python3
"""Pulls one or more public Letterboxd lists, checks which of a fixed set of
streaming services carry each film at no extra cost (subscription-included,
free, or ad-supported -- rent/buy is ignored), and renders the result as a
static HTML page per list, plus a landing page linking to all of them.

If a Letterboxd data export is present (data/letterboxd/ratings.csv, see
README.md), it also builds three pages from your own ratings: every film
you've rated, recommendations based on what other users who liked the same
films liked, and recommendations from the directors you rate highest. Every
page can be broken down and filtered by genre and age rating (G/PG/PG-13/...).

Usage:
    python main.py                     # process every list configured in .env
    python main.py --refresh           # force re-checking streaming availability
    python main.py --list-url <url>    # process just this one list
    python main.py --list-url <url> --output out.html   # ...to this exact file
    python main.py --country GB        # check a different region
    python main.py --skip-ratings      # lists only, no ratings/recommendation pages

Re-run this any time to pick up the current state of each list and refresh
availability. See README.md for one-time setup (TMDB API key) and how to add
or remove lists.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import certifi
import requests

from letterboxd_streaming import cache as cache_mod
from letterboxd_streaming import letterboxd_client, render
from letterboxd_streaming import ratings as ratings_mod
from letterboxd_streaming.config import load_config
from letterboxd_streaming.pipeline import Enricher, progress_line
from letterboxd_streaming.tmdb_client import TMDBClient
from letterboxd_streaming.util import slugify

LISTS_SECTION = "Lists"
RATINGS_SECTION = "From your ratings"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--list-url", help="Process just this one Letterboxd list (overrides .env LIST_URLS)")
    parser.add_argument("--country", help="ISO country code for streaming availability, e.g. US, GB (overrides .env COUNTRY)")
    parser.add_argument("--output", help="Exact path to write the HTML page to (only with --list-url)")
    parser.add_argument("--output-dir", help="Directory for auto-named per-list pages + the landing page (default: output/)")
    parser.add_argument("--refresh", action="store_true", help="Bypass the streaming-availability cache and re-check every film")
    parser.add_argument("--max-age-hours", type=float, help="How long cached availability is considered fresh (default: 24)")
    parser.add_argument("--export-dir", help="Folder holding your Letterboxd export's ratings.csv / watched.csv (default: data/letterboxd/)")
    parser.add_argument("--skip-ratings", action="store_true", help="Don't build the ratings / recommendation pages")
    return parser.parse_args()


def build_rows(enricher: Enricher, items: list[dict], cache: dict, config) -> list[dict]:
    """items: kwargs for Enricher.build_row(). Prints progress, and saves the
    cache even if a lookup fails partway, so a re-run doesn't start over."""
    rows = []
    try:
        for i, item in enumerate(items, start=1):
            print(f"  [{i}/{len(items)}] {item['title']} ({item.get('year') or '?'})", end=" ", flush=True)
            row = enricher.build_row(**item)
            print(progress_line(row))
            rows.append(row)
    finally:
        cache_mod.save(config.cache_path, cache)
    return rows


def summarize(rows: list[dict]) -> dict:
    return {
        "total_films": len(rows),
        "free_count": sum(1 for r in rows if r["any_free"]),
        "unresolved_count": sum(1 for r in rows if not r["resolved"]),
    }


class PageWriter:
    """Writes pages and records them in the landing page's registry."""

    def __init__(self, config, cache: dict, multi_mode: bool):
        self.config = config
        self.cache = cache
        self.multi_mode = multi_mode
        self.used_slugs: set[str] = set(cache_mod.get_lists(cache).keys())

    def _unique_slug(self, base_slug: str, source_url: str) -> str:
        slug, n = base_slug, 2
        existing = cache_mod.get_lists(self.cache)
        # Two different sources whose titles slugify the same shouldn't
        # clobber each other's page.
        while slug in self.used_slugs and existing.get(slug, {}).get("url") != source_url:
            slug = f"{base_slug}-{n}"
            n += 1
        self.used_slugs.add(slug)
        return slug

    def write(self, *, title: str, source_url: str, rows: list[dict], section: str,
              source_label: str, intro: str | None = None, default_sort: str = "list",
              exact_path: Path | None = None, description: str | None = None) -> Path:
        stats = summarize(rows)
        if exact_path is not None:
            out_path, slug = exact_path, None
        else:
            slug = self._unique_slug(slugify(title), source_url)
            out_path = self.config.output_dir / f"{slug}.html"

        render.render_page(
            list_title=title,
            list_url=source_url,
            source_label=source_label,
            intro=intro,
            country=self.config.country,
            films=rows,
            unresolved_count=stats["unresolved_count"],
            output_path=out_path,
            back_to_index="index.html" if self.multi_mode else None,
            refresh_workflow_url=self.config.refresh_workflow_url,
            default_sort=default_sort,
        )

        if slug is not None:
            cache_mod.set_list_entry(
                self.cache,
                slug,
                title=title,
                url=source_url,
                output_file=out_path.name,
                film_count=stats["total_films"],
                free_count=stats["free_count"],
                unresolved_count=stats["unresolved_count"],
                country=self.config.country,
                section=section,
                description=description,
            )
            cache_mod.save(self.config.cache_path, self.cache)

        print(f"Done: {stats['free_count']}/{stats['total_films']} films are free somewhere in {self.config.country}.")
        if stats["unresolved_count"]:
            print(f"({stats['unresolved_count']} film(s) could not be matched to a TMDB entry.)")
        print(f"Page written to: {out_path}\n")
        return out_path


def resolve_export(enricher: Enricher, films: list[ratings_mod.ExportFilm], label: str, cache: dict, config) -> None:
    print(f"Matching {len(films)} {label} films to TMDB...")
    try:
        for i, f in enumerate(films, start=1):
            f.slug, f.tmdb_id = enricher.resolve_export_film(f.uri, f.title, f.year)
            if i % 100 == 0:
                print(f"  {i}/{len(films)}")
                cache_mod.save(config.cache_path, cache)
    finally:
        cache_mod.save(config.cache_path, cache)
    missing = sum(1 for f in films if f.tmdb_id is None)
    if missing:
        print(f"  ({missing} couldn't be matched)")


def build_ratings_pages(config, enricher: Enricher, cache: dict, writer: PageWriter,
                        rated: list[ratings_mod.ExportFilm], watched: list[ratings_mod.ExportFilm]) -> None:
    user = config.letterboxd_username
    profile_url = f"https://letterboxd.com/{user}/"

    # 1. Every film you've rated.
    print(f"Building your ratings page ({len(rated)} films)")
    rated_sorted = sorted(rated, key=lambda f: (-(f.rating or 0), f.title.lower()))
    items = [
        {
            "title": f.title,
            "year": f.year,
            "letterboxd_url": f"https://letterboxd.com/film/{f.slug}/" if f.slug else f.uri,
            "tmdb_id": f.tmdb_id,
            "my_rating": f.rating,
            "rank": i,
        }
        for i, f in enumerate(rated_sorted)
    ]
    rows = build_rows(enricher, items, cache, config)
    mean = sum(f.rating for f in rated) / len(rated)
    writer.write(
        title=f"{user}'s ratings",
        source_url=f"{profile_url}films/ratings/",
        source_label=f"{user}'s Letterboxd ratings",
        rows=rows,
        section=RATINGS_SECTION,
        default_sort="my-rating",
        intro=f"Every film you've rated, from your Letterboxd data export. Your average is {mean:.2f}★.",
        description=f"Every film you've rated · average {mean:.2f}★",
    )

    exclude = {f.tmdb_id for f in rated + watched if f.tmdb_id is not None}

    def rec_items(recs: list[ratings_mod.Recommendation]) -> list[dict]:
        out = []
        for i, rec in enumerate(recs):
            d = enricher.details(rec.tmdb_id) or {}
            out.append(
                {
                    "title": d.get("title") or f"TMDB #{rec.tmdb_id}",
                    "year": d.get("year"),
                    # Letterboxd redirects /tmdb/<id>/ to the film's own page.
                    "letterboxd_url": f"https://letterboxd.com/tmdb/{rec.tmdb_id}/",
                    "tmdb_id": rec.tmdb_id,
                    "reason": rec.reason,
                    "rank": i,
                }
            )
        return out

    # 2. Other users: TMDB "people who liked X also liked" per rated film.
    print("Building recommendations based on other users")
    user_recs = ratings_mod.recommend_from_users(rated, enricher.details, exclude)
    writer.write(
        title="Recommended for you — based on other users",
        source_url=f"{profile_url}#recs-users",
        source_label=f"{user}'s Letterboxd ratings",
        rows=build_rows(enricher, rec_items(user_recs), cache, config),
        section=RATINGS_SECTION,
        default_sort="recommended",
        intro=(
            "Films people who liked the same things as you also liked (TMDB's per-film recommendations). "
            "Each film you rated votes for its recommendations, weighted by how far your rating is above "
            f"or below your {mean:.2f}★ average, so films you rated low push their neighbours down. "
            "Anything you've already watched or rated is left out."
        ),
        description="What people who liked your favourites also liked",
    )

    # 3. Directors you rate highest.
    print("Building recommendations based on directors")
    dir_recs, top_directors = ratings_mod.recommend_from_directors(rated, enricher.details, enricher.directed_films, exclude)
    names = ", ".join(f"{d['name']} ({d['average']:.1f}★, {d['count']})" for d in top_directors[:5])
    writer.write(
        title="Recommended for you — based on directors",
        source_url=f"{profile_url}#recs-directors",
        source_label=f"{user}'s Letterboxd ratings",
        rows=build_rows(enricher, rec_items(dir_recs), cache, config),
        section=RATINGS_SECTION,
        default_sort="recommended",
        intro=(
            "Unseen films from the directors you rate highest (at least two of their films rated, with your "
            "average shrunk toward your overall average so one great film doesn't dominate). "
            + (f"Your top directors: {names}." if names else "")
        ),
        description="Unseen films from the directors you rate highest" + (f" · {top_directors[0]['name']}, …" if top_directors else ""),
    )


def main() -> None:
    args = parse_args()
    config = load_config(
        list_url=args.list_url,
        country=args.country,
        output_path=args.output,
        output_dir=args.output_dir,
        provider_max_age_hours=args.max_age_hours,
        force_refresh=args.refresh,
        export_dir=args.export_dir,
    )

    session = requests.Session()
    # Some environments (notably python.org macOS builds without
    # "Install Certificates.command" run) don't wire up requests' default
    # CA bundle correctly -- pin it explicitly to certifi's for robustness.
    session.verify = certifi.where()
    tmdb = TMDBClient(config.tmdb_api_key, session=session)
    cache = cache_mod.load(config.cache_path)
    enricher = Enricher(config, session, tmdb, cache)

    multi_mode = config.single_output_path is None
    writer = PageWriter(config, cache, multi_mode)

    # Your ratings, if there's an export -- used for their own pages and to
    # show your rating on any list film you've rated.
    rated, watched = ([], []) if args.skip_ratings else ratings_mod.load_export(config.export_dir)
    if rated:
        resolve_export(enricher, rated, "rated", cache, config)
        resolve_export(enricher, watched, "watched", cache, config)
    elif not args.skip_ratings:
        print(f"No Letterboxd ratings export found in {config.export_dir} -- skipping ratings pages (see README.md).\n")
    my_rating_by_tmdb = {f.tmdb_id: f.rating for f in rated if f.tmdb_id is not None}

    for list_url in config.list_urls:
        print(f"Fetching list: {list_url}")
        list_title, films = letterboxd_client.fetch_list_films(list_url, session=session)
        print(f"  -> '{list_title}': {len(films)} films")
        items = [
            {"title": f.title, "year": f.year, "letterboxd_url": f.letterboxd_url, "slug": f.slug, "rank": i}
            for i, f in enumerate(films)
        ]
        rows = build_rows(enricher, items, cache, config)
        for row in rows:
            row["my_rating"] = my_rating_by_tmdb.get(row["tmdb_id"])
        writer.write(
            title=list_title,
            source_url=list_url,
            source_label="this Letterboxd list",
            rows=rows,
            section=LISTS_SECTION,
            exact_path=config.single_output_path,
        )

    if rated and multi_mode and not args.list_url:
        build_ratings_pages(config, enricher, cache, writer, rated, watched)

    if multi_mode:
        index_path = config.output_dir / "index.html"
        render.render_landing(
            lists=cache_mod.get_lists(cache),
            country=config.country,
            output_path=index_path,
            refresh_workflow_url=config.refresh_workflow_url,
            section_order=[RATINGS_SECTION, LISTS_SECTION],
        )
        print(f"Landing page written to: {index_path}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("\nInterrupted.")
