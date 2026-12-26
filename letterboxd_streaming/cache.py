"""A small on-disk JSON cache so re-running the script doesn't re-scrape
every film's Letterboxd page or re-hit TMDB unnecessarily.

Sections:
  - film_ids:  slug -> {tmdb_id, poster_path}      (cached indefinitely --
    a film's identity/poster doesn't meaningfully change)
  - providers: tmdb_id -> {checked_at, country, results}   (cached with a
    time-to-live, since streaming availability changes over time)
  - details:   tmdb_id -> {checked_at, country, data}   genres, certification,
    directors, TMDB recommendations (long TTL -- recommendations drift slowly)
  - directors: person_id -> {checked_at, films}   a director's filmography
  - uri_slugs: boxd.it short link (from a Letterboxd export) -> film slug
  - lists:     the registry of generated pages, for the landing page
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


SECTIONS = ("film_ids", "providers", "details", "directors", "uri_slugs", "lists")


def load(cache_path: Path) -> dict[str, Any]:
    data: dict[str, Any] = {}
    if cache_path.exists():
        try:
            data = json.loads(cache_path.read_text())
        except (json.JSONDecodeError, OSError):
            data = {}
    for section in SECTIONS:
        data.setdefault(section, {})
    return data


def _is_fresh(checked_at: str, max_age_hours: float) -> bool:
    age = datetime.now(timezone.utc) - datetime.fromisoformat(checked_at)
    return age.total_seconds() / 3600 <= max_age_hours


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def save(cache_path: Path, data: dict[str, Any]) -> None:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(data, indent=2, sort_keys=True))


def get_film_id_entry(cache: dict, slug: str) -> dict | None:
    return cache["film_ids"].get(slug)


def set_film_id_entry(cache: dict, slug: str, tmdb_id: int, poster_path: str | None) -> None:
    cache["film_ids"][slug] = {"tmdb_id": tmdb_id, "poster_path": poster_path}


def get_provider_entry(cache: dict, tmdb_id: int, country: str, max_age_hours: float) -> dict | None:
    entry = cache["providers"].get(str(tmdb_id))
    if not entry or entry.get("country") != country:
        return None
    if not _is_fresh(entry["checked_at"], max_age_hours):
        return None
    return entry["results"]


def set_provider_entry(cache: dict, tmdb_id: int, country: str, results: dict) -> None:
    cache["providers"][str(tmdb_id)] = {
        "checked_at": _now(),
        "country": country,
        "results": results,
    }


def get_details_entry(cache: dict, tmdb_id: int, country: str, max_age_hours: float) -> dict | None:
    entry = cache["details"].get(str(tmdb_id))
    if not entry or entry.get("country") != country or not _is_fresh(entry["checked_at"], max_age_hours):
        return None
    return entry["data"]


def set_details_entry(cache: dict, tmdb_id: int, country: str, data: dict) -> None:
    cache["details"][str(tmdb_id)] = {"checked_at": _now(), "country": country, "data": data}


def get_director_entry(cache: dict, person_id: int, max_age_hours: float) -> list | None:
    entry = cache["directors"].get(str(person_id))
    if not entry or not _is_fresh(entry["checked_at"], max_age_hours):
        return None
    return entry["films"]


def set_director_entry(cache: dict, person_id: int, films: list) -> None:
    cache["directors"][str(person_id)] = {"checked_at": _now(), "films": films}


def get_lists(cache: dict) -> dict[str, dict]:
    """The registry of every list this script has ever generated a page
    for -- keyed by slug -- so the landing page can link to lists that
    weren't part of *this* run (e.g. `--list-url` was used for just one)."""
    return cache["lists"]


def set_list_entry(cache: dict, slug: str, **fields: Any) -> None:
    cache["lists"][slug] = fields
