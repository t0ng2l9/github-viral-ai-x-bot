"""Unit tests for the GitHub-to-X daily automation pipeline."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.ai_rewriter import AITweetRewriter, _parse_structured_response, compose_fallback_tweet
from reply import _parse_replies_json
from src.card_renderer import render_repo_card
from src.config import PipelineConfig
from src.github_fetcher import clean_readme_markdown, parse_trending_html, score_candidate
from src.models import GeneratedTweet, PostRecord, RepoCandidate
from src.state_store import PostedStateStore
from src.tweet_validator import (
    MAX_TWEET_CHARS,
    count_x_weighted_length,
    enforce_tweet_constraints,
    validate_tweet,
)
from src.x_publisher import XPublisher

SAMPLE_TRENDING_HTML = """
<html><body>
  <article class="Box-row">
    <h2><a href="/acme-ai/agent-pilot">acme-ai / agent-pilot</a></h2>
    <p class="col-9 color-fg-muted my-1 pr-4">
      Open-source local AI coding agent and workflow automation CLI replacing paid SaaS.
    </p>
    <span itemprop="programmingLanguage">Python</span>
    <a href="/acme-ai/agent-pilot/stargazers">4,210</a>
    <a href="/acme-ai/agent-pilot/forks">312</a>
    <span class="d-inline-block float-sm-right">842 stars today</span>
  </article>
