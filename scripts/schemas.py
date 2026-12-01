"""
JSON schemas for investment-analyst structured outputs (v3).

v3 (2026-12-01): synthesis.risks carries numeric probability_pct, impact_pct
(downside to equity value) and impact_basis. analyze.py validates them and
derives the probability/impact/severity buckets and expected_loss_pct, so v2
consumers that read the bucket fields keep working.

v3 + filings (2026-12-01, additive, no version bump): a Filings analyst runs
between context and the other analysts. Its digest is injected as
context.filings (not part of CONTEXT_SCHEMA, the context model never emits
it), its perspective lands in perspectives["Filings"] (FILINGS_SCHEMA), the
deterministic EDGAR pull is saved at top-level `filings_data`, and the gate
result at synthesis.filings_gate. Files without these keys stay valid.

Design principles:
- Context is a machine-parseable object, not prose. Every headline number the
  analysts and the mapper need lives at a stable key. If a field is unknown,
  the value is null (not omitted, not "N/M", not a string).
- Each analyst returns a common shape: conviction, key_metrics{}, strengths[],
  concerns[], bottom_line. Role-specific data (Value's fair-value, Options'
  strategies, Risk's hedges) goes under key_metrics or in an analyst-specific
  optional field.
- Synthesis returns explicit scenarios (base/bear/bull/killer) with probability
  and price target, an explicit risk matrix, and a structured action block.
  The mapper reads these directly — no regex.

Bumping SCHEMA_VERSION invalidates the alpha-generator mapper's v2 fast-path.
Coordinate the bump with Skills/alpha-generator/scripts/analysis_mapper.py.
"""

SCHEMA_VERSION = 3

CONTEXT_SCHEMA = {
    "type": "object",
    "properties": {
        "as_of": {
            "type": "string",
            "description": "YYYY-MM-DD date the quote and financials are current as of.",
        },
        "company_name": {
            "type": "string",
            "description": "Full legal/common name of the company this ticker actually resolved "
                           "to after a web search (e.g. 'Almonty Industries Inc.', not a guess "
                           "from memory). Tickers can be ambiguous, reused across exchanges, or "
                           "confusable with similarly-spelled tickers — verify, don't assume.",
        },
        "exchange": {
            "type": "string",
            "description": "Primary listing exchange confirmed via the same search, e.g. NASDAQ, NYSE, HKEX, SSE.",
        },
        "price": {
            "type": "number",
            "description": "Last close in USD (or CNY for A-shares). Omit this field entirely if unknown.",
        },
        "currency": {
            "type": "string",
            "description": "3-letter currency code, e.g. USD, HKD, CNY.",
        },
        "ytd_return_pct": {
            "type": "number",
            "description": "Year-to-date total return in percent. Negative for losses. Omit if unknown.",
        },
        "pe_ttm": {
            "type": "number",
            "description": "Trailing 12-month P/E. Omit if net losses (N/M) or unknown.",
        },
        "market_cap_usd": {
            "type": "number",
            "description": "Market cap in raw USD (e.g. 365600000 for $365.6M). Omit if unknown.",
        },
        "week52_low": {"type": "number", "description": "Omit if unknown."},
        "week52_high": {"type": "number", "description": "Omit if unknown."},
        "eps_ttm": {"type": "number", "description": "Omit if unknown."},
        "revenue_ttm_usd": {"type": "number", "description": "Omit if unknown."},
        "net_income_ttm_usd": {"type": "number", "description": "Omit if unknown."},
        "beta_5y": {"type": "number", "description": "Omit if unknown."},
        "avg_daily_volume": {"type": "number", "description": "Omit if unknown."},
        "dividend_yield_pct": {"type": "number", "description": "Omit if unknown."},
        "recent_events": {
            "type": "array",
            "description": "Material catalysts / news items in the last ~90 days.",
            "items": {
                "type": "object",
                "properties": {
                    "date": {"type": "string"},
                    "headline": {"type": "string"},
                    "url": {"type": "string"},
                },
                "required": ["date", "headline"],
            },
        },
        "analyst_consensus": {
            "type": "object",
            "description": "Sell-side consensus, if available. Omit any field, or the whole object, if unavailable.",
            "properties": {
                "avg_price_target": {"type": "number"},
                "high_price_target": {"type": "number"},
                "low_price_target": {"type": "number"},
                "rating": {
                    "type": "string",
                    "description": "e.g. Strong Buy, Buy, Hold, Sell. Omit if unavailable.",
                },
                "num_analysts": {"type": "number", "description": "Omit if unavailable."},
            },
            "required": [],
        },
        "shared_research": {
            "type": "object",
            "description": "Research prefetched ONCE and reused by every analyst so "
                           "they don't each re-search the same ground. Populate from the web.",
            "properties": {
                "news_summary": {
                    "type": "string",
                    "description": "2-4 sentence synthesis of the last ~90 days of news flow "
                                   "and what drove the stock.",
                },
                "analyst_activity": {
                    "type": "string",
                    "description": "Recent sell-side rating / price-target revisions and notable "
                                   "calls. Omit if none found.",
                },
                "industry_context": {
                    "type": "string",
                    "description": "Sector backdrop, competitive position, and key peers relevant "
                                   "to the thesis. Omit if not applicable.",
                },
                "bull_points": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Bull arguments as they appear in published coverage — not your "
                                   "own opinion. Each item is one specific point.",
                },
                "bear_points": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Bear arguments as they appear in published coverage — not your "
                                   "own opinion. Each item is one specific point.",
                },
            },
            "required": [],
        },
        "sources": {
            "type": "array",
            "description": "Citations for the numbers above.",
            "items": {
                "type": "object",
                "properties": {
                    "label": {"type": "string"},
                    "url": {"type": "string"},
                },
                "required": ["url"],
            },
        },
        "narrative": {
            "type": "string",
            "description": "One short paragraph (~4-6 sentences) summarizing the "
                           "asset's current state in plain English. This is what "
                           "downstream analysts read to orient themselves.",
        },
    },
    "required": ["as_of", "company_name", "exchange", "narrative", "sources"],
}


