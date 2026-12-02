#!/usr/bin/env python3
"""
Multi-perspective investment analysis using Zo agents.

Schema v2 (2026-07-03):
- Context gatherer returns a structured JSON object (see schemas.CONTEXT_SCHEMA).
- Each analyst receives the full context object and returns structured JSON
  (see schemas.ANALYST_SCHEMA). No prose preambles, no web-research duplication.
- Synthesis returns structured JSON with explicit scenarios and a risk matrix
  (see schemas.SYNTHESIS_SCHEMA). Downstream consumers (alpha-generator) read
  fields by dict access rather than regex-scraping.

Phase 1: Fetch structured context and the deterministic SEC EDGAR pull
         (edgar.py) concurrently; XBRL TTM revenue/net income override the
         context's web-sourced values.
Phase 1b: Filings analyst reads the EDGAR pull + filing documents; its output
          is validated (retry once), code-verified hard flags are merged in,
          and a digest is injected as context.filings for every later analyst.
Phase 1c: Remaining analysts run sequentially with 5s gaps.
Phase 2: Synthesize all results into a structured verdict.
Phase 2b: Validate synthesis.risks (numeric fields + basis); retry the CIO call
          once with the errors if invalid; derive buckets and expected loss.
Phase 2c: Filings gate: code caps verdict and position size when EDGAR shows
          block/caution hard flags (schemas.FILINGS_GATE_*).
Phase 3: Redact the SEC contact if it leaked, save JSON with schema_version: 3,
         emit stderr handoff marker.

Returns ONLY JSON to stdout - all logs go to stderr.
"""

import asyncio
import aiohttp
import os
import json
import sys
import argparse
import random
import re
from pathlib import Path

import edgar
from synthesis_contract import coerce_synthesis, contract_errors
from schemas import (
    SCHEMA_VERSION,
    CONTEXT_SCHEMA,
    ANALYST_SCHEMA,
    SYNTHESIS_SCHEMA,
    FILINGS_SCHEMA,
    FILINGS_RED_FLAG_CATEGORIES,
    FILINGS_RED_FLAG_SEVERITIES,
    FILINGS_GATE_POSITION_CAP_PCT,
    FILINGS_GATE_VERDICT_CAP,
    VERDICT_ORDER,
    RISK_PROBABILITY_BUCKETS,
    RISK_IMPACT_BUCKETS,
    RISK_SEVERITY_BUCKETS,
)

MODEL_NAME = os.environ.get("ZO_MODEL", "byok:8aa79914-1767-40c6-ba48-3dd32001820e")
API_URL = "https://api.zo.computer/zo/ask"
TOKEN = os.environ.get("ZO_CLIENT_IDENTITY_TOKEN", "")

SCRIPT_DIR = Path(__file__).parent
ANALYSTS_DIR = SCRIPT_DIR.parent / "analysts"
# "phase": "pre" analysts run after context and before everyone else; their
# output is injected into the shared context.
ANALYSTS = {
    "filings":   {"dir": "filings-analyst",   "label": "Filings", "phase": "pre"},
    "value":     {"dir": "value-analyst",     "label": "Value"},
    "growth":    {"dir": "growth-analyst",    "label": "Growth"},
    "macro":     {"dir": "macro-analyst",     "label": "Macro"},
    "technical": {"dir": "technical-analyst", "label": "Technical"},
    "risk":      {"dir": "risk-analyst",      "label": "Risk"},
    "sentiment": {"dir": "sentiment-analyst", "label": "Sentiment"},
    "options":   {"dir": "options-analyst",   "label": "Options"},
}

# Output location for the saved JSON. Parent processes (e.g. alpha-generator)
# read the handoff marker from stderr to locate the result regardless of where
# it lands.
RESULTS_DIR = Path(os.environ.get(
    "INVESTMENT_ANALYST_RESULTS_DIR",
    os.environ.get(
        "ANALYSIS_RESULTS_DIR",
        str(SCRIPT_DIR.parent.parent / "analysis_results"),
    ),
))

# Stable contract for parent processes.
RESULT_PATH_MARKER = "INVESTMENT_ANALYST_RESULT_PATH="

MAX_RETRIES = 3
ANALYST_TIMEOUT = 300  # seconds per analyst
CONTEXT_TIMEOUT = 360  # prefetch call also gathers shared_research (news, revisions, industry, bull/bear)
SYNTHESIS_TIMEOUT = 360
FILINGS_TIMEOUT = 480  # reads filing documents on top of the EDGAR pull

# --- Backoff configuration (2026-07-06) ---
# Linear backoff on 429/503 was too aggressive and synchronized across
# retries, causing thundering-herd against the workspace-level concurrency
# cap (5 sessions total, shared with 18 automations). Switched to
# exponential backoff with full jitter (AWS architecture-blog standard).
# Reference: https://aws.amazon.com/blogs/architecture/exponential-backoff-and-jitter/
BASE_BACKOFF_SECONDS = 2      # wait = BASE * 2^attempt, then jitter 0..wait
MAX_BACKOFF_SECONDS = 60      # cap on the pre-jitter window
PROBE_TIMEOUT_SECONDS = 30    # pre-flight probe timeout
MIN_INTER_ANALYST_GAP_SECONDS = 3
MAX_INTER_ANALYST_GAP_SECONDS = 15

# --- Concurrency probe configuration ---
# Workspace-level cap is 5 concurrent /zo/ask sessions. We probe the API with
# a tiny ping and treat "200 but slow" vs "429" as the signal. This skill runs
# serially (one in-flight at a time), so the probe is mostly informational —
# it tells the operator whether OTHER automations are eating slots right now.
WORKSPACE_CONCURRENCY_CAP = 5


def log(msg: str):
    print(msg, file=sys.stderr)


def analyst_label(slug: str) -> str:
    return ANALYSTS.get(slug, {}).get("label", slug.replace("-", " ").title())


def load_analyst_prompt(slug: str) -> str:
    analyst_dir = ANALYSTS.get(slug, {}).get("dir", slug)
    path = ANALYSTS_DIR / analyst_dir / "SKILL.md"
    if path.exists():
        return path.read_text()
    return f"Error: {analyst_label(slug)} analyst prompt not found"


def load_analyst_names() -> list[str]:
    if not ANALYSTS_DIR.exists():
        return list(ANALYSTS)
    return [
        slug for slug, config in ANALYSTS.items()
        if (ANALYSTS_DIR / config["dir"] / "SKILL.md").exists()
    ]


