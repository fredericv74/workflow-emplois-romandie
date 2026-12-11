"""Collecte des offres d'emploi jobup.ch pour dessinateur projeteur / projeteur."""

from __future__ import annotations

import asyncio
import json
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Any

from pydantic import BaseModel

SEARCH_URL = "https://www.jobup.ch/fr/emplois/"
JOBS_CH_URL = "https://www.jobs.ch/fr/offres-emplois/"
USER_AGENT = "Mozilla/5.0 (compatible; emplois-romandie-workflow/0.1)"

TERMS = ["dessinateur projeteur", "projeteur"]

REQUIRED_TITLE_PATTERN = re.compile(r"dessinat|projeteur", re.IGNORECASE)

# Mots-clés exclus de l'intitulé, compares sans accents ni casse.
EXCLUDED_TITLE_PATTERN = re.compile(r"electricit|architecte", re.IGNORECASE)


def is_excluded_title(title: str) -> bool:
    """Vrai si l'intitulé contient un mot-clé exclu (sans sensibilité aux accents)."""
    normalized = "".join(
        ch
        for ch in unicodedata.normalize("NFD", title)
        if not unicodedata.combining(ch)
    )
    return bool(EXCLUDED_TITLE_PATTERN.search(normalized))

REGIONS: list[tuple[str, int]] = [
    ("Canton de Genève", 34),
    ("Canton de Vaud", 52),
    ("Région Vaud / Valais", 10),
]


class JobOffer(BaseModel):
    job_id: str
    title: str
    company: str
    location: str
    url: str
    posted_at: datetime
    contract_type: str = ""
    region_label: str
    term: str
    source: str = "jobup.ch"


def _extract_job_postings(html: str) -> list[dict[str, Any]]:
    """Extrait les blocs JobPosting des <script type="application/ld+json">."""
    postings: list[dict[str, Any]] = []
    for match in re.finditer(
        r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>',
        html,
        re.DOTALL,
    ):
        try:
            data = json.loads(match.group(1))
        except json.JSONDecodeError:
            continue
        items = data if isinstance(data, list) else [data]
        for item in items:
            if not isinstance(item, dict):
                continue
            if item.get("@type") == "JobPosting":
                postings.append(item)
            elif item.get("@type") == "ItemList":
                for element in item.get("itemListElement", []):
                    job = element.get("item", {})
                    if isinstance(job, dict) and job.get("@type") == "JobPosting":
                        postings.append(job)
    return postings


def _parse_posting(
    job: dict[str, Any],
    region_label: str,
    term: str,
    source: str = "jobup.ch",
) -> JobOffer | None:
    job_id = (job.get("identifier") or {}).get("value") or ""
    title = job.get("title") or ""
    if not job_id or not title:
        return None
    posted_raw = job.get("datePosted")
    try:
        posted_at = datetime.fromisoformat(posted_raw)
    except (TypeError, ValueError):
        return None
    if posted_at.tzinfo is None:
        posted_at = posted_at.replace(tzinfo=timezone.utc)
    organization = job.get("hiringOrganization") or {}
    location = ((job.get("jobLocation") or {}).get("address") or {}).get(
        "addressLocality", ""
    )
    return JobOffer(
        job_id=job_id,
        title=title,
        company=organization.get("name", ""),
        location=location,
        url=job.get("url", ""),
        posted_at=posted_at,
        contract_type=job.get("employmentType", ""),
        region_label=region_label,
        term=term,
        source=source,
    )


async def fetch_search(
    client: "httpx.AsyncClient",
    term: str,
    region_label: str,
    region_code: int,
    cache: dict[str, JobOffer | None] | None = None,
) -> list[JobOffer]:
    return await _fetch_site(
        client,
        SEARCH_URL,
        origin="https://www.jobup.ch",
        detail_pattern=re.compile(r'href="(/fr/emplois/detail/[0-9a-f-]+/)"'),
        term=term,
        region_label=region_label,
        region_code=region_code,
        source="jobup.ch",
        cache=cache,
    )


async def fetch_jobs_ch_search(
    client: "httpx.AsyncClient",
    term: str,
    region_label: str,
    region_code: int,
    cache: dict[str, JobOffer | None] | None = None,
) -> list[JobOffer]:
    """Source supplementaire jobs.ch (meme groupe que jobup.ch : les doublons
    sont ecartes par l'identifiant d'offre commun)."""
    return await _fetch_site(
        client,
        JOBS_CH_URL,
        origin="https://www.jobs.ch",
        detail_pattern=re.compile(r'href="(/fr/offres-emplois/detail/[0-9a-f-]+/)"'),
        term=term,
        region_label=region_label,
        region_code=region_code,
        source="jobs.ch",
        cache=cache,
    )


async def _fetch_detail(
    client: "httpx.AsyncClient",
    url: str,
    term: str,
    region_label: str,
    source: str,
    semaphore: asyncio.Semaphore,
) -> JobOffer | None:
    import httpx

    async with semaphore:
        try:
            response = await client.get(url, headers={"User-Agent": USER_AGENT})
            response.raise_for_status()
        except httpx.HTTPError:
            return None
    for job in _extract_job_postings(response.text):
        offer = _parse_posting(job, region_label, term, source)
        if offer is not None:
            return offer
    return None