# Common analyst output shape. Role-specific data goes under key_metrics.
ANALYST_SCHEMA = {
    "type": "object",
    "properties": {
        "conviction": {
            "type": "string",
            "enum": ["High", "Medium", "Low"],
            "description": "Overall confidence in your take on this asset.",
        },
        "stance": {
            "type": "string",
            "enum": ["Bullish", "Neutral", "Bearish"],
            "description": "Direction of your view on the asset from your role's angle. "
                           "Conviction says how sure you are; stance says which way.",
        },
        "position_pct": {
            "type": "number",
            "description": "Recommended position size as % of portfolio (0-100). "
                           "Omit this field entirely if your role doesn't set sizing.",
        },
        "key_metrics": {
            "type": "object",
            "properties": {},
            "additionalProperties": True,
            "required": [],
            "description": "Role-specific quantitative fields. Examples: Value -> "
                           "{fair_value, margin_of_safety_pct}; Technical -> "
                           "{trend, rsi14, entry_zone}; Sentiment -> {sentiment_read, "
                           "positioning, short_interest_pct}; Options -> {iv_rank, "
                           "options_sentiment}; Risk -> {risk_rating}. "
                           "Include the numbers your role would defend to a CIO.",
        },
        "strengths": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 2,
            "maxItems": 5,
            "description": "Positive factors. Each item ~1-2 sentences with a "
                           "specific data point (%, price, ratio, date).",
        },
        "concerns": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 2,
            "maxItems": 5,
            "description": "Negative factors. Each item ~1-2 sentences with a "
                           "specific data point (%, price, ratio, date).",
        },
        "bottom_line": {
            "type": "string",
            "description": "One-sentence conclusion.",
        },
        "options_strategies": {
            "type": "array",
            "description": "Options analyst only. 3-5 concrete vanilla or spread "
                           "strategies. Skip for non-options analysts.",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "structure": {
                        "type": "string",
                        "description": "Strikes, expiry, direction (e.g. 'Sell Jul-17 $3 put / buy Jul-17 $2.50 put').",
                    },
                    "premium": {
                        "type": "string",
                        "description": "Approximate credit received or debit paid, "
                                       "e.g. '~$0.25 credit'.",
                    },
                    "max_gain": {
                        "type": "string",
                        "description": "Per-contract max gain in dollars, or 'Unlimited' / 'Capped at strike - basis + premium'.",
                    },
                    "max_loss": {
                        "type": "string",
                        "description": "Per-contract max loss in dollars, or the floor for stock-plus-option structures.",
                    },
                    "breakeven": {
                        "type": "string",
                        "description": "Breakeven price(s) of the underlying at expiry.",
                    },
                    "quote_as_of": {
                        "type": "string",
                        "description": "Timestamp of the chain quote used, e.g. '2026-12-01 14:35 ET (delayed)'.",
                    },
                    "when_to_use": {"type": "string"},
                    "risk_warning": {
                        "type": "string",
                        "description": "Explicit risk caveat: leverage, assignment, IV crush, margin, liquidity. Never empty.",
                    },
                },
                "required": ["name", "structure", "premium", "max_gain", "max_loss",
                             "breakeven", "quote_as_of", "when_to_use", "risk_warning"],
            },
        },
        "hedging_ideas": {
            "type": "array",
            "description": "Risk analyst only. Specific instruments or structures.",
            "items": {"type": "string"},
        },
        "sources": {
            "type": "array",
            "description": "URLs backing your key data points.",
            "items": {"type": "string"},
        },
    },
    "required": ["conviction", "stance", "key_metrics", "strengths", "concerns", "bottom_line"],
}


