"""Strict X (Twitter) 280-character validation, cleaning, and safe truncation utilities."""

from __future__ import annotations

import re
import unicodedata
from typing import List, Tuple

from src.models import RepoCandidate, TweetValidationResult

MAX_TWEET_CHARS = 280
TCO_URL_LENGTH = 23
MIN_HASHTAGS = 1
MAX_HASHTAGS = 3

URL_RE = re.compile(r"https?://[^\s<>\"')]+")
HASHTAG_RE = re.compile(r"(?<!\w)#[A-Za-z][A-Za-z0-9_]{1,30}")


def _char_weight(ch: str) -> int:
    """Return X weighted character length (1 for standard BMP/Latin, 2 for wide/emoji)."""
    code = ord(ch)
    if code <= 0x10FF:
        return 1
    if 0x2000 <= code <= 0x200D or 0x2010 <= code <= 0x201F or 0x2032 <= code <= 0x2037:
        return 1
    ea = unicodedata.east_asian_width(ch)
    if ea in {"W", "F"}:
        return 2
    if code > 0xFFFF:
        return 2
    # Common BMP emoji / dingbat ranges
    if 0x2600 <= code <= 0x27BF:
        return 2
    return 1


def count_x_weighted_length(text: str) -> int:
    """Count tweet length using X rules (every URL counts as 23, emojis/wide chars as 2)."""
    if not text:
        return 0

    total = 0
    cursor = 0
    for match in URL_RE.finditer(text):
        start, end = match.span()
        for ch in text[cursor:start]:
            total += _char_weight(ch)
        total += TCO_URL_LENGTH
        cursor = end

    for ch in text[cursor:]:
        total += _char_weight(ch)

    return total


def extract_hashtags(text: str) -> List[str]:
    """Return unique hashtags preserving order."""
    seen = set()
    tags: List[str] = []
    for tag in HASHTAG_RE.findall(text or ""):
        low = tag.lower()
        if low not in seen:
            seen.add(low)
            tags.append(tag)
    return tags


def clean_model_output(raw_text: str) -> str:
    """Remove accidental markdown fences, surrounding quotes, or label prefixes."""
    text = (raw_text or "").strip()
    if not text:
        return ""

    # Strip fenced code blocks if the LLM wrapped the tweet in ```
    fence_match = re.match(r"^```(?:[a-zA-Z0-9_-]+)?\s*\n(.*?)\n```$", text, flags=re.DOTALL)
    if fence_match:
        text = fence_match.group(1).strip()

    # Strip common prefixes like "Tweet:" or "Post:"
    text = re.sub(r"^(?:tweet|post|draft)\s*:\s*", "", text, flags=re.IGNORECASE).strip()

    # Strip matching surrounding quotes
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {'"', "'"}:
        text = text[1:-1].strip()

    # Normalize excessive newlines while preserving intentional paragraph breaks
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    normalized: List[str] = []
    blank_count = 0
    for line in lines:
        if not line:
            blank_count += 1
            if blank_count <= 1 and normalized:
                normalized.append("")
            continue
        blank_count = 0
        normalized.append(line)

    return "\n".join(normalized).strip()


def infer_hashtags(repo: RepoCandidate, limit: int = 3) -> List[str]:
    """Infer 2-3 high-signal English hashtags based on repository metadata."""
    haystack = " ".join(
        [repo.full_name, repo.description, repo.language, " ".join(repo.topics), repo.readme_excerpt[:600]]
    ).lower()

    candidates: List[str] = []

    def _add(tag: str) -> None:
        if tag.lower() not in {t.lower() for t in candidates}:
            candidates.append(tag)

    if any(k in haystack for k in ("agent", "agentic", "mcp", "multi-agent")):
        _add("#AIAgents")
    if any(k in haystack for k in ("ai", "llm", "gpt", "gemini", "claude", "rag", "ollama", "inference", "model")):
        _add("#AI")
    if repo.language.lower() == "python" or "python" in haystack:
        _add("#Python")
    if any(k in haystack for k in ("cli", "terminal", "ide", "sdk", "developer", "devtools", "framework")):
        _add("#DevTools")
    if any(k in haystack for k in ("self-hosted", "selfhosted", "local-first", "privacy", "alternative")):
        _add("#SelfHosted")
    if any(k in haystack for k in ("workflow", "automation", "productivity", "notes", "browser", "pdf")):
        _add("#Productivity")

    _add("#OpenSource")
    _add("#GitHub")

    return candidates[: max(MIN_HASHTAGS, min(limit, MAX_HASHTAGS))]


