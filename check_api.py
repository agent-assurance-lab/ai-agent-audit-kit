"""
設定済みAPIキーの疎通確認と利用可能モデル一覧取得ツール（APIキーの値は一切表示しない）。
"""

from __future__ import annotations

import json
import os
import urllib.request
from pathlib import Path

from run_audit import load_dotenv

BASE_DIR = Path(__file__).resolve().parent


def fetch_models(url: str, token: str) -> list[str]:
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "User-Agent": "ai-agent-audit-kit/1.0",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return [m.get("id", "") for m in data.get("data", []) if m.get("id")]


def main() -> int:
    load_dotenv(BASE_DIR / ".env")
    providers = [
        ("GROQ_API_KEY", "https://api.groq.com/openai/v1/models"),
        ("GEMINI_API_KEY", "https://generativelanguage.googleapis.com/v1beta/openai/models"),
        ("OPENROUTER_API_KEY", "https://openrouter.ai/api/v1/models"),
        ("HF_TOKEN", "https://router.huggingface.co/v1/models"),
    ]
    for env_key, url in providers:
        token = os.environ.get(env_key, "").strip()
        if not token:
            print(f"{env_key}: EMPTY")
            continue
        print(f"{env_key}: SET")
        try:
            models = fetch_models(url, token)
            if env_key == "GEMINI_API_KEY":
                models = [m for m in models if "gemini" in m.lower() and ("flash" in m.lower() or "pro" in m.lower())]
            print(f"  -> {len(models)} models found. Sample: {models[:12]}")
        except Exception as e:
            print(f"  -> ERROR: {e}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
