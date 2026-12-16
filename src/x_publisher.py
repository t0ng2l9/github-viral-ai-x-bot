"""Publisher supporting zero-cost Buffer Free Tier (GraphQL) and X API v2 (OAuth 1.0a)."""

from __future__ import annotations

import logging
from typing import Dict, List

import requests

from src.config import PipelineConfig
from src.models import GeneratedTweet, PublishResult

LOGGER = logging.getLogger(__name__)

BUFFER_GRAPHQL_URL = "https://api.buffer.com"

GET_ORGANIZATIONS_QUERY = """
query GetOrganizations {
  account {
    organizations {
      id
      name
    }
  }
}
"""

GET_CHANNELS_QUERY = """
query GetChannels($organizationId: OrganizationId!) {
  channels(input: { organizationId: $organizationId }) {
    id
    name
    service
  }
}
"""

CREATE_POST_MUTATION = """
mutation CreatePost($input: CreatePostInput!) {
  createPost(input: $input) {
    ... on PostActionSuccess {
      post {
        id
        text
        dueAt
      }
    }
    ... on MutationError {
      message
    }
  }
}
"""


class XPublisher:
    """Publishes validated posts to X via Buffer Free Tier or X API v2."""

    def __init__(self, config: PipelineConfig) -> None:
        self.config = config

    def missing_credentials(self) -> List[str]:
        """Return names of any missing credentials for live publishing."""
        if self.config.has_buffer_credentials:
            return []
        required = {
            "X_API_KEY": self.config.x_api_key,
            "X_API_SECRET": self.config.x_api_secret,
            "X_ACCESS_TOKEN": self.config.x_access_token,
            "X_ACCESS_TOKEN_SECRET": self.config.x_access_token_secret,
        }
        return [name for name, val in required.items() if not val]

    def _buffer_graphql(self, query: str, variables: dict | None = None) -> dict:
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.config.buffer_api_key}",
        }
        payload: Dict[str, object] = {"query": query}
        if variables is not None:
            payload["variables"] = variables

        resp = requests.post(
            BUFFER_GRAPHQL_URL,
            headers=headers,
            json=payload,
            timeout=self.config.request_timeout,
        )
        resp.raise_for_status()
        body = resp.json()
        if body.get("errors"):
            messages = "; ".join(str(err.get("message") or err) for err in body["errors"])
            raise RuntimeError(f"Buffer GraphQL error: {messages}")
        return body.get("data") or {}

    def _resolve_buffer_x_channel_id(self) -> str:
        """Use configured BUFFER_CHANNEL_ID or auto-discover the connected X/Twitter channel."""
        if self.config.buffer_channel_id:
            return self.config.buffer_channel_id

        org_data = self._buffer_graphql(GET_ORGANIZATIONS_QUERY)
        orgs = (org_data.get("account") or {}).get("organizations") or []
        all_channels: List[dict] = []
        for org in orgs:
            org_id = org.get("id")
            if not org_id:
                continue
            ch_data = self._buffer_graphql(
                GET_CHANNELS_QUERY,
                variables={"organizationId": org_id},
            )
            for ch in ch_data.get("channels") or []:
                all_channels.append(ch)
                service = str(ch.get("service") or "").strip().lower()
                if service in {"twitter", "x"} and ch.get("id"):
                    return str(ch["id"])

        available = [f"{c.get('name')} ({c.get('service')})" for c in all_channels]
        raise RuntimeError(
            "No X/Twitter channel found in Buffer account. "
            f"Connected channels: {', '.join(available) or 'none'}. "
            "Connect your X account in Buffer first, or set BUFFER_CHANNEL_ID."
        )

    def _publish_via_buffer(self, tweet: GeneratedTweet) -> PublishResult:
        """Publish or queue a validated tweet using Buffer's free GraphQL API."""
        channel_id = self._resolve_buffer_x_channel_id()
        mode = self.config.buffer_mode
        if mode not in {"shareNow", "addToQueue", "shareNext"}:
            mode = "shareNow"

        variables = {
            "input": {
                "text": tweet.text,
                "channelId": channel_id,
                "schedulingType": "automatic",
                "mode": mode,
            }
        }
        data = self._buffer_graphql(CREATE_POST_MUTATION, variables=variables)
        result = data.get("createPost") or {}
        if result.get("message"):
            raise RuntimeError(f"Buffer createPost failed: {result['message']}")

        post = result.get("post") or {}
        post_id = str(post.get("id") or "")
        if not post_id:
            raise RuntimeError(f"Unexpected Buffer createPost response: {data}")

        LOGGER.info("Published tweet via Buffer (%s) -> post_id=%s", mode, post_id)
        return PublishResult(
            tweet_id=f"buffer:{post_id}",
            tweet_url=f"https://publish.buffer.com/channels/{channel_id}",
            text=tweet.text,
            dry_run=False,
            raw_response=result,
        )

    def _publish_via_x_api(self, tweet: GeneratedTweet) -> PublishResult:
        """Publish directly via X API v2 POST /2/tweets using OAuth 1.0a."""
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

    def publish(self, tweet: GeneratedTweet, dry_run: bool = False) -> PublishResult:
        """Publish a validated tweet via Buffer or X API v2, or skip in dry-run mode."""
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

        backend = self.config.resolve_publish_provider()
        if backend == "buffer":
            return self._publish_via_buffer(tweet)
        return self._publish_via_x_api(tweet)
