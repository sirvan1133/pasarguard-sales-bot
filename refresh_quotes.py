#!/usr/bin/env python3
"""Regenerate quotes_fa.json: fetch English quotes, translate to Persian.

Optional tool for installers who want fresh quotes. The bot ships with a
ready quotes_fa.json and needs no key at all; run this only to refresh it.

Requires a free Gemini API key from https://aistudio.google.com/app/apikey
(no card needed):

    GEMINI_API_KEY=... python3 refresh_quotes.py

It fetches 50 quotes from ZenQuotes (no key needed), translates them in
batches of 5 with Gemini, and rewrites quotes_fa.json next to this script.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
MODELS = ["gemini-3.6-flash", "gemini-3.5-flash-lite", "gemma-4-26b-a4b-it"]
BATCH = 5
PROMPT = (
    "Translate each English motivational quote below into natural, fluent, "
    "literary Persian. Keep the meaning and the inspirational tone. Do not "
    "add explanations, quotation marks or extra text. Reply with a JSON array "
    "only, same length and order as the input, each item an object with keys "
    '"en" (the original English) and "fa" (the Persian translation).\n\n'
)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused, verify the endpoint")


def _post_json(url: str, payload: dict, timeout: int = 60) -> dict:
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url, data=body, headers={"Content-Type": "application/json"}, method="POST"
    )
    with urllib.request.build_opener(NoRedirect()).open(
        request, timeout=timeout
    ) as response:
        return json.loads(response.read().decode("utf-8"))


def gemini_generate(api_key: str, prompt: str) -> str:
    last_error: Exception | None = None
    for model in MODELS:
        for attempt in range(2):
            url = (
                "https://generativelanguage.googleapis.com/v1beta/models/"
                f"{model}:generateContent?key={urllib.parse.quote(api_key, safe='')}"
            )
            try:
                data = _post_json(url, {
                    "contents": [{"parts": [{"text": prompt}]}],
                    "generationConfig": {"temperature": 0.3, "maxOutputTokens": 8192},
                })
                return data["candidates"][0]["content"]["parts"][0]["text"]
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")[:300]
                last_error = RuntimeError(f"Gemini API HTTP {exc.code}: {detail}")
                if exc.code == 429 and attempt == 0:
                    time.sleep(70)
                    continue
                break
            except (urllib.error.URLError, TimeoutError) as exc:
                last_error = RuntimeError(f"Gemini request failed for {model}: {exc}")
                break
    raise RuntimeError(f"no Gemini model answered: {last_error}")


def translate_batch(api_key: str, quotes: list[str]) -> list[str]:
    raw = gemini_generate(api_key, PROMPT + json.dumps(quotes, ensure_ascii=False))
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`").strip()
        if cleaned.lower().startswith("json"):
            cleaned = cleaned[4:].strip()
    parsed = json.loads(cleaned)
    if not isinstance(parsed, list) or len(parsed) != len(quotes):
        raise RuntimeError(f"Gemini returned an unexpected reply: {raw[:300]}")
    return [str(item["fa"]).strip() for item in parsed]


def main() -> int:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        print("error: set GEMINI_API_KEY first (free key: "
              "https://aistudio.google.com/app/apikey)", file=sys.stderr)
        return 1
    with urllib.request.urlopen("https://zenquotes.io/api/quotes", timeout=30) as resp:
        items = json.loads(resp.read().decode("utf-8"))
    out_path = HERE / "quotes_fa.json"
    done: dict[str, dict] = {}
    if out_path.exists():
        try:
            for row in json.loads(out_path.read_text(encoding="utf-8")):
                done[str(row["en"])] = row
        except (json.JSONDecodeError, KeyError, TypeError):
            done = {}
    todo = [item for item in items if str(item["q"]) not in done]
    for i in range(0, len(todo), BATCH):
        batch = todo[i:i + BATCH]
        try:
            persian = translate_batch(api_key, [str(item["q"]) for item in batch])
        except RuntimeError as exc:
            print(f"batch failed, progress saved ({len(done)}/{len(items)}): {exc}",
                  file=sys.stderr)
            return 1
        for item, fa in zip(batch, persian):
            done[str(item["q"])] = {"en": item["q"], "fa": fa, "author": item.get("a", "")}
        merged = [done[str(item["q"])] for item in items if str(item["q"]) in done]
        out_path.write_text(json.dumps(merged, ensure_ascii=False, indent=2) + "\n",
                            encoding="utf-8")
        time.sleep(15)
    print(f"translated {len(done)}/{len(items)} quotes -> {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