# Inline scenario schema (used for base/bear/bull/killer).
_SCENARIO_SCHEMA = {
    "type": "object",
    "properties": {
        "probability_pct": {
            "type": "number",
            "description": "Probability in percent, 0-100.",
        },
        "price_target": {
            "type": "number",
            "description": "12-month price target in the asset's currency.",
        },
        "thesis": {
            "type": "string",
            "description": "One-sentence description of the scenario assumptions.",
        },
    },
    "required": ["probability_pct", "price_target", "thesis"],
}

SYNTHESIS_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {
            "type": "string",
            "enum": ["STRONG BUY", "BUY", "HOLD", "SELL", "STRONG SELL"],
        },
        "confidence": {
            "type": "string",
            "enum": ["High", "Medium", "Low"],
        },
        "one_line_summary": {"type": "string"},
        "bull_case": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 2,
            "maxItems": 5,
            "description": "Strongest bullish arguments across all analysts.",
        },
        "bear_case": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 2,
            "maxItems": 5,
            "description": "Strongest bearish arguments across all analysts.",
        },
        "scenarios": {
            "type": "object",
            "properties": {
                "base": _SCENARIO_SCHEMA,
                "bear": _SCENARIO_SCHEMA,
                "bull": _SCENARIO_SCHEMA,
                "killer": _SCENARIO_SCHEMA,
            },
            "required": ["base", "bear", "bull", "killer"],
            "description": "Probabilities should approximately sum to 100.",
        },
        "probability_weighted_target": {
            "type": "number",
            "description": "sum(prob_i * price_target_i) / 100. Omit this field entirely if any target is unknown.",
        },
        "conviction_distribution": {
            "type": "object",
            "description": "Count of analysts at each conviction level.",
            "properties": {
                "High": {"type": "number"},
                "Medium": {"type": "number"},
                "Low": {"type": "number"},
            },
            "required": ["High", "Medium", "Low"],
        },
        "stance_distribution": {
            "type": "object",
            "description": "Count of analysts at each stance. Read each analyst's `stance` field; do not infer it.",
            "properties": {
                "Bullish": {"type": "number"},
                "Neutral": {"type": "number"},
                "Bearish": {"type": "number"},
            },
            "required": ["Bullish", "Neutral", "Bearish"],
        },
        "disagreements": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Points where analysts materially disagreed. Empty array if consensus.",
        },
        "risks": {
            "type": "array",
            "minItems": 2,
            "maxItems": 5,
            "description": "Numeric risk matrix. Do NOT emit Low/Medium/High buckets or "
                           "expected loss; analyze.py derives those from the numbers.",
            "items": {
                "type": "object",
                "properties": {
                    "risk": {
                        "type": "string",
                        "description": "Short name of the risk, e.g. 'Equity dilution to fund 2027 capex'.",
                    },
                    "probability_pct": {
                        "type": "number",
                        "description": "Probability the risk materializes within the time horizon, 0-100.",
                    },
                    "impact_pct": {
                        "type": "number",
                        "description": "Estimated move in equity value if it materializes, as a NEGATIVE "
                                       "percent, e.g. -18 for an 18% drawdown. Range -100 to -1.",
                    },
                    "impact_basis": {
                        "type": "string",
                        "description": "The arithmetic behind impact_pct, with numbers: e.g. '~12% share "
                                       "issuance + 6% overhang discount' or '-$150M EBITDA x 12x EV/EBITDA "
                                       "= -$1.8B on $10B EV'. Never empty, never qualitative only.",
                    },
                },
                "required": ["risk", "probability_pct", "impact_pct", "impact_basis"],
            },
        },
        "action": {
            "type": "object",
            "properties": {
                "position_size_pct": {
                    "type": "number",
                    "description": "Recommended position size as % of portfolio (0-100). Omit if unknown.",
                },
                "entry": {"type": "string", "description": "Entry strategy in plain English."},
                "stop_loss": {"type": "string"},
                "time_horizon": {"type": "string", "description": "e.g. '6-12 months'."},
                "key_metric_to_watch": {
                    "type": "string",
                    "description": "The single most important upcoming catalyst or data point.",
                },
            },
            "required": ["entry", "time_horizon", "key_metric_to_watch"],
        },
        "options_overlay": {
            "type": "array",
            "description": "1-2 concrete options strategies picked from the Options "
                           "analyst's menu that match this thesis. Empty array if none.",
            "items": {
                "type": "object",
                "properties": {
                    "strategy": {"type": "string"},
                    "structure": {
                        "type": "string",
                        "description": "Strikes, expiry, premium, max loss and breakeven, carried from the Options analyst.",
                    },
                    "when_to_use": {"type": "string"},
                    "risk_warning": {
                        "type": "string",
                        "description": "Copied from the Options analyst. Never empty.",
                    },
                },
                "required": ["strategy", "structure", "when_to_use", "risk_warning"],
            },
        },
        "catalysts": {
            "type": "object",
            "properties": {
                "short_term": {"type": "string", "description": "0-3 months."},
                "medium_term": {"type": "string", "description": "3-12 months."},
                "long_term": {"type": "string", "description": "1+ years."},
            },
            "required": ["short_term", "medium_term", "long_term"],
        },
    },
    "required": [
        "verdict", "confidence", "one_line_summary",
        "bull_case", "bear_case", "scenarios", "risks", "action",
    ],
}


