"""Zero-cost GitHub Trending scraper, 7-day breakout Search API client, and README extractor."""

from __future__ import annotations

import logging
import math
import re
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Sequence
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

from src.config import PipelineConfig
from src.models import RepoCandidate

LOGGER = logging.getLogger(__name__)

GITHUB_API_BASE = "https://api.github.com"
GITHUB_TRENDING_URLS = (
    "https://github.com/trending?since=daily",
    "https://github.com/trending/python?since=daily",
)

AI_KEYWORDS = {
    "ai",
    "llm",
    "llms",
    "agent",
    "agents",
    "agentic",
    "mcp",
    "rag",
    "gpt",
    "gemini",
    "claude",
    "openai",
    "anthropic",
    "deepseek",
    "ollama",
    "vllm",
    "transformer",
    "diffusion",
    "multimodal",
    "copilot",
    "voice",
    "tts",
    "stt",
    "ocr",
    "whisper",
    "embedding",
    "vector",
    "prompt",
    "inference",
    "fine-tuning",
    "machine-learning",
    "deep-learning",
}

PRODUCTIVITY_KEYWORDS = {
    "automation",
    "workflow",
    "cli",
    "terminal",
    "productivity",
    "self-hosted",
    "selfhosted",
    "open-source",
    "alternative",
    "devtools",
    "developer",
    "browser",
    "scraper",
    "crawl",
    "markdown",
    "notes",
    "search",
    "pdf",
    "editor",
    "ide",
    "dashboard",
    "monitor",
    "local-first",
    "privacy",
    "tool",
    "toolkit",
    "sdk",
    "api",
    "framework",
}

PREFERRED_LANGUAGES = {"python", "typescript", "rust", "go", "javascript"}

LOW_SIGNAL_PATTERNS = (
    r"^awesome[-_]",
    r"interview",
    r"roadmap",
    r"free[-_]?books",
    r"cheatsheet",
    r"leetcode",
    r"tutorial",
    r"course",
)


def parse_compact_int(raw: str) -> int:
    """Parse formatted integer text such as '12,345' or '1.2k'."""
    cleaned = raw.strip().lower().replace(",", "")
    if not cleaned:
        return 0
    match = re.search(r"(\d+(?:\.\d+)?)\s*([km])?", cleaned)
    if not match:
        return 0
    value = float(match.group(1))
    suffix = match.group(2)
    if suffix == "k":
        value *= 1000
    elif suffix == "m":
        value *= 1_000_000
    return int(value)


def clean_readme_markdown(raw_markdown: str, max_chars: int = 5000) -> str:
    """Strip visual noise from a GitHub README so the LLM focuses on value and features."""
    if not raw_markdown:
        return ""

    text = raw_markdown
    # Remove HTML comments
    text = re.sub(r"<!--.*?-->", " ", text, flags=re.DOTALL)
    # Remove markdown image badges and inline images
    text = re.sub(r"\[!\[[^\]]*\]\([^)]*\)\]\([^)]*\)", "", text)
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)
    # Remove noisy HTML tags while keeping readable text inside tags
    text = re.sub(r"<(img|picture|source|video|svg|style|script)[^>]*>.*?</\1>", " ", text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"<(img|br|hr|source)[^>]*/?>", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"</?(div|p|span|a|h[1-6]|center|align|strong|em|b|i|table|tr|td|th|thead|tbody|details|summary)[^>]*>", " ", text, flags=re.IGNORECASE)
    # Simplify markdown links: [label](url) -> label
    text = re.sub(r"\[([^\]]+)\]\((?:https?://|mailto:|#)[^)]*\)", r"\1", text)
    # Remove long code blocks beyond 400 chars so prose value propositions survive
    def _trim_code_block(match: re.Match) -> str:
        block = match.group(0)
        return block if len(block) <= 400 else "\n[code snippet omitted]\n"

    text = re.sub(r"```.*?```", _trim_code_block, text, flags=re.DOTALL)
    # Normalize whitespace
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    compact_lines: List[str] = []
    blank_streak = 0
    for line in lines:
        if not line:
            blank_streak += 1
            if blank_streak <= 1:
                compact_lines.append("")
            continue
        blank_streak = 0
        # Drop pure separator lines or badge-only remnants
        if re.fullmatch(r"[-=*_|:\s]+", line):
            continue
        compact_lines.append(line)

    cleaned = "\n".join(compact_lines).strip()
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars].rsplit(" ", 1)[0].strip() + "..."
    return cleaned


