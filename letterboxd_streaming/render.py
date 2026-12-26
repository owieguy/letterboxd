"""Renders the collected film + streaming-availability data to a single
static HTML file using the Jinja2 template in templates/index.html.jinja.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader

from .providers import SERVICE_DEFINITIONS

TEMPLATE_DIR = Path(__file__).resolve().parent.parent / "templates"


# Display order for age ratings; anything unlisted (other countries'
# systems) sorts after these, alphabetically, with "NR" (unrated) last.
CERT_ORDER = ["G", "PG", "PG-13", "R", "NC-17"]


def _cert_sort_key(cert: str) -> tuple:
    if cert in CERT_ORDER:
        return (0, CERT_ORDER.index(cert), "")
    if cert == "NR":
        return (2, 0, "")
    return (1, 0, cert)


def _breakdown(films: list[dict[str, Any]], values_of, order_key=None) -> list[dict[str, Any]]:
    """Count (and, where you rated them, average your rating) per value --
    e.g. per genre or per age rating -- for the breakdown bar charts."""
    counts: Counter = Counter()
    rating_sums: Counter = Counter()
    rating_counts: Counter = Counter()
    free_counts: Counter = Counter()
    for f in films:
        for v in values_of(f):
            counts[v] += 1
            if f["any_free"]:
                free_counts[v] += 1
            if f.get("my_rating") is not None:
                rating_sums[v] += f["my_rating"]
                rating_counts[v] += 1
    keys = sorted(counts, key=order_key) if order_key else [k for k, _ in counts.most_common()]
    peak = max(counts.values(), default=0)
    total = len(films)
    return [
        {
            "value": k,
            "count": counts[k],
            "free": free_counts[k],
            "avg_rating": round(rating_sums[k] / rating_counts[k], 2) if rating_counts[k] else None,
            "rated": rating_counts[k],
            "pct_of_max": round(100 * counts[k] / peak) if peak else 0,
            "pct_of_total": round(100 * counts[k] / total) if total else 0,
        }
        for k in keys
    ]


def render_page(
    *,
    list_title: str,
    list_url: str,
    country: str,
    source_label: str = "this Letterboxd list",
    intro: str | None = None,
    default_sort: str = "title",
    films: list[dict[str, Any]],
    unresolved_count: int,
    output_path: Path,
    back_to_index: str | None = None,
    refresh_workflow_url: str | None = None,
) -> None:
    env = Environment(loader=FileSystemLoader(str(TEMPLATE_DIR)), autoescape=True)
    template = env.get_template("index.html.jinja")

    service_labels = [(key, label) for key, label, _ in SERVICE_DEFINITIONS]

    total_films = len(films)
    free_count = sum(1 for f in films if f["any_free"])

    # Per-service counts, sorted descending, for the summary bar chart --
    # magnitude comparison across a fixed set of named categories. Some
    # "services" (namely the free/ad-supported catch-all) are really an
    # umbrella over several distinct real platforms (Tubi, Pluto TV, ...) --
    # tally which specific ones actually matched so the chart/tooltip can
    # name them rather than just the umbrella label.
    service_counts = []
    for key, label in service_labels:
        matched_platforms = Counter()
        count = 0
        for f in films:
            svc = f["services"][key]
            if svc["available"]:
                count += 1
                matched_platforms.update(svc["matched"])
        breakdown = [
            {"name": name, "count": n}
            for name, n in matched_platforms.most_common()
        ]
        service_counts.append(
            {
                "key": key,
                "label": label,
                "count": count,
                # only meaningful when the umbrella covers >1 distinct platform
                "breakdown": breakdown if len(breakdown) > 1 else [],
            }
        )
    service_counts.sort(key=lambda row: row["count"], reverse=True)

    max_service_count = max((row["count"] for row in service_counts), default=0)
    for row in service_counts:
        row["pct_of_max"] = round(100 * row["count"] / max_service_count) if max_service_count else 0
        row["pct_of_total"] = round(100 * row["count"] / total_films) if total_films else 0

    genre_breakdown = _breakdown(films, lambda f: f.get("genres") or ["Unknown"])
    cert_breakdown = _breakdown(films, lambda f: [f.get("certification") or "NR"], order_key=_cert_sort_key)
    has_my_ratings = any(f.get("my_rating") is not None for f in films)
    has_reasons = any(f.get("reason") for f in films)

    html = template.render(
        list_title=list_title,
        list_url=list_url,
        source_label=source_label,
        intro=intro,
        default_sort=default_sort,
        genre_breakdown=genre_breakdown,
        cert_breakdown=cert_breakdown,
        has_my_ratings=has_my_ratings,
        has_reasons=has_reasons,
        country=country,
        films=films,
        service_labels=service_labels,
        service_counts=service_counts,
        total_films=total_films,
        free_count=free_count,
        unresolved_count=unresolved_count,
        generated_at=datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %Z"),
        back_to_index=back_to_index,
        refresh_workflow_url=refresh_workflow_url,
    )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(html)


def render_landing(*, lists: dict[str, dict], country: str, output_path: Path,
                    refresh_workflow_url: str | None = None,
                    section_order: list[str] | None = None) -> None:
    """Renders the hub page linking out to every generated page, grouped
    into sections (your ratings pages first, then the lists)."""
    env = Environment(loader=FileSystemLoader(str(TEMPLATE_DIR)), autoescape=True)
    template = env.get_template("landing.html.jinja")

    order = section_order or []
    grouped: dict[str, list[dict]] = {}
    for row in lists.values():
        # Entries written before sections existed are plain lists.
        grouped.setdefault(row.get("section") or "Lists", []).append(row)
    sections = [
        {"title": name, "pages": sorted(grouped[name], key=lambda r: r["title"].lower())}
        for name in sorted(grouped, key=lambda n: (order.index(n) if n in order else len(order), n))
    ]

    html = template.render(
        sections=sections,
        page_count=len(lists),
        country=country,
        generated_at=datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %Z"),
        refresh_workflow_url=refresh_workflow_url,
    )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(html)