# Thresholds for the buckets analyze.py derives from the numeric risk fields.
# Probability matches alpha-generator's _pct_to_bucket so both sides agree.
RISK_PROBABILITY_BUCKETS = ((40, "High"), (20, "Medium"), (0, "Low"))
# Absolute impact_pct (drawdown to equity value).
RISK_IMPACT_BUCKETS = ((25, "High"), (10, "Medium"), (0, "Low"))
# Absolute expected_loss_pct = probability_pct * |impact_pct| / 100.
RISK_SEVERITY_BUCKETS = ((8, "High"), (3, "Medium"), (0, "Low"))


# --- Filings analyst (runs before the other analysts) ---
FILINGS_RED_FLAG_CATEGORIES = [
    "going_concern", "controls_material_weakness", "restatement_non_reliance",
    "auditor_change", "late_filing", "covenant_or_default", "dilution_financing",
    "off_balance_sheet", "accounting_policy_change", "revenue_quality",
    "related_party", "customer_concentration", "litigation_regulatory",
    "new_risk_factor", "governance_compensation", "other",
]
FILINGS_RED_FLAG_SEVERITIES = ["Critical", "High", "Medium", "Low"]

FILINGS_SCHEMA = {
    "type": "object",
    "properties": {
        **{k: ANALYST_SCHEMA["properties"][k] for k in (
            "conviction", "stance", "key_metrics", "strengths", "concerns",
            "bottom_line", "sources")},
        "filing_summary": {
            "type": "string",
            "description": "3-5 sentences the other analysts will read: what the latest "
                           "filings say that news coverage does not. Numbers, not adjectives.",
        },
        "red_flags": {
            "type": "array",
            "maxItems": 8,
            "description": "Issues found in the filings, worst first. Empty array if none. "
                           "Every item must cite the filing it came from.",
            "items": {
                "type": "object",
                "properties": {
                    "flag": {"type": "string", "description": "Short name of the issue."},
                    "category": {"type": "string", "enum": FILINGS_RED_FLAG_CATEGORIES},
                    "severity": {"type": "string", "enum": FILINGS_RED_FLAG_SEVERITIES},
                    "form": {"type": "string", "description": "e.g. 10-K, 10-Q, 8-K, S-3, DEF 14A."},
                    "filing_date": {"type": "string", "description": "YYYY-MM-DD."},
                    "url": {"type": "string", "description": "sec.gov URL of the filing."},
                    "detail": {
                        "type": "string",
                        "description": "What the filing says, with the figure or quoted phrase, "
                                       "and why it matters to equity value.",
                    },
                },
                "required": ["flag", "category", "severity", "form", "filing_date", "url", "detail"],
            },
        },
        "upcoming_filing_catalysts": {
            "type": "array",
            "description": "Dated events disclosed in filings: lockup expiries, convert "
                           "maturities or conversion windows, debt maturities, covenant tests, "
                           "10-Q/10-K due dates, shareholder votes, litigation dates.",
            "items": {
                "type": "object",
                "properties": {
                    "date": {"type": "string", "description": "YYYY-MM-DD or YYYY-MM."},
                    "event": {"type": "string"},
                    "url": {"type": "string"},
                },
                "required": ["date", "event"],
            },
        },
    },
    "required": ["conviction", "stance", "key_metrics", "strengths", "concerns",
                 "bottom_line", "filing_summary", "red_flags"],
}

# Gate applied in code after synthesis. "block" comes only from facts the code
# verified in EDGAR (8-K items 1.03/4.02/3.01, late-filing notices, going-concern
# doubt stated without hedging). "caution" also comes from those sources or from
# a validated Critical red flag from the Filings analyst. The model alone can
# never trigger "block".
FILINGS_GATE_POSITION_CAP_PCT = {"block": 1.0, "caution": 3.0}
FILINGS_GATE_VERDICT_CAP = {"block": "HOLD", "caution": "BUY"}
VERDICT_ORDER = ["STRONG SELL", "SELL", "HOLD", "BUY", "STRONG BUY"]