def parse_trending_html(html: str, source_label: str = "trending") -> List[RepoCandidate]:
    """Parse repository rows from GitHub Trending HTML."""
    soup = BeautifulSoup(html, "html.parser")
    candidates: List[RepoCandidate] = []

    for article in soup.select("article.Box-row"):
        link = article.select_one("h2 a[href]")
        if not link:
            continue
        href = (link.get("href") or "").strip()
        parts = [p for p in href.split("/") if p]
        if len(parts) < 2:
            continue
        full_name = f"{parts[0]}/{parts[1]}"
        url = f"https://github.com/{full_name}"

        desc_el = article.select_one("p")
        description = " ".join(desc_el.get_text(" ", strip=True).split()) if desc_el else ""

        lang_el = article.select_one('span[itemprop="programmingLanguage"]')
        language = lang_el.get_text(strip=True) if lang_el else ""

        stars = 0
        stars_link = article.select_one(f'a[href="/{full_name}/stargazers"]')
        if stars_link:
            stars = parse_compact_int(stars_link.get_text(strip=True))

        forks = 0
        forks_link = article.select_one(f'a[href="/{full_name}/forks"]')
        if forks_link:
            forks = parse_compact_int(forks_link.get_text(strip=True))

        stars_today = 0
        today_span = article.select_one("span.d-inline-block.float-sm-right")
        if today_span:
            stars_today = parse_compact_int(today_span.get_text(" ", strip=True))

        candidates.append(
            RepoCandidate(
                full_name=full_name,
                url=url,
                description=description,
                language=language,
                stars=stars,
                stars_today=stars_today,
                forks=forks,
                source=source_label,
            )
        )

    return candidates


def score_candidate(repo: RepoCandidate, now: Optional[datetime] = None) -> float:
    """Rank candidates by AI/Python/productivity relevance and star momentum."""
    now = now or datetime.now(timezone.utc)
    searchable = " ".join(
        [
            repo.full_name,
            repo.description,
            repo.language,
            " ".join(repo.topics),
        ]
    ).lower()
    tokens = set(re.findall(r"[a-z0-9][a-z0-9+-]*", searchable))

    ai_hits = len(tokens & AI_KEYWORDS)
    prod_hits = len(tokens & PRODUCTIVITY_KEYWORDS)

    score = 0.0
    # Relevance weights: heavily favor AI, agents, Python, and productivity tooling
    score += min(ai_hits, 5) * 14.0
    score += min(prod_hits, 4) * 7.5
    if repo.language.lower() == "python":
        score += 10.0
    elif repo.language.lower() in PREFERRED_LANGUAGES:
        score += 5.0

    # Momentum and community proof
    if repo.stars_today > 0:
        score += min(math.log10(repo.stars_today + 1) * 18.0, 48.0)
    if repo.stars > 0:
        score += min(math.log10(repo.stars + 1) * 9.0, 36.0)

    # Freshness boost for breakout repos created within the last 14 days
    if repo.created_at:
        try:
            created_dt = datetime.fromisoformat(repo.created_at.replace("Z", "+00:00"))
            age_days = max(0.5, (now - created_dt).total_seconds() / 86400.0)
            if age_days <= 7:
                velocity = repo.stars / age_days
                score += min(math.log10(velocity + 1) * 14.0, 35.0)
                score += 12.0
            elif age_days <= 30:
                score += 6.0
        except ValueError:
            pass

    # Penalize awesome-lists and tutorial dumps unless nothing else fits
    short_name = repo.short_name.lower()
    for pattern in LOW_SIGNAL_PATTERNS:
        if re.search(pattern, short_name) or re.search(pattern, repo.description.lower()):
            score -= 22.0
            break

    # Penalize missing description
    if not repo.description.strip():
        score -= 10.0

    return round(score, 2)


