"""The shared fetch -> enrich -> classify step behind every generated page.

Whether a film comes from a Letterboxd list, your own ratings export, or a
recommender, it goes through the same `Enricher.build_row()`: resolve its
TMDB id, pull its details (poster, genres, certification, directors) and its
streaming availability -- all cached -- and produce the dict the page
template renders.
"""
from __future__ import annotations

import sys
import time
from typing import Any

import requests

from . import cache as cache_mod
from . import letterboxd_client
from .providers import SERVICE_DEFINITIONS, classify, search_url
from .tmdb_client import TMDBClient, poster_url, summarize_details

# Be polite to both Letterboxd and TMDB -- these are unauthenticated page
# scrapes / low-volume API calls, not bulk traffic.
REQUEST_DELAY_SECONDS = 0.15
# Genres, certification and directors basically never change; TMDB's
# recommendations drift slowly. A month is plenty fresh.
DETAILS_MAX_AGE_HOURS = 24 * 30
DIRECTOR_MAX_AGE_HOURS = 24 * 30

UNRATED_CERT = "NR"


def _exit_on_bad_key(e: requests.HTTPError) -> None:
    if e.response is not None and e.response.status_code == 401:
        sys.exit(
            "\nTMDB rejected the API key (401 Unauthorized). Double-check "
            "TMDB_API_KEY in .env -- see README.md for how to get one."
        )


class Enricher:
    def __init__(self, config, session: requests.Session, tmdb: TMDBClient, cache: dict):
        self.config = config
        self.session = session
        self.tmdb = tmdb
        self.cache = cache

    # ---- identity -----------------------------------------------------------

    def tmdb_id_for_slug(self, slug: str) -> int | None:
        entry = cache_mod.get_film_id_entry(self.cache, slug)
        if entry is not None:
            return entry["tmdb_id"]
        tmdb_id = letterboxd_client.resolve_tmdb_id(slug, session=self.session)
        time.sleep(REQUEST_DELAY_SECONDS)
        if tmdb_id is not None:
            cache_mod.set_film_id_entry(self.cache, slug, tmdb_id, None)
        return tmdb_id

    def resolve_export_film(self, uri: str, title: str, year: int | None) -> tuple[str | None, int | None]:
        """Maps a film from a Letterboxd data export to (slug, tmdb_id).

        Tries a TMDB title+year search first (a fast API call, no scraping),
        accepting it only on an exact title and year match; otherwise
        follows the export's boxd.it link to the film page, which is exact
        but slower. Cached either way."""
        cached = self.cache["uri_slugs"].get(uri)
        if cached is not None:
            return cached.get("slug"), cached.get("tmdb_id")

        slug, tmdb_id = None, None
        if title and year:
            try:
                hit = self.tmdb.search_movie(title, year)
            except requests.HTTPError as e:
                _exit_on_bad_key(e)
                hit = None
            if hit and _same_film(hit, title, year):
                tmdb_id = hit["id"]
        if tmdb_id is None:
            try:
                slug, tmdb_id = letterboxd_client.resolve_film_uri(uri, session=self.session)
            except requests.RequestException:
                slug, tmdb_id = None, None
            time.sleep(REQUEST_DELAY_SECONDS)

        self.cache["uri_slugs"][uri] = {"slug": slug, "tmdb_id": tmdb_id}
        return slug, tmdb_id

    # ---- TMDB data ----------------------------------------------------------

    def details(self, tmdb_id: int) -> dict | None:
        data = cache_mod.get_details_entry(self.cache, tmdb_id, self.config.country, DETAILS_MAX_AGE_HOURS)
        if data is not None:
            return data
        try:
            full = self.tmdb.get_movie_full(tmdb_id)
        except requests.HTTPError as e:
            _exit_on_bad_key(e)
            return None
        data = summarize_details(full, self.config.country)
        cache_mod.set_details_entry(self.cache, tmdb_id, self.config.country, data)
        return data

    def services(self, tmdb_id: int, title: str) -> dict[str, dict]:
        results = None if self.config.force_refresh else cache_mod.get_provider_entry(
            self.cache, tmdb_id, self.config.country, self.config.provider_max_age_hours
        )
        if results is None:
            try:
                results = self.tmdb.get_watch_providers(tmdb_id)
            except requests.HTTPError as e:
                _exit_on_bad_key(e)
                raise
            cache_mod.set_provider_entry(self.cache, tmdb_id, self.config.country, results)
            time.sleep(REQUEST_DELAY_SECONDS)

        services, _link = classify(results, self.config.country)
        for key, svc in services.items():
            if svc["available"]:
                svc["url"] = search_url(key, svc["label"], svc["matched"], title)
        return services

    def directed_films(self, person_id: int) -> list[dict]:
        """A director's filmography (directing credits only), condensed."""
        films = cache_mod.get_director_entry(self.cache, person_id, DIRECTOR_MAX_AGE_HOURS)
        if films is not None:
            return films
        try:
            credits = self.tmdb.get_person_movie_credits(person_id)
        except requests.HTTPError as e:
            _exit_on_bad_key(e)
            return []
        films = [
            {
                "id": c["id"],
                "title": c.get("title"),
                "release_date": c.get("release_date") or None,
                "vote_count": c.get("vote_count") or 0,
                "vote_average": c.get("vote_average") or 0,
            }
            for c in credits.get("crew", [])
            if c.get("job") == "Director" and c.get("id")
        ]
        cache_mod.set_director_entry(self.cache, person_id, films)
        return films

    # ---- rows ---------------------------------------------------------------

    def build_row(
        self,
        *,
        title: str,
        year: int | None,
        letterboxd_url: str,
        tmdb_id: int | None = None,
        slug: str | None = None,
        my_rating: float | None = None,
        reason: str | None = None,
        rank: int | None = None,
    ) -> dict[str, Any]:
        """Everything the page template needs for one film card. Pass either
        a known `tmdb_id` or a Letterboxd `slug` to resolve one from."""
        if tmdb_id is None and slug:
            tmdb_id = self.tmdb_id_for_slug(slug)
        row: dict[str, Any] = {
            "title": title,
            "year": year,
            "letterboxd_url": letterboxd_url,
            "poster_url": None,
            "services": {key: {"label": label, "available": False, "matched": []} for key, label, _ in SERVICE_DEFINITIONS},
            "any_free": False,
            "genres": [],
            "certification": UNRATED_CERT,
            "directors": [],
            "my_rating": my_rating,
            "reason": reason,
            "rank": rank,
            "tmdb_id": tmdb_id,
            "resolved": tmdb_id is not None,
        }
        if tmdb_id is None:
            return row

        details = self.details(tmdb_id) or {}
        row["poster_url"] = poster_url(details.get("poster_path"))
        row["genres"] = details.get("genres") or []
        row["certification"] = details.get("certification") or UNRATED_CERT
        row["directors"] = [d["name"] for d in details.get("directors") or []]
        row["year"] = year or details.get("year")
        row["services"] = self.services(tmdb_id, title)
        row["any_free"] = any(s["available"] for s in row["services"].values())
        return row


def _same_film(hit: dict, title: str, year: int) -> bool:
    def norm(s: str) -> str:
        return "".join(ch for ch in s.lower() if ch.isalnum())

    hit_year = (hit.get("release_date") or "")[:4]
    titles = {norm(hit.get("title") or ""), norm(hit.get("original_title") or "")}
    return norm(title) in titles and hit_year == str(year)


def progress_line(row: dict) -> str:
    if not row["resolved"]:
        return "-- no TMDB match"
    free = ", ".join(k for k, s in row["services"].items() if s["available"])
    return "-> " + (free or "not free anywhere")