</body></html>
"""


class PipelineUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = RepoCandidate(
            full_name="acme-ai/agent-pilot",
            url="https://github.com/acme-ai/agent-pilot",
            description="Open-source local AI coding agent replacing paid Zapier and Cursor workflows.",
            language="Python",
            stars=4210,
            stars_today=842,
            topics=["ai", "agents", "python", "automation"],
            readme_excerpt="Agent Pilot automates multi-step coding tasks locally with zero subscription fees.",
        )

    def test_parse_trending_html_extracts_fields(self) -> None:
        repos = parse_trending_html(SAMPLE_TRENDING_HTML, source_label="trending:test")
        self.assertEqual(len(repos), 1)
        repo = repos[0]
        self.assertEqual(repo.full_name, "acme-ai/agent-pilot")
        self.assertEqual(repo.url, "https://github.com/acme-ai/agent-pilot")
        self.assertEqual(repo.language, "Python")
        self.assertEqual(repo.stars, 4210)
        self.assertEqual(repo.forks, 312)
        self.assertEqual(repo.stars_today, 842)
        self.assertGreater(score_candidate(repo), 50.0)

    def test_clean_readme_removes_badges_and_html(self) -> None:
        raw = (
            "<!-- banner -->\n"
            "[![Build](https://img.shields.io/badge/build-pass-green)](https://example.com)\n"
            "![Logo](https://example.com/logo.png)\n"
            "<div align='center'><h1>Agent Pilot</h1></div>\n"
            "Run autonomous AI workflows locally without paying monthly SaaS fees.\n"
        )
        cleaned = clean_readme_markdown(raw, max_chars=500)
        self.assertNotIn("img.shields.io", cleaned)
        self.assertNotIn("<!--", cleaned)
        self.assertIn("Agent Pilot", cleaned)
        self.assertIn("autonomous AI workflows", cleaned)

    def test_x_weighted_length_counts_urls_as_23_and_emojis_as_2(self) -> None:
        url = "https://github.com/some-very-long-org/some-very-long-repository-name"
        text = f"Hi {url}"
        self.assertEqual(count_x_weighted_length(text), 3 + 23)
        self.assertEqual(count_x_weighted_length("🚀"), 2)

    def test_enforce_tweet_constraints_truncates_overlong_text_preserving_url_and_tags(self) -> None:
        overlong = (
            "This is a massive rambling draft about an amazing open-source AI agent " * 8
            + f"\n{self.repo.url}\n#AI #OpenSource #Python #ExtraTag #FifthTag"
        )
        final_text, validation, was_truncated = enforce_tweet_constraints(overlong, self.repo)
        self.assertTrue(was_truncated)
        self.assertTrue(validation.is_valid, msg=f"Unexpected issues: {validation.issues}")
        self.assertLessEqual(len(final_text), MAX_TWEET_CHARS)
        self.assertLessEqual(validation.x_weighted_length, MAX_TWEET_CHARS)
        self.assertNotIn("https://", final_text)
        self.assertIn(self.repo.full_name, final_text)
        self.assertGreaterEqual(len(validation.hashtags), 1)
        self.assertLessEqual(len(validation.hashtags), 3)

    def test_auto_rewrite_retries_when_first_llm_draft_exceeds_limit(self) -> None:
        config = PipelineConfig(
            llm_provider="gemini",
            gemini_api_key="dummy-key",
            gemini_model="gemini-4-hydrogen",
            max_rewrite_attempts=2,
        )
        rewriter = AITweetRewriter(config)

        too_long = ("Very long draft text " * 20) + f"\nRepo: {self.repo.full_name}\n#AI #OpenSource"
        concise = (
            "RIP bloated automation suites.\n"
            "agent-pilot runs local AI coding workflows in Python (4.2k stars).\n\n"
            f"Repo: {self.repo.full_name}\n"
            "#AI #OpenSource"
        )

        with patch.object(
            rewriter,
            "_call_gemini",
            side_effect=[(too_long, "gemini-4-hydrogen"), (concise, "gemini-4-hydrogen")],
        ) as mock_call:
            generated = rewriter.generate_tweet(self.repo, dry_run=True)

        self.assertEqual(mock_call.call_count, 2)
        self.assertEqual(generated.attempts, 2)
        self.assertFalse(generated.was_truncated)
        self.assertTrue(generated.validation.is_valid)
        self.assertNotIn("https://", generated.text)
        self.assertLessEqual(len(generated.text), MAX_TWEET_CHARS)

    def test_fallback_composer_always_produces_valid_tweet(self) -> None:
        draft = compose_fallback_tweet(self.repo)
        final_text, validation, _ = enforce_tweet_constraints(draft, self.repo)
        self.assertTrue(validation.is_valid, msg=f"Issues: {validation.issues}")
        self.assertLessEqual(len(final_text), MAX_TWEET_CHARS)
        self.assertNotIn("https://", final_text)
        self.assertIn(self.repo.full_name, final_text)
        self.assertNotIn("....", final_text)

    def test_state_store_deduplicates_case_insensitively_and_persists(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = Path(tmpdir) / "posted.json"
            store = PostedStateStore(state_path)
            self.assertFalse(store.is_posted("Acme-AI/Agent-Pilot"))

            store.add(
                PostRecord(
                    repo="acme-ai/agent-pilot",
                    url="https://github.com/acme-ai/agent-pilot",
                    posted_at="2026-12-16T14:00:00Z",
                    tweet_id="12345",
                    tweet_text="Sample post",
                    stars_at_post=4210,
                )
            )

            reloaded = PostedStateStore(state_path)
            self.assertTrue(reloaded.is_posted("ACME-AI/AGENT-PILOT"))
            self.assertEqual(reloaded.posted_count, 1)

    def test_buffer_publisher_auto_discovers_x_channel_and_posts(self) -> None:
        config = PipelineConfig(
            publish_provider="auto",
            buffer_api_key="buf_test_key",
            buffer_mode="shareNow",
        )
        publisher = XPublisher(config)
        draft = compose_fallback_tweet(self.repo)
        final_text, validation, _ = enforce_tweet_constraints(draft, self.repo)
        tweet = GeneratedTweet(
            repo=self.repo,
            text=final_text,
            provider="gemini",
            model="gemini-3.5-flash-lite",
            validation=validation,
        )

        orgs_resp = {
            "account": {
                "organizations": [
                    {
                        "id": "org_1",
                        "name": "Personal",
                    }
                ]
            }
        }
        channels_resp = {
            "channels": [
                {"id": "ch_li", "name": "LinkedIn", "service": "linkedin"},
                {"id": "ch_x_123", "name": "@myhandle", "service": "twitter"},
            ]
        }
        create_resp = {
            "createPost": {
                "post": {
                    "id": "post_999",
                    "text": final_text,
                    "dueAt": "2026-12-16T14:00:00Z",
                }
            }
        }

        with patch.object(
            publisher,
            "_buffer_graphql",
            side_effect=[orgs_resp, channels_resp, create_resp],
        ) as mock_gql:
            res = publisher.publish(tweet, dry_run=False)

        self.assertEqual(mock_gql.call_count, 3)
        self.assertEqual(res.tweet_id, "buffer:post_999")
        self.assertIn("ch_x_123", res.tweet_url)

    def test_structured_json_and_card_renderer_produce_png(self) -> None:
        raw_json = (
            '{"tweet": "Stop paying for SaaS automation.\\n'
            'agent-pilot runs multi-step AI coding flows locally.\\n\\n'
            f'{self.repo.url}\\n#AI #OpenSource #Python", '
            '"card_badge": "REPLACES: PAID SAAS", '
            '"card_headline": "Local AI Coding Agent & Workflow CLI", '
            '"card_bullets": ["Runs 100% locally with zero fees", '
            '"Replaces Zapier + Cursor loops", "4.2k stars and growing fast"]}'
        )
        tweet_text, card = _parse_structured_response(raw_json, self.repo)
        self.assertIn(self.repo.url, tweet_text)
        self.assertEqual(card.badge, "REPLACES: PAID SAAS")
        self.assertEqual(len(card.bullets), 3)

        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = render_repo_card(self.repo, card, output_dir=Path(tmpdir))
            self.assertTrue(out_path.exists())
            self.assertGreater(out_path.stat().st_size, 10_000)

    def test_parse_replies_json_enforces_280_limit(self) -> None:
        raw = (
            '{"replies": ['
            '{"style": "Sharp Insight", "text": "Local voice agents fail on latency unless you stream VAD frames before STT finishes."},'
            '{"style": "Open-Source Angle", "text": "freefall solves this cleanly on macOS with ~1ms local commands."},'
            '{"style": "Curiosity / Contrarian", "text": "How do you handle accidental barge-in when speaker audio leaks into the mic?"}'
            "]}"
        )
        replies = _parse_replies_json(raw)
        self.assertEqual(len(replies), 3)
        for item in replies:
            self.assertLessEqual(len(item["text"]), MAX_TWEET_CHARS)

    def test_truncated_json_never_leaks_braces_into_tweet(self) -> None:
        truncated = (
            '{\n"tweet": "INSANE: Local AI coding agent with zero fees.\\n\\n'
            f'Repo: {self.repo.full_name}\\n#AI #OpenSource",\n"card_badge": "RIP SAAS'
        )
        tweet_text, card = _parse_structured_response(truncated, self.repo)
        self.assertFalse(tweet_text.lstrip().startswith("{"))
        self.assertIn(self.repo.full_name, tweet_text)
        self.assertEqual(len(card.bullets), 3)

        bad_validation = validate_tweet(truncated, self.repo.full_name, require_url=False)
        self.assertFalse(bad_validation.is_valid)
        self.assertTrue(any("JSON" in issue for issue in bad_validation.issues))


if __name__ == "__main__":
    unittest.main()
