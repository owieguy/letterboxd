"""Your Letterboxd ratings, and the two recommenders built on them.

Ratings come from Letterboxd's own data export (Settings -> Data -> Export
your data), which is a zip of CSVs. We read:
  - ratings.csv  (Date, Name, Year, Letterboxd URI, Rating)  -- required
  - watched.csv  (Date, Name, Year, Letterboxd URI)          -- optional,
    so films you've seen but never rated aren't recommended back to you

Recommenders:
  - "Based on other users": TMDB's per-film recommendations are built from
    what other users who liked that film also liked. Every film you rated
    votes for its recommendations, weighted by how far your rating sits
    above (or below) your own average -- so a 5-star seed pulls hard, a
    2-star seed pushes its recommendations down.
  - "Based on directors": your average rating per director, shrunk toward
    your overall average so one lucky film doesn't top the chart, then the
    unseen films of the directors you rate highest.
"""
from __future__ import annotations

import csv
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path


@dataclass
class ExportFilm:
    title: str
    year: int | None
    uri: str
    rating: float | None = None
    slug: str | None = None
    tmdb_id: int | None = None


@dataclass
class Recommendation:
    tmdb_id: int
    score: float
    reason: str
    because: list[str] = field(default_factory=list)


def _read_csv(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def _year(raw: str | None) -> int | None:
    raw = (raw or "").strip()
    return int(raw) if raw.isdigit() else None


def load_export(export_dir: Path) -> tuple[list[ExportFilm], list[ExportFilm]]:
    """Returns (rated films, watched films). Both empty if there's no export."""
    rated = []
    for row in _read_csv(export_dir / "ratings.csv"):
        try:
            rating = float(row.get("Rating") or "")
        except ValueError:
            continue
        rated.append(ExportFilm(row.get("Name", ""), _year(row.get("Year")), row.get("Letterboxd URI", ""), rating))
    watched = [
        ExportFilm(row.get("Name", ""), _year(row.get("Year")), row.get("Letterboxd URI", ""))
        for row in _read_csv(export_dir / "watched.csv")
    ]
    return rated, watched


def stars(rating: float | None) -> str:
    if rating is None:
        return ""
    whole = int(rating)
    return "★" * whole + ("½" if rating - whole >= 0.5 else "")


# ---------------------------------------------------------------------------
# Based on other users
# ---------------------------------------------------------------------------

USER_RECS_LIMIT = 75

# A film's TMDB score blended toward a typical score until it has enough
# votes to stand on its own -- an 8.0 from 400 votes (often a niche or kids'
# release) shouldn't beat an 8.4 from 15,000.
_PRIOR_SCORE = 6.5
_PRIOR_VOTES = 1000


def weighted_score(details: dict) -> float:
    v = details.get("vote_count") or 0
    r = details.get("vote_average") or 0
    return (v * r + _PRIOR_VOTES * _PRIOR_SCORE) / (v + _PRIOR_VOTES)

# TMDB's raw recommendations lean on popularity (sequels, franchise
# filler). The strongest candidates are re-ranked by how well-reviewed they
# are: score x (weighted TMDB score - 5) / 2 -- a 7.0 keeps its score, an 8.0
# gets 1.5x, a 6.0 half -- and barely-logged films are dropped.
_RERANK_POOL = 200
_MIN_REC_VOTES = 200
# A film's TMDB recommendations are ordered best-first; the 1st counts fully,
# the 20th about half as much.
_POSITION_DECAY = 40


def recommend_from_users(rated: list[ExportFilm], details_for, exclude: set[int]) -> list[Recommendation]:
    seeds = [f for f in rated if f.tmdb_id is not None]
    if not seeds:
        return []
    mean = sum(f.rating for f in seeds) / len(seeds)

    scores: dict[int, float] = defaultdict(float)
    contributions: dict[int, list[tuple[float, ExportFilm]]] = defaultdict(list)
    for seed in seeds:
        weight = seed.rating - mean
        if weight == 0:
            continue
        recs = (details_for(seed.tmdb_id) or {}).get("recommendations") or []
        for position, rec_id in enumerate(recs):
            if rec_id in exclude:
                continue
            contribution = weight * (1 - position / _POSITION_DECAY)
            scores[rec_id] += contribution
            contributions[rec_id].append((contribution, seed))

    pool = sorted((tid for tid, s in scores.items() if s > 0), key=lambda t: scores[t], reverse=True)[:_RERANK_POOL]
    for tid in pool:
        d = details_for(tid) or {}
        if (d.get("vote_count") or 0) < _MIN_REC_VOTES:
            scores[tid] = 0
        else:
            scores[tid] *= max(weighted_score(d) - 5, 0) / 2
    ranked = sorted((tid for tid in pool if scores[tid] > 0), key=lambda t: scores[t], reverse=True)
    out = []
    for tid in ranked[:USER_RECS_LIMIT]:
        top = [seed for c, seed in sorted(contributions[tid], key=lambda cs: cs[0], reverse=True) if c > 0][:3]
        names = [f"{s.title} {stars(s.rating)}" for s in top]
        out.append(
            Recommendation(
                tmdb_id=tid,
                score=round(scores[tid], 3),
                reason="Because you rated " + ", ".join(names),
                because=[s.title for s in top],
            )
        )
    return out


# ---------------------------------------------------------------------------
# Based on directors
# ---------------------------------------------------------------------------

TOP_DIRECTORS = 15
FILMS_PER_DIRECTOR = 6
MIN_RATED_FILMS_PER_DIRECTOR = 2
# Pretend every director also has this many films rated at your average --
# keeps a single 5-star film from outranking a director you've rated
# consistently well across many films.
_SHRINKAGE = 2
# Skip shorts, unreleased projects and obscure entries nobody's logged.
MIN_VOTE_COUNT = 100
MIN_RUNTIME_MINUTES = 60


def director_affinities(rated: list[ExportFilm], details_for) -> list[dict]:
    """Per-director stats over your rated films, best first. Directors with
    fewer than MIN_RATED_FILMS_PER_DIRECTOR rated films are left out."""
    seeds = [f for f in rated if f.tmdb_id is not None]
    if not seeds:
        return []
    mean = sum(f.rating for f in seeds) / len(seeds)

    by_director: dict[int, dict] = {}
    for f in seeds:
        for d in (details_for(f.tmdb_id) or {}).get("directors") or []:
            entry = by_director.setdefault(d["id"], {"id": d["id"], "name": d["name"], "ratings": [], "films": []})
            entry["ratings"].append(f.rating)
            entry["films"].append(f.title)

    rows = []
    for d in by_director.values():
        n = len(d["ratings"])
        if n < MIN_RATED_FILMS_PER_DIRECTOR:
            continue
        avg = sum(d["ratings"]) / n
        affinity = (sum(d["ratings"]) + _SHRINKAGE * mean) / (n + _SHRINKAGE)
        rows.append({**d, "count": n, "average": round(avg, 2), "affinity": round(affinity, 3), "mean": mean})
    rows.sort(key=lambda r: (r["affinity"], r["count"]), reverse=True)
    return rows


def recommend_from_directors(rated: list[ExportFilm], details_for, directed_films_for, exclude: set[int]) -> tuple[list[Recommendation], list[dict]]:
    """Returns (recommendations, the director rows they came from)."""
    affinities = director_affinities(rated, details_for)
    if not affinities:
        return [], []
    mean = affinities[0]["mean"]
    top = [d for d in affinities if d["affinity"] > mean][:TOP_DIRECTORS]

    today = date.today().isoformat()
    seen: set[int] = set()
    out: list[Recommendation] = []
    for d in top:
        films = [
            f for f in directed_films_for(d["id"])
            if f["id"] not in exclude
            and f["id"] not in seen
            and f.get("release_date") and f["release_date"] <= today
            and f.get("vote_count", 0) >= MIN_VOTE_COUNT
        ]
        # Feature films only: the filmography doesn't carry runtimes, so
        # check each candidate's details (cached) to drop shorts.
        features = []
        for f in films:
            details = details_for(f["id"]) or {}
            if (details.get("runtime") or 0) >= MIN_RUNTIME_MINUTES:
                features.append((weighted_score(details), f))
        features.sort(key=lambda sf: sf[0], reverse=True)
        for quality, f in features[:FILMS_PER_DIRECTOR]:
            seen.add(f["id"])
            out.append(
                Recommendation(
                    tmdb_id=f["id"],
                    # director affinity dominates; TMDB score breaks ties within a director
                    score=round(d["affinity"] + quality / 100, 3),
                    reason=f"{d['name']} · you average {d['average']:.1f}★ across {d['count']} films",
                    because=[d["name"]],
                )
            )
    return out, top
