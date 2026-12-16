"""Sync non-empty API credentials from a local .env file to GitHub Actions Secrets via gh CLI."""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path
from typing import Dict, List

from dotenv import dotenv_values

SYNCABLE_KEYS = (
    "LLM_PROVIDER",
    "GEMINI_API_KEY",
    "GEMINI_MODEL",
    "OPENAI_API_KEY",
    "OPENAI_BASE_URL",
    "OPENAI_MODEL",
    "PUBLISH_PROVIDER",
    "BUFFER_API_KEY",
    "BUFFER_CHANNEL_ID",
    "BUFFER_MODE",
    "X_API_KEY",
    "X_API_SECRET",
    "X_ACCESS_TOKEN",
    "X_ACCESS_TOKEN_SECRET",
)

REQUIRED_X_KEYS = (
    "X_API_KEY",
    "X_API_SECRET",
    "X_ACCESS_TOKEN",
    "X_ACCESS_TOKEN_SECRET",
)


def load_non_empty_secrets(env_path: Path) -> Dict[str, str]:
    if not env_path.exists():
        raise FileNotFoundError(f"Env file not found: {env_path}")
    values = dotenv_values(env_path)
    result: Dict[str, str] = {}
    for key in SYNCABLE_KEYS:
        val = (values.get(key) or "").strip()
        if val:
            result[key] = val
    return result


def sync_to_github(secrets: Dict[str, str], repo: str | None = None) -> List[str]:
    synced: List[str] = []
    for key, value in secrets.items():
        cmd = ["gh", "secret", "set", key]
        if repo:
            cmd.extend(["--repo", repo])
        proc = subprocess.run(
            cmd,
            input=value,
            text=True,
            capture_output=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"Failed to set GitHub secret {key}: {proc.stderr.strip() or proc.stdout.strip()}"
            )
        synced.append(key)
    return synced


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Sync configured keys from local .env to GitHub repository Actions Secrets."
    )
    parser.add_argument("--env-file", default=".env", help="Path to local .env file (default: .env)")
    parser.add_argument("--repo", default=None, help="Optional owner/repo target (defaults to current git origin)")
    args = parser.parse_args()

    secrets = load_non_empty_secrets(Path(args.env_file))
    if not secrets:
        print("No non-empty secrets found in .env. Fill GEMINI_API_KEY (or OPENAI_API_KEY) and X_* keys first.")
        return 1

    synced = sync_to_github(secrets, repo=args.repo)
    print(f"Synced {len(synced)} secret(s) to GitHub Actions: {', '.join(synced)}")

    has_llm = "GEMINI_API_KEY" in secrets or "OPENAI_API_KEY" in secrets
    has_buffer = "BUFFER_API_KEY" in secrets
    missing_x = [k for k in REQUIRED_X_KEYS if k not in secrets]
    if not has_llm:
        print("[WARN] No LLM key (GEMINI_API_KEY or OPENAI_API_KEY) set yet.")
    if not has_buffer and missing_x:
        print(
            "[WARN] No publishing credentials set yet. Set BUFFER_API_KEY (free) "
            f"or all X_* keys ({', '.join(missing_x)})."
        )
    if has_llm and (has_buffer or not missing_x):
        print("[READY] All required LLM and publishing secrets are configured for automated live posting.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