class GitHubFetcher:
    """Fetches viral AI/Python/productivity repositories from GitHub without paid APIs."""

    def __init__(self, config: PipelineConfig) -> None:
        self.config = config
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": "github-viral-x-bot/1.0 (+https://github.com)",
                "Accept-Language": "en-US,en;q=0.9",
            }
        )

    def _api_headers(self, accept: str = "application/vnd.github+json") -> Dict[str, str]:
        headers = {
            "Accept": accept,
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self.config.github_token:
            headers["Authorization"] = f"Bearer {self.config.github_token}"
        return headers

    def fetch_trending(self) -> List[RepoCandidate]:
        """Scrape public GitHub Trending pages (all languages + Python)."""
        merged: Dict[str, RepoCandidate] = {}
        for url in GITHUB_TRENDING_URLS:
            label = "trending:python" if "/python" in url else "trending:all"
            try:
                resp = self.session.get(url, timeout=self.config.request_timeout)
                resp.raise_for_status()
                parsed = parse_trending_html(resp.text, source_label=label)
                for repo in parsed:
                    key = repo.normalized_name
                    if key not in merged:
                        merged[key] = repo
                    else:
                        existing = merged[key]
                        existing.stars = max(existing.stars, repo.stars)
                        existing.stars_today = max(existing.stars_today, repo.stars_today)
                        if not existing.description and repo.description:
                            existing.description = repo.description
            except requests.RequestException as exc:
                LOGGER.warning("Failed to scrape %s: %s", url, exc)
        return list(merged.values())

    def fetch_recent_breakout(self) -> List[RepoCandidate]:
        """Query the free GitHub Search API for high-star repos created in the last N days."""
        since_date = (
            datetime.now(timezone.utc) - timedelta(days=self.config.lookback_days)
        ).strftime("%Y-%m-%d")

        queries = [
            f"created:>={since_date} stars:>={self.config.min_stars}",
            (
                f"created:>={since_date} stars:>={max(15, self.config.min_stars // 2)} "
                "(ai OR llm OR agent OR mcp OR automation)"
            ),
        ]

        merged: Dict[str, RepoCandidate] = {}
        for query in queries:
            try:
                resp = self.session.get(
                    f"{GITHUB_API_BASE}/search/repositories",
                    params={
                        "q": query,
                        "sort": "stars",
                        "order": "desc",
                        "per_page": 25,
                    },
                    headers=self._api_headers(),
                    timeout=self.config.request_timeout,
                )
                if resp.status_code == 403 and "rate limit" in resp.text.lower():
                    LOGGER.warning("GitHub Search API rate limit reached; using collected candidates.")
                    break
                resp.raise_for_status()
                items = resp.json().get("items", [])
                for item in items:
                    full_name = item.get("full_name", "").strip()
                    if not full_name:
                        continue
                    key = full_name.lower()
                    candidate = RepoCandidate(
                        full_name=full_name,
                        url=item.get("html_url") or f"https://github.com/{full_name}",
                        description=(item.get("description") or "").strip(),
                        language=(item.get("language") or "").strip(),
                        stars=int(item.get("stargazers_count") or 0),
                        forks=int(item.get("forks_count") or 0),
                        topics=[str(t) for t in (item.get("topics") or [])],
                        created_at=str(item.get("created_at") or ""),
                        source="search:7d",
                    )
                    if key not in merged or candidate.stars > merged[key].stars:
                        merged[key] = candidate
            except requests.RequestException as exc:
                LOGGER.warning("GitHub Search API query failed (%s): %s", query, exc)

        return list(merged.values())

    def fetch_candidates(self, source: Optional[str] = None) -> List[RepoCandidate]:
        """Collect, merge, deduplicate, and rank candidate repositories."""
        selected_source = (source or self.config.github_source or "hybrid").lower()
        merged: Dict[str, RepoCandidate] = {}

        batches: List[Sequence[RepoCandidate]] = []
        if selected_source in {"hybrid", "trending"}:
            batches.append(self.fetch_trending())
        if selected_source in {"hybrid", "search"}:
            batches.append(self.fetch_recent_breakout())

        for batch in batches:
            for repo in batch:
                key = repo.normalized_name
                if key not in merged:
                    merged[key] = repo
                else:
                    existing = merged[key]
                    existing.stars = max(existing.stars, repo.stars)
                    existing.stars_today = max(existing.stars_today, repo.stars_today)
                    existing.forks = max(existing.forks, repo.forks)
                    if not existing.description and repo.description:
                        existing.description = repo.description
                    if not existing.language and repo.language:
                        existing.language = repo.language
                    if not existing.created_at and repo.created_at:
                        existing.created_at = repo.created_at
                    if repo.topics:
                        existing.topics = sorted(set(existing.topics) | set(repo.topics))
                    if repo.source not in existing.source:
                        existing.source = f"{existing.source}+{repo.source}"

        ranked = list(merged.values())
        for repo in ranked:
            repo.score = score_candidate(repo)
        ranked.sort(key=lambda r: (r.score, r.stars_today, r.stars), reverse=True)
        return ranked

    def fetch_repo_by_name(self, repo_ref: str) -> RepoCandidate:
        """Fetch a single explicit repository by 'owner/name' or GitHub URL."""
        cleaned = repo_ref.strip()
        if cleaned.startswith("http://") or cleaned.startswith("https://"):
            parsed = urlparse(cleaned)
            parts = [p for p in parsed.path.split("/") if p]
            if len(parts) < 2:
                raise ValueError(f"Invalid GitHub repository URL: {repo_ref}")
            full_name = f"{parts[0]}/{parts[1]}"
        else:
            full_name = cleaned.strip("/")
            if full_name.count("/") != 1:
                raise ValueError(f"Expected 'owner/repo' format, got: {repo_ref}")

        candidate = RepoCandidate(
            full_name=full_name,
            url=f"https://github.com/{full_name}",
            source="manual",
        )
        return self.enrich_candidate(candidate)

    def enrich_candidate(self, repo: RepoCandidate) -> RepoCandidate:
        """Fetch missing repository metadata and cleaned README excerpt."""
        if not repo.topics or not repo.created_at or repo.stars == 0:
            try:
                resp = self.session.get(
                    f"{GITHUB_API_BASE}/repos/{repo.full_name}",
                    headers=self._api_headers(),
                    timeout=self.config.request_timeout,
                )
                if resp.ok:
                    data = resp.json()
                    repo.url = data.get("html_url") or repo.url
                    repo.description = (data.get("description") or repo.description or "").strip()
                    repo.language = (data.get("language") or repo.language or "").strip()
                    repo.stars = max(repo.stars, int(data.get("stargazers_count") or 0))
                    repo.forks = max(repo.forks, int(data.get("forks_count") or 0))
                    repo.topics = [str(t) for t in (data.get("topics") or repo.topics)]
                    repo.created_at = str(data.get("created_at") or repo.created_at)
            except requests.RequestException as exc:
                LOGGER.warning("Could not enrich metadata for %s: %s", repo.full_name, exc)

        raw_readme = self._fetch_readme(repo.full_name)
        repo.readme_excerpt = clean_readme_markdown(raw_readme, max_chars=self.config.readme_max_chars)
        repo.score = score_candidate(repo)
        return repo

    def _fetch_readme(self, full_name: str) -> str:
        """Fetch README via GitHub API first, with zero-rate-limit raw fallback."""
        try:
            resp = self.session.get(
                f"{GITHUB_API_BASE}/repos/{full_name}/readme",
                headers=self._api_headers(accept="application/vnd.github.raw+json"),
                timeout=self.config.request_timeout,
            )
            if resp.ok and resp.text.strip():
                return resp.text
        except requests.RequestException as exc:
            LOGGER.warning("GitHub API README fetch failed for %s: %s", full_name, exc)

        for filename in ("README.md", "readme.md", "README.rst"):
            raw_url = f"https://raw.githubusercontent.com/{full_name}/HEAD/{filename}"
            try:
                resp = self.session.get(raw_url, timeout=self.config.request_timeout)
                if resp.ok and resp.text.strip():
                    return resp.text
            except requests.RequestException:
                continue

        return ""