def validate_tweet(
    text: str,
    expected_ref: str = "",
    require_url: bool = False,
) -> TweetValidationResult:
    """Validate a candidate tweet against length, reference, no-external-link, and hashtag constraints."""
    cleaned = clean_model_output(text)
    raw_len = len(cleaned)
    x_len = count_x_weighted_length(cleaned)
    has_http_url = bool(URL_RE.search(cleaned))
    if require_url:
        has_ref = expected_ref in cleaned if expected_ref else has_http_url
    else:
        has_ref = (expected_ref.lower() in cleaned.lower()) if expected_ref else True
    hashtags = extract_hashtags(cleaned)

    issues: List[str] = []
    if not cleaned:
        issues.append("Tweet text is empty.")
    if raw_len > MAX_TWEET_CHARS:
        issues.append(f"Raw length {raw_len} exceeds {MAX_TWEET_CHARS} characters.")
    if x_len > MAX_TWEET_CHARS:
        issues.append(f"X weighted length {x_len} exceeds {MAX_TWEET_CHARS} characters.")
    if require_url and not has_ref:
        issues.append(f"Missing required repository URL: {expected_ref}")
    if not require_url:
        if has_http_url:
            issues.append("Main tweet must not contain external http(s) URLs (algorithm penalty).")
        if expected_ref and not has_ref:
            issues.append(f"Missing repository name reference: {expected_ref}")
    if len(hashtags) < MIN_HASHTAGS:
        issues.append(f"Need at least {MIN_HASHTAGS} hashtag, found {len(hashtags)}.")
    elif len(hashtags) > MAX_HASHTAGS:
        issues.append(f"Need at most {MAX_HASHTAGS} hashtags, found {len(hashtags)}.")

    # Reject accidental JSON leakage from LLM structured-output failures
    if cleaned.lstrip().startswith("{") or '"tweet":' in cleaned or '"card_badge":' in cleaned:
        issues.append("Tweet contains raw JSON markup.")

    # Verify meaningful body content exists outside URL, repo ref, and hashtags
    body_only = URL_RE.sub("", cleaned)
    if expected_ref:
        body_only = re.sub(re.escape(expected_ref), "", body_only, flags=re.IGNORECASE)
    body_only = HASHTAG_RE.sub("", body_only).strip()
    if len(body_only) < 25:
        issues.append("Tweet body is too short after removing repo ref and hashtags.")

    return TweetValidationResult(
        is_valid=len(issues) == 0,
        raw_length=raw_len,
        x_weighted_length=x_len,
        has_url=has_http_url,
        hashtags=hashtags,
        issues=issues,
    )


def _strip_url_and_hashtags(text: str, repo_url: str) -> Tuple[str, List[str]]:
    """Separate prose body from existing URL and hashtags."""
    existing_tags = extract_hashtags(text)
    body = text.replace(repo_url, "")
    body = URL_RE.sub("", body)
    body = HASHTAG_RE.sub("", body)

    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in body.splitlines()]
    compact: List[str] = []
    for line in lines:
        if line:
            compact.append(line)
    return "\n".join(compact).strip(), existing_tags


def _trim_body_to_fit(body: str, footer: str) -> str:
    """Trim body cleanly at sentence or word boundaries so body + footer <= 280 chars."""
    separator = "\n\n" if body else ""

    def _fits(candidate_body: str) -> bool:
        composed = f"{candidate_body}{separator}{footer}" if candidate_body else footer
        return (
            len(composed) <= MAX_TWEET_CHARS
            and count_x_weighted_length(composed) <= MAX_TWEET_CHARS
        )

    if _fits(body):
        return f"{body}{separator}{footer}" if body else footer

    # First try dropping trailing lines if multiline
    lines = [ln for ln in body.splitlines() if ln.strip()]
    while len(lines) > 1:
        candidate = "\n".join(lines)
        if _fits(candidate):
            return f"{candidate}\n\n{footer}"
        lines.pop()

    single = lines[0] if lines else body
    # Iteratively shrink by word boundary while preserving an ellipsis
    words = single.split()
    while words:
        candidate = " ".join(words).rstrip(" ,;:-") + "..."
        if _fits(candidate):
            return f"{candidate}\n\n{footer}"
        words.pop()

    # Extreme fallback: character-level trim for very long single tokens
    trimmed = single
    while trimmed:
        candidate = trimmed.rstrip() + "..."
        if _fits(candidate):
            return f"{candidate}\n\n{footer}"
        trimmed = trimmed[:-1]

    return footer[:MAX_TWEET_CHARS]


def enforce_tweet_constraints(
    text: str,
    repo: RepoCandidate,
    include_url: bool = False,
) -> Tuple[str, TweetValidationResult, bool]:
    """Guarantee a tweet fits within 280 chars with repo ref (no external link by default) and 2 hashtags."""
    cleaned = clean_model_output(text)
    expected_ref = repo.url if include_url else repo.full_name
    initial_check = validate_tweet(cleaned, expected_ref, require_url=include_url)
    if initial_check.is_valid:
        return cleaned, initial_check, False

    body, existing_tags = _strip_url_and_hashtags(cleaned, repo.url)
    if not include_url:
        # Remove bare "GitHub: owner/repo" / "Repo: owner/repo" lines before re-attaching clean footer
        body = re.sub(
            rf"(?im)^(?:github|repo)\s*:\s*{re.escape(repo.full_name)}\s*$",
            "",
            body,
        ).strip()

    inferred = infer_hashtags(repo, limit=2)

    tags: List[str] = []
    for tag in existing_tags + inferred:
        if tag.lower() not in {t.lower() for t in tags}:
            tags.append(tag)
        if len(tags) == 2:
            break
    if len(tags) < 2:
        for fallback_tag in ("#OpenSource", "#AI"):
            if fallback_tag.lower() not in {t.lower() for t in tags}:
                tags.append(fallback_tag)
            if len(tags) == 2:
                break

    footer_ref = repo.url if include_url else f"Repo: {repo.full_name}"
    footer = f"{footer_ref}\n{' '.join(tags)}"

    if not body:
        desc = repo.description or f"{repo.short_name} is blowing up on GitHub."
        body = f"INSANE: {repo.short_name} — {desc}"

    final_text = _trim_body_to_fit(body, footer)
    validation = validate_tweet(final_text, expected_ref, require_url=include_url)
    return final_text, validation, True