CONTEXT_PROMPT = """You are a research assistant preparing a structured briefing on ticker {ticker}.

Search the web for current data and return a JSON object matching this schema. Populate every field you can with a specific number and cite it in `sources`. Use `null` for fields you cannot confirm — do NOT guess.

Priorities:
0. FIRST, search for something like "{ticker} stock ticker quote" and confirm which real company this ticker resolves to before researching anything else. Tickers are frequently ambiguous, reused across exchanges, delisted-and-reissued, or confusable with a similarly-spelled/different ticker — do not silently substitute a similar-sounding ticker or company from memory. Populate `company_name` and `exchange` with what you actually confirmed via search. Every other field in this schema must describe THAT confirmed company — if your initial assumption about the company turns out wrong, discard it and re-research under the confirmed identity.
1. Current price, YTD return, 52-week range (from Yahoo Finance or a similar source).
2. Market cap, P/E TTM, EPS TTM. Set pe_ttm to null if the company is unprofitable (do not write "N/M" as a string).
3. Revenue TTM, net income TTM (from the latest 10-Q/10-K).
4. Sell-side consensus price target (average, high, low, num analysts).
5. Recent events / catalysts in the last ~90 days (earnings, regulatory, product, M&A).
6. A 4-6 sentence `narrative` summarizing the current state in plain English — this is what the downstream analysts will read to orient themselves.
7. `shared_research` — prefetch the research every analyst would otherwise repeat, so it happens ONCE here instead of 7 times downstream:
   - `news_summary`: 2-4 sentences synthesizing the last ~90 days of news flow.
   - `analyst_activity`: recent sell-side rating / price-target revisions.
   - `industry_context`: sector backdrop, competitive position, key peers.
   - `bull_points` / `bear_points`: the main arguments each side makes, as reported in coverage.

Every URL you cite must appear once in `sources`. Report bull/bear points as they appear in published coverage — do not inject your own view.

market_cap_usd is in raw dollars (e.g. 365600000 for $365.6M, not "$365.6M"). Percentages are numbers (e.g. -19.76 for -19.76%, not "-19.76%"). Prices are numbers (2.68, not "$2.68")."""


# --- Shared context prefix (identical across all 7 analyst calls on a ticker) ---
# NOTE (2026-07-31): this used to be sent via the `system` field with
# cache_control so calls 2..N would hit Anthropic's prompt cache. Isolated
# via direct payload testing that /zo/ask silently drops the `system` field
# entirely when called from a Claude Code session — in every shape tested
# (content-block list, plain string, with or without cache_control). See
# Records/Reflections/2026-07-06-reflection.md "Addendum: 2026-07-31" for the
# repro. Now inlined into `input` instead: no cache reuse, but correct.
ANALYST_SYSTEM = """=== TICKER: {ticker} ===

A structured `context` object has already been prepared. It includes a `shared_research` block (news summary, recent sell-side revisions, industry/competitive context, and the bull/bear points from published coverage) that was fetched ONCE for every analyst. **Use it directly.** Do NOT re-fetch price, P/E, market cap, 52-week range, recent news flow, analyst revisions, or industry backdrop — that research is already in front of you.

When present, `context.filings` is the SEC-filings digest: XBRL metrics computed from the filings (TTM FCF, SBC % of revenue, YoY share change, net debt, debt maturities, DSO, accruals), red flags with sec.gov citations, filing-disclosed dated events, and the filings gate level. Treat its numbers as primary-source and authoritative over web figures. Do not re-research filings it already covers.

Only spend web-search budget on data unique to your role that is NOT already in context — e.g. live option chain / IV for Options, chart levels / RSI / volume for Technical, Form 4 / 13F filings for Sentiment. If the answer is already in `shared_research` or `filings`, reason from it instead of searching again.

CONTEXT:
```json
{context_json}
```

Response schema (every analyst returns this shape):

- `conviction`: High / Medium / Low — how sure you are.
- `stance`: Bullish / Neutral / Bearish — which way your role's evidence points. Required; conviction alone does not say direction.
- `position_pct`: your suggested position size as % of a diversified portfolio (0-100), or null if your role does not set sizing.
- `key_metrics`: your role's most important quantitative fields (see your SKILL.md for what to include). Use numbers, not prose.
- `strengths`: 2-5 items. Each is a specific data point (%, price, ratio) + why it matters — one to two sentences.
- `concerns`: 2-5 items, same format.
- `bottom_line`: one-sentence conclusion.

Focus on your unique angle. Do not restate context you were given."""


# --- Per-analyst input (varies each call; not cached) ---
ANALYST_INPUT = """You are a {analyst_name} analyst.
{extra_fields}
--- YOUR ROLE INSTRUCTIONS ---

{role_prompt}"""


# --- Synthesis context prefix (see ANALYST_SYSTEM note above: inlined into `input`, not `system`) ---
SYNTHESIS_SYSTEM = """You are a chief investment officer synthesizing analyst perspectives on {ticker} into a structured final recommendation.

CONTEXT:
```json
{context_json}
```"""


SYNTHESIS_INPUT = """You are synthesizing {num_analysts} analyst perspectives on {ticker}.

ANALYST OUTPUTS (structured JSON, one per analyst):
```json
{analyst_json}
```

Return a JSON object matching the synthesis schema. Key points:

1. **Weight the analysts correctly.**
   - **Thesis-driving** (Value, Growth, Macro): they set the buy/sell/hold verdict.
   - **Tactical** (Technical, Risk, Sentiment, Options): they modulate sizing, timing, and structure — they do NOT drive the verdict alone.
   - **Gating** (Filings): it does not argue for a BUY, but its red flags limit what you can recommend. `context.filings.gate` is enforced in code after you answer: level "block" caps the verdict at HOLD and position size at 1%; "caution" caps the verdict at BUY and size at 3%. Answer within the gate so your entry, sizing, and stop make sense at the capped size. Use the filing figures (share change, SBC, net debt, maturities) in impact_basis where relevant.
   - Do NOT let bullish sentiment justify a BUY when Value/Growth/Macro are weak.
   - If sentiment is euphoric and positioning is crowded, reduce sizing even if the thesis is intact.

2. **Scenarios must sum to ~100%.** Use the analysts' bull/bear/base ranges to set price targets. Set killer.probability_pct to 5-15 for most names.

3. **probability_weighted_target** = sum(scenario.prob_pct * scenario.price_target) / 100. Compute it; do not round to a round number.

4. **conviction_distribution** and **stance_distribution**: count the analysts' `conviction` and `stance` fields exactly. Each must sum to {num_analysts}. A High-conviction Bearish analyst is not support for a BUY — read stance, not just conviction.

5. **disagreements**: 0-4 items. Flag material analyst disagreements (e.g. "Value calls SELL, Sentiment calls contrarian ADD"). Empty array if consensus.

6. **risks**: 3-5 items, each with numbers, not Low/Medium/High labels:
   - `probability_pct`: chance it happens within the time horizon (0-100).
   - `impact_pct`: the drawdown to equity value if it happens, as a NEGATIVE percent (-18 means the stock falls 18%).
   - `impact_basis`: the arithmetic behind impact_pct, with the numbers shown (dilution %, EBITDA hit x multiple, lost revenue x margin x P/E, comparable precedent drawdown). A qualitative sentence is rejected.
   Use the Risk analyst's numbers and the context's market cap and multiples. Do not emit probability/impact/severity buckets or expected loss; the pipeline computes them.

7. **options_overlay**: pick 1-2 concrete strategies from the Options analyst's `options_strategies` field that match your final verdict. Put strikes, expiry, premium, max loss, and breakeven in `structure`; copy `risk_warning` verbatim (never empty). Empty array if the thesis is a full exit or the Options analyst didn't run.

8. **catalysts**: short/medium/long-term drivers derived from the analysts' key catalysts, including dated events in `context.filings.upcoming` (lockups, convert maturities, debt maturities).

REQUIRED SHAPE. Use exactly these top-level keys and nesting; no other names (not `summary`, `conviction`, `entry`, `killer`, `sizing` at the top level):
```
{{"verdict": "HOLD", "confidence": "Medium", "one_line_summary": "2-3 sentences: thesis, the numbers behind it, and the sizing call.",
  "bull_case": ["...", "..."], "bear_case": ["...", "..."],
  "scenarios": {{"base": {{"probability_pct": 45, "price_target": 0.0, "thesis": "..."}}, "bear": {{...}}, "bull": {{...}}, "killer": {{...}}}},
  "probability_weighted_target": 0.0,
  "conviction_distribution": {{"High": 0, "Medium": 0, "Low": 0}}, "stance_distribution": {{"Bullish": 0, "Neutral": 0, "Bearish": 0}},
  "disagreements": ["..."],
  "risks": [{{"risk": "...", "probability_pct": 30, "impact_pct": -20, "impact_basis": "..."}}],
  "action": {{"position_size_pct": 2.0, "entry": "...", "stop_loss": "...", "time_horizon": "...", "key_metric_to_watch": "..."}},
  "options_overlay": [{{"strategy": "...", "structure": "...", "when_to_use": "...", "risk_warning": "..."}}],
  "catalysts": {{"short_term": "one string; dated items separated by '; '", "medium_term": "...", "long_term": "..."}}}}
```
The killer scenario lives inside `scenarios`, and sizing, entry and stop live inside `action`. Each catalyst value is a single string, not a list.

Be numerate. Every price target and probability is a number, not a string."""