async def _fetch_site(
    client: "httpx.AsyncClient",
    url: str,
    origin: str,
    detail_pattern: re.Pattern[str],
    term: str,
    region_label: str,
    region_code: int,
    source: str,
    cache: dict[str, JobOffer | None] | None,
) -> list[JobOffer]:
    """Les pages de resultats n'embarquent plus de donnees structurees :
    on recupere les liens d'offres puis les donnees sur chaque page detail."""
    if cache is None:
        cache = {}
    response = await client.get(
        url,
        params={"term": term, "region": region_code},
        headers={"User-Agent": USER_AGENT},
    )
    response.raise_for_status()
    hrefs = list(dict.fromkeys(detail_pattern.findall(response.text)))
    semaphore = asyncio.Semaphore(8)

    async def get_offer(href: str) -> JobOffer | None:
        absolute = f"{origin}{href}" if href.startswith("/") else href
        if absolute not in cache:
            cache[absolute] = await _fetch_detail(
                client, absolute, term, region_label, source, semaphore
            )
        return cache[absolute]

    results = await asyncio.gather(*(get_offer(href) for href in hrefs))
    return [offer for offer in results if offer is not None]


async def resolve_max_age_days(max_age_days: int | None) -> int:
    """Fenetre automatique : 3 jours le lundi (tout le week-end), 1 jour sinon."""
    if max_age_days is not None:
        return max_age_days
    now = datetime.now(timezone.utc)
    return 3 if now.weekday() == 0 else 1


async def collect_offers(max_age_days: int | None = None) -> list[JobOffer]:
    import httpx

    days = await resolve_max_age_days(max_age_days)
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    seen: dict[str, JobOffer] = {}
    detail_cache: dict[str, JobOffer | None] = {}
    async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
        for term in TERMS:
            for region_label, region_code in REGIONS:
                for offer in await fetch_search(
                    client, term, region_label, region_code, detail_cache
                ):
                    if (
                        offer.posted_at >= cutoff
                        and REQUIRED_TITLE_PATTERN.search(offer.title)
                        and not is_excluded_title(offer.title)
                        and offer.job_id not in seen
                    ):
                        seen[offer.job_id] = offer
        for term in TERMS:
            for region_label, region_code in REGIONS:
                for offer in await fetch_jobs_ch_search(
                    client, term, region_label, region_code, detail_cache
                ):
                    if (
                        offer.posted_at >= cutoff
                        and REQUIRED_TITLE_PATTERN.search(offer.title)
                        and not is_excluded_title(offer.title)
                        and offer.job_id not in seen
                    ):
                        seen[offer.job_id] = offer
    return sorted(seen.values(), key=lambda o: o.posted_at, reverse=True)


def build_subject(offers: list[JobOffer], day: datetime) -> str:
    day_str = day.strftime("%d/%m/%Y")
    return f"Rapport emplois {day_str} : {len(offers)} offre(s) dessinateur projeteur / projeteur (GE-VD-VS)"


def build_html(offers: list[JobOffer], day: datetime) -> str:
    day_str = day.strftime("%d/%m/%Y")
    if not offers:
        return (
            f"<p>Bonjour Frédéric,</p>"
            f"<p>Aucune nouvelle offre <b>dessinateur projeteur / projeteur</b> "
            f"publiée depuis hier sur jobup.ch et jobs.ch pour Genève, Vaud et Valais (rapport du {day_str}).</p>"
            f"<p>Recherches utilisées : « dessinateur projeteur » et « projeteur ».</p>"
        )
    by_region: dict[str, list[JobOffer]] = {}
    for offer in offers:
        by_region.setdefault(offer.region_label, []).append(offer)
    rows = []
    for offer in offers:
        posted = offer.posted_at.strftime("%d/%m/%Y")
        rows.append(
            "<tr>"
            f'<td><a href="{offer.url}">{offer.title}</a></td>'
            f"<td>{offer.company}</td>"
            f"<td>{offer.location}</td>"
            f"<td>{offer.contract_type}</td>"
            f"<td>{posted}</td>"
            "</tr>"
        )
    sections = []
    for region_label, region_offers in by_region.items():
        sections.append(f"<li><b>{region_label}</b> : {len(region_offers)} offre(s)</li>")
    return (
        f"<p>Bonjour Frédéric,</p>"
        f"<p>Voici le rapport du <b>{day_str}</b> : "
        f"<b>{len(offers)}</b> offre(s) publiée(s) récemment sur jobup.ch et jobs.ch.</p>"
        f"<ul>{''.join(sections)}</ul>"
        '<table border="1" cellpadding="6" cellspacing="0" style="border-collapse:collapse;">'
        "<tr style=\"background-color:#e8eef7;\"><th>Poste</th><th>Entreprise</th><th>Lieu</th><th>Contrat</th><th>Publié le</th></tr>"
        f"{''.join(rows)}"
        "</table>"
        "<p style=\"color:#666;font-size:12px;\">Sources : jobup.ch et jobs.ch — recherches « dessinateur projeteur » et « projeteur », régions Genève, Vaud, Vaud/Valais. Doublons écartés automatiquement.</p>"
    )
