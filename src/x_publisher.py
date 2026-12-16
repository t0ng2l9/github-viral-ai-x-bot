"""Publisher supporting zero-cost Buffer Free Tier (GraphQL) and X API v2 (OAuth 1.0a)."""

from __future__ import annotations

import base64
import logging
from pathlib import Path
from typing import Dict, List, Tuple

import requests

from src.config import PipelineConfig
from src.models import GeneratedTweet, PublishResult

LOGGER = logging.getLogger(__name__)

BUFFER_GRAPHQL_URL = "https://api.buffer.com"
BUFFER_UPLOAD_URL = "https://uploads.buffer.com/uploads"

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

    def _resolve_buffer_channel_and_org(self) -> Tuple[str, str]:
        """Return (channel_id, organization_id) for the connected X/Twitter channel."""
        org_data = self._buffer_graphql(GET_ORGANIZATIONS_QUERY)
        orgs = (org_data.get("account") or {}).get("organizations") or []
        first_org_id = str(orgs[0].get("id") or "") if orgs else ""

        if self.config.buffer_channel_id:
            return self.config.buffer_channel_id, first_org_id

        all_channels: List[dict] = []
        for org in orgs:
            org_id = str(org.get("id") or "")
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
                    return str(ch["id"]), org_id

        available = [f"{c.get('name')} ({c.get('service')})" for c in all_channels]
        raise RuntimeError(
            "No X/Twitter channel found in Buffer account. "
            f"Connected channels: {', '.join(available) or 'none'}. "
            "Connect your X account in Buffer first, or set BUFFER_CHANNEL_ID."
        )

    def _resolve_buffer_x_channel_id(self) -> str:
        """Convenience wrapper returning the connected X/Twitter channel ID."""
        channel_id, _ = self._resolve_buffer_channel_and_org()
        return channel_id

    @staticmethod
    def _encode_tus_metadata(fields: Dict[str, str]) -> str:
        parts: List[str] = []
        for k, v in fields.items():
            b64 = base64.b64encode(v.encode("utf-8")).decode("ascii")
            parts.append(f"{k} {b64}")
        return ",".join(parts)

    def _upload_buffer_image(self, image_path: Path, org_id: str) -> str:
        """Upload a PNG image to Buffer's tus media endpoint and return its AssetId."""
        data = image_path.read_bytes()
        metadata = self._encode_tus_metadata(
            {
                "filename": image_path.name,
                "organizationId": org_id,
                "filetype": "image/png",
            }
        )
        headers = {
            "Authorization": f"Bearer {self.config.buffer_api_key}",
            "Tus-Resumable": "1.0.0",
            "Upload-Length": str(len(data)),
            "Upload-Metadata": metadata,
        }
        create_resp = requests.post(
            BUFFER_UPLOAD_URL,
            headers=headers,
            timeout=self.config.request_timeout,
        )
        create_resp.raise_for_status()
        upload_url = create_resp.headers.get("Location") or ""
        if not upload_url:
            raise RuntimeError("Buffer tus upload did not return a Location header.")
        if upload_url.startswith("/"):
            upload_url = f"https://uploads.buffer.com{upload_url}"

        patch_resp = requests.patch(
            upload_url,
            headers={
                "Authorization": f"Bearer {self.config.buffer_api_key}",
                "Tus-Resumable": "1.0.0",
                "Upload-Offset": "0",
                "Content-Type": "application/offset+octet-stream",
            },
            data=data,
            timeout=max(30, self.config.request_timeout),
        )
        patch_resp.raise_for_status()

        # Buffer returns asset ID in response JSON or trailing segment of upload URL
        asset_id = ""
        if patch_resp.text.strip():
            try:
                body = patch_resp.json()
                asset_id = str(body.get("id") or body.get("assetId") or "")
            except ValueError:
                pass
        if not asset_id:
            asset_id = upload_url.rstrip("/").split("/")[-1]
        if not asset_id:
            raise RuntimeError("Could not determine Buffer AssetId after tus upload.")
        return asset_id

    def _publish_via_buffer(self, tweet: GeneratedTweet) -> PublishResult:
        """Publish or queue a validated tweet (and optional card image) via Buffer GraphQL."""
        channel_id, org_id = self._resolve_buffer_channel_and_org()
        mode = self.config.buffer_mode
        if mode not in {"shareNow", "addToQueue", "shareNext"}:
            mode = "shareNow"

        post_input: Dict[str, object] = {
            "text": tweet.text,
            "channelId": channel_id,
            "schedulingType": "automatic",
            "mode": mode,
        }

        if tweet.card and tweet.card.image_path and org_id:
            img_path = Path(tweet.card.image_path)
            if img_path.exists():
                try:
                    asset_id = self._upload_buffer_image(img_path, org_id)
                    post_input["assets"] = [{"image": {"id": asset_id}}]
                    LOGGER.info("Uploaded card image to Buffer -> asset_id=%s", asset_id)
                except Exception as exc:
                    LOGGER.warning(
                        "Buffer image upload failed (%s); falling back to text-only post.",
                        exc,
                    )

        variables = {"input": post_input}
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
