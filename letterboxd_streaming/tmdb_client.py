"""Thin wrapper around the subset of the TMDB v3 API this project needs:
searching for a movie by title/year (fallback matching only), fetching a
movie's details (poster, genres, certification, directors, and TMDB's
"people who liked this also liked" recommendations), a director's
filmography, and its watch/providers data (the actual
streaming-availability info, sourced from JustWatch).

Docs: https://developer.themoviedb.org/reference/intro/getting-started
"""
from __future__ import annotations

import requests

from .util import retry_request

API_BASE = "https://api.themoviedb.org/3"
REQUEST_TIMEOUT = 20
POSTER_BASE = "https://image.tmdb.org/t/p/w200"


class TMDBClient:
    def __init__(self, api_key: str, session: requests.Session | None = None):
        self.api_key = api_key
        self.session = session or requests.Session()

    def _get(self, path: str, params: dict | None = None) -> dict:
        params = dict(params or {})
        params["api_key"] = self.api_key

        def do() -> dict:
            resp = self.session.get(f"{API_BASE}{path}", params=params, timeout=REQUEST_TIMEOUT)
            resp.raise_for_status()
            return resp.json()

        return retry_request(do)

    def search_movie(self, title: str, year: int | None = None) -> dict | None:
        """Fallback lookup used only when a film's Letterboxd page has no
        linked TMDB id. Best-effort title match, optionally narrowed by
        year; returns the top result or None."""
        params = {"query": title}
        if year:
            params["year"] = year
        data = self._get("/search/movie", params)
        results = data.get("results") or []
        if not results and year:
            # retry without the year filter in case it was slightly off
            data = self._get("/search/movie", {"query": title})
            results = data.get("results") or []
        return results[0] if results else None

    def get_movie(self, tmdb_id: int) -> dict:
        return self._get(f"/movie/{tmdb_id}")

    def get_movie_full(self, tmdb_id: int) -> dict:
        """Movie details plus credits (for directors), release_dates (for
        the MPAA-style certification) and TMDB's own "people who liked this
        also liked" recommendations, in one request."""
        return self._get(
            f"/movie/{tmdb_id}",
            {"append_to_response": "credits,release_dates,recommendations"},
        )

    def get_person_movie_credits(self, person_id: int) -> dict:
        return self._get(f"/person/{person_id}/movie_credits")

    def get_watch_providers(self, tmdb_id: int) -> dict:
        """Returns the raw `results` mapping of country code -> provider
        categories (flatrate/free/ads/rent/buy), as documented at
        https://developer.themoviedb.org/reference/movie-watch-providers
        """
        data = self._get(f"/movie/{tmdb_id}/watch/providers")
        return data.get("results", {})


# Theatrical release first, then the rest -- a film's certification is
# usually set on its theatrical (3) or limited (2) release entry.
_RELEASE_TYPE_PRIORITY = {3: 0, 2: 1, 1: 2, 4: 3, 5: 4, 6: 5}


def extract_certification(release_dates: dict | None, country: str) -> str | None:
    """Picks the film's age rating (G / PG / PG-13 / R / NC-17 in the US)
    for `country` from TMDB's release_dates payload, or None if unrated."""
    for region in (release_dates or {}).get("results", []):
        if region.get("iso_3166_1") != country:
            continue
        entries = sorted(
            region.get("release_dates", []),
            key=lambda e: _RELEASE_TYPE_PRIORITY.get(e.get("type"), 9),
        )
        for e in entries:
            cert = (e.get("certification") or "").strip()
            if cert:
                return cert
    return None


def summarize_details(full: dict, country: str) -> dict:
    """Condenses a get_movie_full() response down to what the pages and the
    recommenders need, so the cache stays small."""
    release_date = full.get("release_date") or ""
    directors = [
        {"id": c["id"], "name": c["name"]}
        for c in (full.get("credits") or {}).get("crew", [])
        if c.get("job") == "Director"
    ]
    recs = [
        r["id"]
        for r in (full.get("recommendations") or {}).get("results", [])
        if r.get("id")
    ]
    return {
        "title": full.get("title"),
        "year": int(release_date[:4]) if release_date[:4].isdigit() else None,
        "release_date": release_date or None,
        "poster_path": full.get("poster_path"),
        "genres": [g["name"] for g in full.get("genres", [])],
        "certification": extract_certification(full.get("release_dates"), country),
        "directors": directors,
        "vote_average": full.get("vote_average"),
        "vote_count": full.get("vote_count"),
        "runtime": full.get("runtime"),
        "recommendations": recs,
    }


def poster_url(poster_path: str | None) -> str | None:
    return f"{POSTER_BASE}{poster_path}" if poster_path else None
