"""X (Twitter) API v2 publisher using OAuth 1.0a User Context (compatible with X Free Tier)."""

from __future__ import annotations

import logging
from typing import List

from src.config import PipelineConfig
from src.models import GeneratedTweet, PublishResult

LOGGER = logging.getLogger(__name__)


class XPublisher:
    """Publishes validated posts to X via API v2 POST /2/tweets."""

    def __init__(self, config: PipelineConfig) -> None:
        self.config = config

    def missing_credentials(self) -> List[str]:
        """Return names of any missing X API environment variables."""
        required = {
            "X_API_KEY": self.config.x_api_key,
            "X_API_SECRET": self.config.x_api_secret,
            "X_ACCESS_TOKEN": self.config.x_access_token,
            "X_ACCESS_TOKEN_SECRET": self.config.x_access_token_secret,
        }
        return [name for name, val in required.items() if not val]

    def publish(self, tweet: GeneratedTweet, dry_run: bool = False) -> PublishResult:
        """Publish a validated tweet to X, or simulate publishing in dry-run mode."""
        if not tweet.validation.is_valid:
            issues = "; ".join(tweet.validation.issues)
            raise ValueError(f"Refusing to publish invalid tweet: {issues}")

        if dry_run:
            return PublishResult(
                tweet_id="DRY_RUN",
                tweet_url="(skipped in --dry-run mode)",
                text=tweet.text,
                dry_run=True,
            )

        missing = self.missing_credentials()
        if missing:
            raise RuntimeError(
                "Missing required X API credentials for live publishing: "
                + ", ".join(missing)
                + ". Configure them in .env / GitHub Secrets or run with --dry-run."
            )

        import tweepy

        client = tweepy.Client(
            consumer_key=self.config.x_api_key,
            consumer_secret=self.config.x_api_secret,
            access_token=self.config.x_access_token,
            access_token_secret=self.config.x_access_token_secret,
            wait_on_rate_limit=True,
        )

        response = client.create_tweet(text=tweet.text)
        data = response.data if isinstance(response.data, dict) else {}
        tweet_id = str(data.get("id") or "")
        if not tweet_id:
            raise RuntimeError(f"Unexpected response from X API create_tweet: {response}")

        tweet_url = f"https://x.com/i/web/status/{tweet_id}"
        LOGGER.info("Published tweet %s -> %s", tweet_id, tweet_url)
        return PublishResult(
            tweet_id=tweet_id,
            tweet_url=tweet_url,
            text=tweet.text,
            dry_run=False,
            raw_response=data,
        )
