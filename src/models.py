"""Core data structures for the GitHub-to-X content pipeline."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional


@dataclass
class RepoCandidate:
    """Represents a trending or breakout GitHub repository candidate."""

    full_name: str
    url: str
    description: str = ""
    language: str = ""
    stars: int = 0
    stars_today: int = 0
    forks: int = 0
    topics: List[str] = field(default_factory=list)
    created_at: str = ""
    source: str = "github"
    readme_excerpt: str = ""
    score: float = 0.0

    @property
    def normalized_name(self) -> str:
        return self.full_name.strip().lower()

    @property
    def short_name(self) -> str:
        return self.full_name.split("/")[-1] if "/" in self.full_name else self.full_name


@dataclass
class TweetValidationResult:
    """Validation metrics for a candidate X post."""

    is_valid: bool
    raw_length: int
    x_weighted_length: int
    has_url: bool
    hashtags: List[str]
    issues: List[str] = field(default_factory=list)


@dataclass
class CardContent:
    """Structured data rendered onto the 1200x675 dark-mode GitHub info card."""

    badge: str
    headline: str
    bullets: List[str] = field(default_factory=list)
    image_path: str = ""


@dataclass
class GeneratedTweet:
    """Represents a generated and validated tweet ready for publishing."""

    repo: RepoCandidate
    text: str
    provider: str
    model: str
    validation: TweetValidationResult
    attempts: int = 1
    was_truncated: bool = False
    card: Optional[CardContent] = None


@dataclass
class PostRecord:
    """Audit record persisted to posted.json after a live publish."""

    repo: str
    url: str
    posted_at: str
    tweet_id: str
    tweet_text: str
    stars_at_post: int
    provider: str = ""
    model: str = ""

    def to_dict(self) -> dict:
        return {
            "repo": self.repo,
            "url": self.url,
            "posted_at": self.posted_at,
            "tweet_id": self.tweet_id,
            "tweet_text": self.tweet_text,
            "stars_at_post": self.stars_at_post,
            "provider": self.provider,
            "model": self.model,
        }


@dataclass
class PublishResult:
    """Result returned by the X publisher."""

    tweet_id: str
    tweet_url: str
    text: str
    dry_run: bool = False
    raw_response: Optional[dict] = None