async def probe_concurrency(session: aiohttp.ClientSession) -> dict:
    """Pre-flight probe to detect workspace-level 429 contention.

    Fires a tiny /zo/ask ping and reports:
      - free_slots_estimate: 5 - (concurrent_429s observed in a 2-shot probe)
      - recommended_pacing: "fast" (0 backoff), "normal" (5s gap), "slow" (15s gap)
      - should_wait_seconds: if probe itself was rate-limited, how long to back off

    The probe is best-effort; a probe failure NEVER blocks the main run, it
    just emits a warning. Skill execution remains serial regardless.
    """
    ping_payload = {
        "input": "Respond with the single word: ready",
        "model_name": MODEL_NAME,
    }
    headers = {"authorization": TOKEN, "content-type": "application/json"}
    rate_limited_count = 0
    latency_ms = None
    try:
        async with session.post(
            API_URL,
            headers=headers,
            json=ping_payload,
            timeout=aiohttp.ClientTimeout(total=PROBE_TIMEOUT_SECONDS),
        ) as resp:
            latency_ms = (resp.headers.get("x-response-time-ms"))
            if resp.status == 429:
                rate_limited_count = 1
            elif resp.status == 200:
                pass
            else:
                # Unexpected status (5xx, auth, etc.) — don't trust the probe.
                return {
                    "free_slots_estimate": "unknown",
                    "recommended_pacing": "normal",
                    "should_wait_seconds": 0,
                    "note": f"probe got HTTP {resp.status}",
                }
    except (asyncio.TimeoutError, Exception) as e:
        return {
            "free_slots_estimate": "unknown",
            "recommended_pacing": "normal",
            "should_wait_seconds": 0,
            "note": f"probe exception: {type(e).__name__}",
        }

    # Second ping 250ms later to sample the window more aggressively.
    await asyncio.sleep(0.25)
    try:
        async with session.post(
            API_URL,
            headers=headers,
            json=ping_payload,
            timeout=aiohttp.ClientTimeout(total=PROBE_TIMEOUT_SECONDS),
        ) as resp:
            if resp.status == 429:
                rate_limited_count += 1
    except Exception:
        pass

    # 0/2 rate-limited → clean. 1/2 → mild contention. 2/2 → heavy.
    if rate_limited_count == 0:
        return {
            "free_slots_estimate": WORKSPACE_CONCURRENCY_CAP,
            "recommended_pacing": "fast",
            "should_wait_seconds": 0,
            "probe_429s": 0,
        }
    if rate_limited_count == 1:
        return {
            "free_slots_estimate": max(WORKSPACE_CONCURRENCY_CAP - 2, 1),
            "recommended_pacing": "normal",
            "should_wait_seconds": 5,
            "probe_429s": 1,
        }
    return {
        "free_slots_estimate": 1,
        "recommended_pacing": "slow",
        "should_wait_seconds": 15,
        "probe_429s": 2,
    }


