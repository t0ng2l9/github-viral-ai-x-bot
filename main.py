"""CLI entrypoint for the zero-cost daily GitHub-to-X automation pipeline."""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime, timezone
from typing import List

from src.ai_rewriter import AITweetRewriter
from src.card_renderer import render_repo_card
from src.config import PipelineConfig
from src.github_fetcher import GitHubFetcher
from src.models import GeneratedTweet, PostRecord, RepoCandidate
from src.state_store import PostedStateStore
from src.x_publisher import XPublisher


def _configure_stdio() -> None:
    """Ensure UTF-8 output works cleanly on Windows terminals."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _configure_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def _print_divider(title: str = "") -> None:
    if title:
        print(f"\n=== {title} ===")
    else:
        print("-" * 72)


def _print_candidates_table(candidates: List[RepoCandidate], store: PostedStateStore, limit: int) -> None:
    _print_divider(f"Fetched Top {min(limit, len(candidates))} Candidates (Total: {len(candidates)})")
    for idx, repo in enumerate(candidates[:limit], start=1):
        status = "POSTED" if store.is_posted(repo.full_name) else "NEW"
        today_tag = f" (+{repo.stars_today:,} today)" if repo.stars_today > 0 else ""
        lang = repo.language or "N/A"
        desc = (repo.description or "No description").strip()
        if len(desc) > 95:
            desc = desc[:92].rstrip() + "..."
        print(
            f"{idx:2d}. [{status:6s}] {repo.full_name} | stars={repo.stars:,}{today_tag} "
            f"| lang={lang} | score={repo.score:.1f} | src={repo.source}"
        )
        print(f"    {desc}")


def _print_tweet_preview(generated: GeneratedTweet, dry_run: bool) -> None:
    repo = generated.repo
    val = generated.validation
    _print_divider("Selected Repository & README Summary")
    print(f"Repo        : {repo.full_name}")
    print(f"URL         : {repo.url}")
    print(f"Stars       : {repo.stars:,}" + (f" (+{repo.stars_today:,} today)" if repo.stars_today else ""))
    print(f"Language    : {repo.language or 'N/A'}")
    print(f"Topics      : {', '.join(repo.topics) if repo.topics else 'none'}")
    print(f"Description : {repo.description or 'N/A'}")
    if repo.readme_excerpt:
        snippet = " ".join(repo.readme_excerpt[:260].split())
        print(f"README Peek : {snippet}...")
    else:
        print("README Peek : (unavailable)")

    _print_divider("Generated X Post" + (" [DRY-RUN PREVIEW]" if dry_run else ""))
    print(generated.text)
    _print_divider()
    print(
        f"Provider    : {generated.provider} ({generated.model}) | "
        f"Attempts: {generated.attempts} | Safe-truncated: {generated.was_truncated}"
    )
    print(
        f"Length      : {val.raw_length}/280 raw chars | "
        f"{val.x_weighted_length}/280 X weighted chars | "
        f"Hashtags: {', '.join(val.hashtags)} | Valid: {val.is_valid}"
    )
    if generated.card:
        print(f"Card Badge  : {generated.card.badge}")
        print(f"Card Title  : {generated.card.headline}")
        if generated.card.image_path:
            print(f"Card Image  : {generated.card.image_path}")
    if generated.provider == "local-fallback":
        print(
            "[TIP] No LLM API key detected in environment; preview used the built-in local composer. "
            "Set GEMINI_API_KEY (free tier) or OPENAI_API_KEY in .env to enable AI-powered hooks."
        )


def parse_args(argv: List[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Zero-cost daily GitHub viral AI & open-source curator for X (Twitter)."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch, rank, and generate the tweet without posting to X or modifying posted.json.",
    )
    parser.add_argument(
        "--source",
        choices=["hybrid", "trending", "search"],
        default=None,
        help="Override GITHUB_SOURCE (default: hybrid = Trending + 7-day Search API).",
    )
    parser.add_argument(
        "--count",
        type=int,
        default=1,
        help="Number of repositories to process in this run (default: 1, max: 3).",
    )
    parser.add_argument(
        "--top-preview",
        type=int,
        default=5,
        help="How many top ranked repositories to list in terminal output (default: 5).",
    )
    parser.add_argument(
        "--repo",
        type=str,
        default=None,
        help="Explicitly target a specific GitHub repo ('owner/name' or URL) instead of discovery.",
    )
    parser.add_argument(
        "--env-file",
        type=str,
        default=None,
        help="Optional path to a custom .env file.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable verbose debug logging.",
    )
    return parser.parse_args(argv)


def run_pipeline(args: argparse.Namespace) -> int:
    config = PipelineConfig.from_env(env_file=args.env_file)
    store = PostedStateStore(config.state_file)
    fetcher = GitHubFetcher(config)
    rewriter = AITweetRewriter(config)
    publisher = XPublisher(config)

    count = max(1, min(args.count, 3))
    mode_label = "DRY-RUN" if args.dry_run else "LIVE PUBLISH"
    print(f"GitHub Viral AI -> X Pipeline | Mode: {mode_label} | Already posted: {store.posted_count}")

    selected_repos: List[RepoCandidate] = []
    if args.repo:
        candidate = fetcher.fetch_repo_by_name(args.repo)
        if store.is_posted(candidate.full_name) and not args.dry_run:
            print(f"[SKIP] {candidate.full_name} is already recorded in {config.state_file}.")
            return 0
        selected_repos = [candidate]
    else:
        candidates = fetcher.fetch_candidates(source=args.source)
        if not candidates:
            print("[ERROR] No repositories were returned from GitHub. Check network access or rate limits.")
            return 1

        _print_candidates_table(candidates, store, limit=args.top_preview)

        fresh = [repo for repo in candidates if not store.is_posted(repo.full_name)]
        if not fresh:
            print("[INFO] All fetched repositories have already been posted. Nothing new to publish today.")
            return 0

        for repo in fresh[:count]:
            selected_repos.append(fetcher.enrich_candidate(repo))

    for repo in selected_repos:
        generated = rewriter.generate_tweet(repo, dry_run=args.dry_run)
        if generated.card:
            render_repo_card(repo, generated.card)
        _print_tweet_preview(generated, dry_run=args.dry_run)

        result = publisher.publish(generated, dry_run=args.dry_run)
        if args.dry_run:
            print(f"[DRY-RUN OK] Skipped X API call and left {config.state_file} unchanged.")
        else:
            record = PostRecord(
                repo=repo.full_name,
                url=repo.url,
                posted_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                tweet_id=result.tweet_id,
                tweet_text=generated.text,
                stars_at_post=repo.stars,
                provider=generated.provider,
                model=generated.model,
            )
            store.add(record)
            print(f"[PUBLISHED] Tweet URL: {result.tweet_url}")
            print(f"[STATE SAVED] Recorded {repo.full_name} in {config.state_file}.")

    return 0


def main(argv: List[str] | None = None) -> int:
    _configure_stdio()
    args = parse_args(argv)
    _configure_logging(args.verbose)
    try:
        return run_pipeline(args)
    except Exception as exc:
        logging.getLogger("pipeline").error("Pipeline failed: %s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