async def call_api(
    session: aiohttp.ClientSession,
    payload: dict,
    timeout: int = 180,
) -> dict | None:
    """POST to /zo/ask with exponential backoff and full jitter on 429/503.

    Backoff schedule (after 429/503):
        attempt 0: 0..2s   (jitter 0..BASE * 2^0 = 0..2)
        attempt 1: 0..4s   (jitter 0..BASE * 2^1 = 0..4)
        attempt 2: 0..8s   (jitter 0..BASE * 2^2 = 0..8)
    Capped at MAX_BACKOFF_SECONDS (60s) on the pre-jitter window.

    Full jitter means the actual wait is uniform(0, cap). This de-synchronizes
    concurrent callers so they don't all retry at the same instant. See the
    AWS Architecture Blog post on exponential backoff and jitter for the
    reasoning (the "Equal Jitter" / "Full Jitter" trade-off curves).
    """
    headers = {
        "authorization": TOKEN,
        "content-type": "application/json",
    }
    for attempt in range(MAX_RETRIES):
        try:
            async with session.post(
                API_URL,
                headers=headers,
                json=payload,
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as resp:
                if resp.status == 200:
                    return await resp.json()
                elif resp.status in (429, 503):
                    cap = min(BASE_BACKOFF_SECONDS * (2 ** attempt), MAX_BACKOFF_SECONDS)
                    wait = random.uniform(0, cap)
                    log(
                        f"  Rate limited (HTTP {resp.status}) attempt {attempt+1}/{MAX_RETRIES}; "
                        f"backoff cap={cap:.1f}s, jittered wait={wait:.2f}s"
                    )
                    await asyncio.sleep(wait)
                else:
                    text = await resp.text()
                    log(f"  HTTP {resp.status}: {text[:200]}")
                    if attempt == MAX_RETRIES - 1:
                        return None
        except asyncio.TimeoutError:
            log(f"  Timeout on attempt {attempt+1}/{MAX_RETRIES}")
            if attempt == MAX_RETRIES - 1:
                return None
        except Exception as e:
            log(f"  Error: {e}")
            if attempt == MAX_RETRIES - 1:
                return None
            await asyncio.sleep(2)
    return None


def context_for_prompt(context: dict, max_events: int = 15) -> str:
    """Compact, prompt-facing serialization of the context object.

    Applied to the copy inlined into the 7 analyst prompts + synthesis — NOT
    the on-disk copy, which stays full and indented for downstream consumers.

    - Drops top-level `sources[]`: those citations back the headline numbers
      analysts are told not to re-fetch, so they are dead weight in a reasoning
      prompt. Analysts cite their own URLs in their own `sources[]`.
    - Trims `recent_events[]` to the most recent `max_events` so the payload is
      bounded without an unsafe byte-slice that could cut mid-JSON.
    - No indentation, tight separators, `ensure_ascii=False` (keeps CJK company
      names as-is instead of \\uXXXX). ~25-35% fewer tokens than indent=2.
    """
    if not context:
        return "{}"
    trimmed = {k: v for k, v in context.items() if k != "sources"}
    events = trimmed.get("recent_events")
    if isinstance(events, list) and len(events) > max_events:
        trimmed["recent_events"] = events[:max_events]
    return json.dumps(trimmed, separators=(",", ":"), ensure_ascii=False)


def perspectives_for_prompt(perspectives: dict) -> str:
    """Compact, prompt-facing serialization of the analyst outputs for synthesis.

    Applied to the copy inlined into the synthesis prompt — NOT the on-disk
    copy, which stays full for downstream consumers.

    Strips each analyst's `sources[]`: the CIO forms a verdict from the
    analysts' reasoning (conviction, strengths, concerns, key_metrics,
    options_strategies), not by re-reading their citations. Error placeholders
    are passed through unchanged so the CIO still sees which analysts failed.
    No indent, tight separators, `ensure_ascii=False`. Replaces the old
    `json.dumps(..., indent=2)[:20000]` byte-slice that could cut mid-JSON.
    """
    slimmed = {}
    for name, p in perspectives.items():
        if isinstance(p, dict):
            slimmed[name] = {k: v for k, v in p.items() if k != "sources"}
        else:
            slimmed[name] = p
    return json.dumps(slimmed, separators=(",", ":"), ensure_ascii=False)


def _extract_structured(result: dict | None) -> dict | None:
    """Zo /zo/ask returns {"output": ...} where output is a dict if
    output_format was requested."""
    if not result:
        return None
    out = result.get("output")
    if isinstance(out, dict):
        return out
    if isinstance(out, str):
        try:
            return json.loads(out)
        except json.JSONDecodeError:
            log(f"  Warning: output was a string but not valid JSON ({len(out)} chars).")
    return None


def _bucket(value: float, thresholds) -> str:
    for floor, label in thresholds:
        if value >= floor:
            return label
    return thresholds[-1][1]


def validate_risks(synth: dict) -> tuple[list[dict], list[str]]:
    """Check synthesis.risks against the v3 numeric contract.

    Returns (normalized_valid_risks, errors). Each valid risk gains the derived
    `probability`, `impact`, `severity` buckets and `expected_loss_pct`, so
    consumers that read the v2 bucket fields keep working. Positive impact_pct
    values are flipped to negative; everything else that is off-contract is an
    error and the item is dropped.
    """
    risks = synth.get("risks")
    if not isinstance(risks, list) or not risks:
        return [], ["`risks` is missing or empty; return 3-5 risk objects."]

    valid: list[dict] = []
    errors: list[str] = []
    for i, r in enumerate(risks, 1):
        if not isinstance(r, dict):
            errors.append(f"risks[{i}] is not an object.")
            continue
        name = str(r.get("risk") or "").strip()
        label = f"risks[{i}] ({name[:40] or 'unnamed'})"
        item_errors = []
        if not name:
            item_errors.append(f"{label}: `risk` is empty.")

        prob = r.get("probability_pct")
        if isinstance(prob, bool) or not isinstance(prob, (int, float)):
            item_errors.append(f"{label}: `probability_pct` must be a number 0-100, got {prob!r}.")
        elif not 0 < prob <= 100:
            item_errors.append(f"{label}: `probability_pct` {prob} is outside (0, 100].")

        impact = r.get("impact_pct")
        if isinstance(impact, bool) or not isinstance(impact, (int, float)):
            item_errors.append(f"{label}: `impact_pct` must be a negative number (-100 to -1), got {impact!r}.")
        elif not 1 <= abs(impact) <= 100:
            item_errors.append(f"{label}: `impact_pct` {impact} must be between -100 and -1.")

        basis = str(r.get("impact_basis") or "").strip()
        if len(basis) < 15 or not any(ch.isdigit() for ch in basis):
            item_errors.append(
                f"{label}: `impact_basis` must show the arithmetic with numbers, got {basis!r}."
            )

        if item_errors:
            errors.extend(item_errors)
            continue

        impact = -abs(float(impact))
        prob = float(prob)
        expected_loss = round(prob * impact / 100, 2)
        valid.append({
            "risk": name,
            "probability_pct": prob,
            "impact_pct": impact,
            "impact_basis": basis,
            "expected_loss_pct": expected_loss,
            "probability": _bucket(prob, RISK_PROBABILITY_BUCKETS),
            "impact": _bucket(abs(impact), RISK_IMPACT_BUCKETS),
            "severity": _bucket(abs(expected_loss), RISK_SEVERITY_BUCKETS),
        })

    if len(valid) < 2 and not errors:
        errors.append("Fewer than 2 risks; return 3-5.")
    valid.sort(key=lambda x: x["expected_loss_pct"])
    return valid, errors


async def fetch_context(
    session: aiohttp.ClientSession,
    ticker: str,
    model: str,
) -> dict:
    """Return a structured context dict, or an empty dict + logged warning."""
    log(f"[Context] Fetching structured briefing for {ticker}...")
    payload = {
        "input": CONTEXT_PROMPT.format(ticker=ticker),
        "model_name": model,
        "output_format": CONTEXT_SCHEMA,
    }
    result = await call_api(session, payload, timeout=CONTEXT_TIMEOUT)
    context = _extract_structured(result)
    if context is None:
        log("[Context] Failed to parse structured context; downstream analysts will get an empty object.")
        return {}
    log(f"[Context] Done. price={context.get('price')} "
        f"ytd={context.get('ytd_return_pct')} "
        f"events={len(context.get('recent_events') or [])}")
    return context


async def run_analyst(
    session: aiohttp.ClientSession,
    ticker: str,
    slug: str,
    context: dict,
    model: str,
) -> dict:
    """Return a structured analyst dict, or an error placeholder."""
    name = analyst_label(slug)
    log(f"[{name}] Starting analysis of {ticker}...")

    role_prompt = load_analyst_prompt(slug)
    if role_prompt.startswith("Error:"):
        log(f"[{name}] {role_prompt}")
        return {"error": role_prompt}

    if slug == "options":
        extra = ("\nAdditional field for your role:\n- `options_strategies`: 3-5 concrete structures from your menu. "
                 "Each has name, structure, premium, max_gain, max_loss, breakeven, quote_as_of, "
                 "when_to_use, risk_warning (never empty). Cover at least one bullish, one range-bound "
                 "or income, and one hedging structure — you do not see the other analysts' thesis.\n")
    elif slug == "risk":
        extra = "\nAdditional field for your role:\n- `hedging_ideas`: 2-3 specific hedges (instrument or structure).\n"
    else:
        extra = ""

    system_text = ANALYST_SYSTEM.format(
        ticker=ticker,
        context_json=context_for_prompt(context),
    )
    input_text = ANALYST_INPUT.format(
        analyst_name=name,
        extra_fields=extra,
        role_prompt=role_prompt,
    )

    payload = {
        "input": f"{system_text}\n\n{input_text}",
        "model_name": model,
        "output_format": ANALYST_SCHEMA,
    }
    result = await call_api(session, payload, timeout=ANALYST_TIMEOUT)
    analyst_out = _extract_structured(result)
    if analyst_out is None:
        log(f"[{name}] Failed after {MAX_RETRIES} attempts.")
        return {"error": f"Analysis unavailable after {MAX_RETRIES} retries."}

    log(f"[{name}] Done. conviction={analyst_out.get('conviction')} "
        f"strengths={len(analyst_out.get('strengths') or [])} "
        f"concerns={len(analyst_out.get('concerns') or [])}")
    return analyst_out


async def synthesize(
    session: aiohttp.ClientSession,
    ticker: str,
    context: dict,
    perspectives: dict,
    model: str,
) -> dict:
    """Return a structured synthesis dict."""
    num_analysts = len([p for p in perspectives.values()
                        if isinstance(p, dict) and "error" not in p])
    log(f"[Synthesis] Combining {num_analysts} perspectives...")
    system_text = SYNTHESIS_SYSTEM.format(
        ticker=ticker,
        context_json=context_for_prompt(context),
    )
    input_text = SYNTHESIS_INPUT.format(
        ticker=ticker,
        num_analysts=num_analysts,
        analyst_json=perspectives_for_prompt(perspectives),
    )
    payload = {
        "input": f"{system_text}\n\n{input_text}",
        "model_name": model,
        "output_format": SYNTHESIS_SCHEMA,
    }
    result = await call_api(session, payload, timeout=SYNTHESIS_TIMEOUT)
    synth = _extract_structured(result)
    if synth is None:
        log("[Synthesis] Failed to produce structured synthesis.")
        return {"error": "Synthesis unavailable."}
    raw_keys = sorted(synth.keys())
    synth, coerced = coerce_synthesis(synth)
    log(f"[Synthesis] Done. verdict={synth.get('verdict')} confidence={synth.get('confidence')}")
    if coerced:
        log(f"[Contract] Coerced off-schema synthesis: {'; '.join(coerced)}")

    risks, risk_errors = validate_risks(synth)
    shape_errors = contract_errors(synth)
    attempts, retry_used = 1, False
    errors = risk_errors + shape_errors
    if errors:
        log(f"[Validate] Synthesis failed {len(errors)} check(s); retrying synthesis once:")
        for e in errors:
            log(f"  - {e}")
        retry_payload = dict(payload)
        retry_payload["input"] = (
            payload["input"]
            + "\n\nYOUR PREVIOUS ANSWER FAILED VALIDATION. Fix these problems and return the "
              "full synthesis again, using exactly the key names in the REQUIRED SHAPE above:\n- "
            + "\n- ".join(errors)
        )
        attempts = 2
        retry = _extract_structured(
            await call_api(session, retry_payload, timeout=SYNTHESIS_TIMEOUT)
        )
        if retry is not None:
            retry_raw_keys = sorted(retry.keys())
            retry, retry_coerced = coerce_synthesis(retry)
            retry_risks, retry_risk_errors = validate_risks(retry)
            retry_shape_errors = contract_errors(retry)
            retry_total = len(retry_risk_errors) + len(retry_shape_errors)
            # Never trade a complete shape for cleaner risks: the retry must not
            # lose required fields, and must improve on the total error count.
            if len(retry_shape_errors) <= len(shape_errors) and (
                    retry_total < len(errors) or len(retry_risks) > len(risks)):
                synth, risks, risk_errors, shape_errors = (
                    retry, retry_risks, retry_risk_errors, retry_shape_errors)
                raw_keys, coerced, retry_used = retry_raw_keys, retry_coerced, True
                log(f"[Validate] Retry used. verdict={synth.get('verdict')}")
            else:
                log("[Validate] Retry was not better; keeping the first synthesis.")
        else:
            log("[Validate] Retry call failed; keeping the first synthesis.")

    synth["risks"] = risks
    if risk_errors or shape_errors:
        synth["_validation"] = {"risks_errors": risk_errors, "contract_errors": shape_errors}
        log(f"[Validate] WARN: {len(risk_errors)} risk error(s) and {len(shape_errors)} shape "
            f"error(s) remain after retry; {len(risks)} risks kept. See synthesis._validation.")
    else:
        log(f"[Validate] Synthesis OK ({len(risks)} risks, all required fields present).")
    synth["_run"] = {
        "model": model,
        "attempts": attempts,
        "retry_used": retry_used,
        "raw_keys": raw_keys,
        "coerced": coerced,
    }
    return synth


# --------------------------------------------------------------------------
# Filings analyst (Phase 1b) and filings gate (Phase 2c)
# --------------------------------------------------------------------------

FILINGS_INPUT = """You are the Filings analyst for {ticker}.

A deterministic SEC EDGAR pull has already been run. Its numbers come straight from XBRL and the filing index; do NOT recompute or second-guess them. `hard_flags` were detected by code (8-K item codes, late-filing notices, control and going-concern language) — each one must appear in your `red_flags` with your read of it. `text_signals` are keyword hits that need your judgment (most "material weakness" mentions are boilerplate; say so only if one is real). `new_risk_factors` are paragraphs in the latest 10-K with little overlap with the prior 10-K: judge which are substantive.

EDGAR DATA:
```json
{edgar_json}
```

--- YOUR ROLE INSTRUCTIONS ---

{role_prompt}"""


def edgar_for_prompt(data: dict) -> str:
    """Prompt-facing EDGAR data: drops the contact status and bulky raw fields."""
    slim = {k: v for k, v in data.items() if k not in ("contact", "fetched_at")}
    m = slim.get("metrics")
    if isinstance(m, dict):
        slim["metrics"] = {k: v for k, v in m.items() if v is not None}
    return json.dumps(slim, separators=(",", ":"), ensure_ascii=False, default=str)


_NAME_STOPWORDS = {"inc", "corp", "corporation", "ltd", "limited", "plc", "co", "company",
                   "holdings", "group", "the", "sa", "nv", "ag", "se", "class", "a", "b"}


def _name_tokens(name: str) -> set:
    return {t for t in re.findall(r"[a-z0-9]+", (name or "").lower()) if t not in _NAME_STOPWORDS}


def apply_edgar_to_context(context: dict, data: dict) -> None:
    """Replace web-sourced TTM revenue / net income with XBRL values (USD only),
    and flag a company-name mismatch between the context call and EDGAR."""
    if not data.get("available"):
        return
    a, b = _name_tokens(context.get("company_name", "")), _name_tokens(data.get("entity_name", ""))
    if a and b and not (a & b):
        log(f"[EDGAR] WARN: context company '{context.get('company_name')}' does not match "
            f"EDGAR entity '{data.get('entity_name')}'. Check the ticker.")
        context["_edgar_name_mismatch"] = {"context": context.get("company_name"),
                                           "edgar": data.get("entity_name")}
    metrics = data.get("metrics") or {}
    overrides = {}
    for field, key in (("revenue_ttm_usd", "revenue_ttm"), ("net_income_ttm_usd", "net_income_ttm")):
        x = metrics.get(key)
        if not isinstance(x, dict) or x.get("unit") != "USD" or x.get("value") is None:
            continue
        old = context.get(field)
        context[field] = x["value"]
        overrides[field] = {"web": old, "edgar": x["value"], "period_end": x.get("period_end")}
    if overrides:
        context["_edgar_overrides"] = overrides
        context.setdefault("sources", []).append(
            {"label": "SEC EDGAR XBRL companyfacts", "url": data.get("metrics_source", "")})
        log(f"[EDGAR] Context TTM figures replaced from XBRL: {', '.join(overrides)}")


_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def validate_filings(out: dict) -> tuple[dict, list[str]]:
    """Check the Filings analyst's red_flags citations. Returns (cleaned, errors);
    invalid red flags are dropped from the cleaned copy."""
    errors: list[str] = []
    if not str(out.get("filing_summary") or "").strip():
        errors.append("`filing_summary` is empty.")
    flags = out.get("red_flags")
    if not isinstance(flags, list):
        errors.append("`red_flags` must be an array (empty if none).")
        flags = []
    kept = []
    for i, f in enumerate(flags, 1):
        if not isinstance(f, dict):
            errors.append(f"red_flags[{i}] is not an object.")
            continue
        label = f"red_flags[{i}] ({str(f.get('flag') or '')[:40] or 'unnamed'})"
        e = []
        if "sec.gov" not in str(f.get("url") or ""):
            e.append(f"{label}: `url` must be the sec.gov URL of the filing, got {f.get('url')!r}.")
        if not _DATE_RE.match(str(f.get("filing_date") or "")):
            e.append(f"{label}: `filing_date` must be YYYY-MM-DD, got {f.get('filing_date')!r}.")
        if not str(f.get("form") or "").strip():
            e.append(f"{label}: `form` is empty.")
        if f.get("severity") not in FILINGS_RED_FLAG_SEVERITIES:
            e.append(f"{label}: `severity` must be one of {FILINGS_RED_FLAG_SEVERITIES}.")
        if f.get("category") not in FILINGS_RED_FLAG_CATEGORIES:
            e.append(f"{label}: `category` {f.get('category')!r} is not an allowed value.")
        if len(str(f.get("detail") or "").strip()) < 20:
            e.append(f"{label}: `detail` must state what the filing says and why it matters.")
        if e:
            errors.extend(e)
        else:
            kept.append(f)
    cleaned = dict(out)
    cleaned["red_flags"] = kept
    return cleaned, errors


_HARD_FLAG_CATEGORY = {
    "1.03": "going_concern", "4.02": "restatement_non_reliance", "3.01": "other",
    "2.04": "covenant_or_default", "4.01": "auditor_change", "1.05": "other",
    "2.06": "accounting_policy_change",
}


def _hard_flag_category(flag: dict) -> str:
    text = flag.get("flag", "")
    m = re.search(r"Item (\d\.\d\d)", text)
    if m:
        return _HARD_FLAG_CATEGORY.get(m.group(1), "other")
    if "Late filing" in text:
        return "late_filing"
    if "Going-concern" in text:
        return "going_concern"
    if "Controls" in text:
        return "controls_material_weakness"
    return "other"


def merge_hard_flags(out: dict, data: dict) -> None:
    """Every code-detected hard flag ends up in red_flags, even if the model skipped it."""
    flags = out.setdefault("red_flags", [])
    cited = {(f.get("url"), f.get("category")) for f in flags}
    cited_urls = {f.get("url") for f in flags}
    for h in data.get("hard_flags") or []:
        cat = _hard_flag_category(h)
        if (h.get("url"), cat) in cited or (h.get("url") in cited_urls and cat == "other"):
            continue
        flags.append({
            "flag": h.get("flag"),
            "category": cat,
            "severity": "Critical" if h.get("level") == "block" else "High",
            "form": h.get("form"),
            "filing_date": h.get("filing_date"),
            "url": h.get("url"),
            "detail": (h.get("snippet") or h.get("flag") or "")[:500]
                      + " [detected by code; not reviewed by the Filings analyst]",
            "source": "edgar.py",
        })
    order = {s: i for i, s in enumerate(FILINGS_RED_FLAG_SEVERITIES)}
    flags.sort(key=lambda f: order.get(f.get("severity"), 9))


def filings_gate(data: dict | None, filings_out: dict | None) -> dict:
    """Gate level and reasons. 'block' only from code-verified EDGAR facts."""
    reasons, level = [], "none"
    for h in (data or {}).get("hard_flags") or []:
        reasons.append({k: h.get(k) for k in ("flag", "level", "form", "filing_date", "url")}
                       | {"source": "edgar.py"})
        if h.get("level") == "block":
            level = "block"
        elif h.get("level") == "caution" and level == "none":
            level = "caution"
    for f in (filings_out or {}).get("red_flags") or []:
        if f.get("severity") == "Critical" and f.get("source") != "edgar.py":
            reasons.append({"flag": f.get("flag"), "level": "caution", "form": f.get("form"),
                            "filing_date": f.get("filing_date"), "url": f.get("url"),
                            "source": "Filings analyst"})
            if level == "none":
                level = "caution"
    gate = {"level": level, "reasons": reasons}
    if level != "none":
        gate["max_position_pct"] = FILINGS_GATE_POSITION_CAP_PCT[level]
        gate["verdict_cap"] = FILINGS_GATE_VERDICT_CAP[level]
    return gate


EDGAR_METRIC_KEYS = {
    "fcf_ttm": "fcf_ttm_usd", "fcf_margin_pct": "fcf_margin_pct",
    "sbc_pct_revenue": "sbc_pct_revenue", "share_change_yoy_pct": "share_change_yoy_pct",
    "net_debt": "net_debt_usd", "interest_coverage_x": "interest_coverage_x",
    "dso_days": "dso_days", "dso_days_1y_ago": "dso_days_1y_ago",
    "accruals_ratio_pct": "accruals_ratio_pct",
}


def build_filings_context(data: dict | None, filings_out: dict | None, gate: dict) -> dict:
    """Compact digest injected as context.filings for the other analysts and the CIO."""
    if not data or not data.get("available"):
        return {"available": False,
                "reason": (data or {}).get("reason") or "EDGAR pull did not run."}
    metrics = data.get("metrics") or {}
    derived = metrics.get("derived") or {}
    digest = {
        "available": True,
        "entity_name": data.get("entity_name"),
        "filer_type": data.get("filer_type"),
        "latest_annual": data.get("latest_annual"),
        "latest_quarterly": data.get("latest_quarterly"),
        "metrics": {EDGAR_METRIC_KEYS[k]: derived.get(k) for k in EDGAR_METRIC_KEYS},
        "debt_maturities": metrics.get("debt_maturities"),
        "capital_raising_filings_12m": [
            f"{c['form']} {c['filing_date']}" for c in data.get("capital_raising_12m") or []],
        "gate": {k: gate[k] for k in ("level", "max_position_pct", "verdict_cap") if k in gate},
    }
    if filings_out and "error" not in filings_out:
        digest["summary"] = filings_out.get("filing_summary")
        digest["red_flags"] = [
            {k: f.get(k) for k in ("flag", "category", "severity", "form", "filing_date", "url", "detail")}
            for f in filings_out.get("red_flags") or []]
        digest["upcoming"] = filings_out.get("upcoming_filing_catalysts") or []
    else:
        digest["red_flags"] = [
            {k: h.get(k) for k in ("flag", "level", "form", "filing_date", "url")}
            for h in data.get("hard_flags") or []]
        digest["note"] = "Filings analyst did not run; only code-detected flags are listed."
    return digest


async def run_filings_analyst(
    session: aiohttp.ClientSession,
    ticker: str,
    context: dict,
    data: dict,
    model: str,
) -> dict:
    """Run the Filings analyst on the EDGAR pull; validate citations, retry once."""
    name = analyst_label("filings")
    role_prompt = load_analyst_prompt("filings")
    if role_prompt.startswith("Error:"):
        log(f"[{name}] {role_prompt}")
        return {"error": role_prompt}
    if not data.get("available"):
        log(f"[{name}] Skipped: {data.get('reason')}")
        return {"error": f"No SEC filings: {data.get('reason')}"}

    log(f"[{name}] Starting filings review of {ticker}...")
    system_text = ANALYST_SYSTEM.format(ticker=ticker, context_json=context_for_prompt(context))
    input_text = FILINGS_INPUT.format(ticker=ticker, edgar_json=edgar_for_prompt(data),
                                      role_prompt=role_prompt)
    payload = {
        "input": f"{system_text}\n\n{input_text}",
        "model_name": model,
        "output_format": FILINGS_SCHEMA,
    }
    out = _extract_structured(await call_api(session, payload, timeout=FILINGS_TIMEOUT))
    if out is None:
        log(f"[{name}] Failed after {MAX_RETRIES} attempts; continuing with code-detected flags only.")
        return {"error": f"Analysis unavailable after {MAX_RETRIES} retries."}

    cleaned, errors = validate_filings(out)
    if errors:
        log(f"[Validate] Filings output failed {len(errors)} check(s); retrying once:")
        for e in errors:
            log(f"  - {e}")
        retry_payload = dict(payload)
        retry_payload["input"] = (payload["input"] + "\n\nYOUR PREVIOUS ANSWER FAILED VALIDATION. "
                                  "Fix these problems and return the full answer again:\n- "
                                  + "\n- ".join(errors))
        retry = _extract_structured(await call_api(session, retry_payload, timeout=FILINGS_TIMEOUT))
        if retry is not None:
            r_clean, r_errors = validate_filings(retry)
            if len(r_errors) < len(errors):
                cleaned, errors = r_clean, r_errors
                log("[Validate] Filings retry used.")
    if errors:
        cleaned["_validation"] = {"red_flag_errors": errors}
        log(f"[Validate] WARN: {len(errors)} filings error(s) remain; invalid red flags dropped.")

    merge_hard_flags(cleaned, data)
    derived = (data.get("metrics") or {}).get("derived") or {}
    km = cleaned.setdefault("key_metrics", {})
    for src, dst in EDGAR_METRIC_KEYS.items():
        if derived.get(src) is not None:
            km[dst] = derived[src]
    log(f"[{name}] Done. stance={cleaned.get('stance')} red_flags={len(cleaned.get('red_flags') or [])}")
    return cleaned


def apply_filings_gate(synth: dict, gate: dict) -> None:
    """Cap verdict and position size per the gate; record what changed."""
    record = dict(gate)
    record["changes"] = []
    if gate["level"] != "none" and "error" not in synth:
        cap = gate["verdict_cap"]
        verdict = synth.get("verdict")
        if verdict in VERDICT_ORDER and VERDICT_ORDER.index(verdict) > VERDICT_ORDER.index(cap):
            synth["verdict"] = cap
            record["changes"].append(f"verdict {verdict} -> {cap}")
        action = synth.get("action") or {}
        size = action.get("position_size_pct")
        if isinstance(size, (int, float)) and size > gate["max_position_pct"]:
            action["position_size_pct"] = gate["max_position_pct"]
            record["changes"].append(f"position_size_pct {size} -> {gate['max_position_pct']}")
        if record["changes"]:
            log(f"[Gate] Filings gate '{gate['level']}' applied: {'; '.join(record['changes'])}")
    synth["filings_gate"] = record


def redact_contact(obj):
    """Belt and braces: the SEC contact must never reach saved or printed output."""
    contact = edgar.contact_value()
    if not contact:
        return obj
    text = json.dumps(obj)
    if contact.lower() not in text.lower():
        return obj
    log("[Redact] WARN: SEC contact address found in output; redacted before save.")
    return json.loads(re.sub(re.escape(contact), "[redacted]", text, flags=re.I))


async def main():
    parser = argparse.ArgumentParser(description="Multi-perspective investment analysis (schema v2)")
    parser.add_argument("ticker", nargs="?", default="NVDA")
    parser.add_argument("-p", "--perspective", choices=list(ANALYSTS),
                        type=str.lower, help="Run single analyst only")
    parser.add_argument("--email", "-e", type=str, default=None,
                        help="Send report to this email. Defaults to user default.")
    parser.add_argument("--model", "-m", type=str, default=None,
                        help="AI model to use (overrides ZO_MODEL env var).")
    parser.add_argument("--no-email", action="store_true",
                        help="Suppress email delivery. Does NOT affect the JSON write "
                             "or the stderr handoff marker.")
    args = parser.parse_args()
    ticker = args.ticker.upper()

    effective_model = args.model if args.model else MODEL_NAME

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)

    available_analysts = load_analyst_names()
    log(f"[Setup] Found analysts: {[analyst_label(s) for s in available_analysts]}")
    if not edgar.contact_status()["configured"]:
        log("[EDGAR] SEC_EDGAR_CONTACT is not set; using a placeholder contact. "
            "Set it in Zo Settings > Advanced > Secrets.")
    log(f"[Setup] Model: {effective_model}")

    if args.perspective:
        requested = args.perspective
        if requested in available_analysts:
            available_analysts = [requested]
            log(f"[Setup] Single-perspective mode: running only {analyst_label(requested)}")
        else:
            print(json.dumps({"error": f"Perspective '{requested}' not available"}))
            sys.exit(1)

    if not TOKEN:
        print(json.dumps({"error": "ZO_CLIENT_IDENTITY_TOKEN not set"}))
        sys.exit(1)

    async with aiohttp.ClientSession() as session:
        # --- Pre-flight concurrency probe (best-effort) ---
        # Two tiny /zo/ask pings to sample 429 contention. Skill execution is
        # always serial, so this probe ONLY informs the inter-call pacing and
        # does not change the parallelism model. Probe failure is non-fatal.
        try:
            probe = await probe_concurrency(session)
            log(
                f"[Probe] workspace_concurrency_cap={WORKSPACE_CONCURRENCY_CAP} "
                f"free_slots_estimate={probe.get('free_slots_estimate')} "
                f"recommended_pacing={probe.get('recommended_pacing')} "
                f"should_wait_seconds={probe.get('should_wait_seconds')} "
                f"note={probe.get('note', 'ok')}"
            )
        except Exception as e:
            log(f"[Probe] Unexpected error (non-fatal): {e}")
            probe = {"recommended_pacing": "normal", "should_wait_seconds": 0}

        if probe.get("should_wait_seconds", 0) > 0:
            log(f"[Probe] Backing off {probe['should_wait_seconds']}s before starting analysts...")
            await asyncio.sleep(probe["should_wait_seconds"])

        # Map pacing recommendation to inter-analyst gap. Probe only suggests;
        # MIN/MAX clamps keep us inside known-safe bounds.
        pacing = probe.get("recommended_pacing", "normal")
        if pacing == "fast":
            inter_gap = MIN_INTER_ANALYST_GAP_SECONDS
        elif pacing == "slow":
            inter_gap = MAX_INTER_ANALYST_GAP_SECONDS
        else:
            inter_gap = 5  # historical default; matches MIN+offset
        log(f"[Pacing] Inter-analyst gap = {inter_gap}s (pacing={pacing})")

        log(f"[Phase 1] Structured context + {len(available_analysts)} analyst(s) for {ticker}")

        async def _edgar_pull():
            try:
                return await asyncio.to_thread(edgar.fetch_filings, ticker)
            except Exception as e:
                log(f"[EDGAR] Pull failed (non-fatal): {e}")
                return {"available": False, "reason": f"EDGAR pull failed: {e}"}

        context, filings_data = await asyncio.gather(
            fetch_context(session, ticker, effective_model), _edgar_pull())
        if filings_data.get("available"):
            log(f"[EDGAR] {filings_data.get('entity_name')} ({filings_data.get('filer_type')}): "
                f"{len(filings_data.get('hard_flags') or [])} hard flag(s), "
                f"gate={filings_data.get('gating_level')}")
        else:
            log(f"[EDGAR] No filings: {filings_data.get('reason')}")
        apply_edgar_to_context(context, filings_data)

        perspectives: dict = {}
        pre = [s for s in available_analysts if ANALYSTS[s].get("phase") == "pre"]
        main_analysts = [s for s in available_analysts if ANALYSTS[s].get("phase") != "pre"]
        filings_out = None
        if "filings" in pre:
            log("[Phase 1b] Filings analyst...")
            filings_out = await run_filings_analyst(
                session, ticker, context, filings_data, effective_model)
            if not filings_out.get("error", "").startswith("No SEC filings"):
                perspectives[analyst_label("filings")] = filings_out
            if main_analysts:
                await asyncio.sleep(inter_gap)
        gate = filings_gate(filings_data, filings_out if filings_out and "error" not in filings_out else None)
        context["filings"] = build_filings_context(
            filings_data, filings_out if filings_out and "error" not in filings_out else None, gate)

        for i, slug in enumerate(main_analysts):
            log(f"[Phase 1] Running {analyst_label(slug)} analyst...")
            perspectives[analyst_label(slug)] = await run_analyst(
                session, ticker, slug, context, effective_model,
            )
            if i < len(main_analysts) - 1:
                await asyncio.sleep(inter_gap)

        errors = [k for k, v in perspectives.items()
                  if isinstance(v, dict) and "error" in v]
        log(f"[Phase 1] Complete. {len(perspectives)} perspectives, {len(errors)} errors.")

        if args.perspective:
            output = {
                "schema_version": SCHEMA_VERSION,
                "ticker": ticker,
                "context": context,
                "perspective": analyst_label(args.perspective),
                "analysis": perspectives.get(analyst_label(args.perspective), {}),
                "filings_data": filings_data,
            }
            output = redact_contact(output)
            if args.email:
                output["_email_to"] = args.email
            out_path = RESULTS_DIR / f"{ticker}_analysis.json"
            try:
                out_path.write_text(json.dumps(output, indent=2))
                log(f"[Phase 3] Saved to {out_path}")
            except OSError as e:
                log(f"[Phase 3] WARN: failed to write {out_path}: {e}")
            log(f"{RESULT_PATH_MARKER}{out_path}")
            print(json.dumps(output, indent=2))
            return

        log(f"[Phase 2] Synthesizing verdict...")
        synthesis = await synthesize(session, ticker, context, perspectives, effective_model)
        apply_filings_gate(synthesis, gate)

        output = {
            "schema_version": SCHEMA_VERSION,
            "ticker": ticker,
            "context": context,
            "perspectives": perspectives,
            "synthesis": synthesis,
            "filings_data": filings_data,
        }
        output = redact_contact(output)
        if args.email:
            output["_email_to"] = args.email

        out_path = RESULTS_DIR / f"{ticker}_analysis.json"
        try:
            out_path.write_text(json.dumps(output, indent=2))
        except OSError as e:
            log(f"[Phase 3] WARN: failed to write {out_path}: {e}")
        else:
            log(f"[Phase 3] Saved to {out_path}")
        log(f"{RESULT_PATH_MARKER}{out_path}")

        print(json.dumps(output, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
