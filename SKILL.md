---
name: investment-analyst
description: Multi-perspective investment analysis using parallel Zo agents. Spawn 7 analysts (Value, Growth, Macro, Technical, Risk, Sentiment, Options) to evaluate any ticker or asset from distinct angles.
metadata:
  author: yale.zo.computer
  version: 1.3.0
---
# Investment Analyst Skill

Run subagent analysis on any investment from seven perspectives:

**Thesis-driving (primary):**
- **Value Investor**: Margin of safety, intrinsic value, moat analysis
- **Growth Investor**: TAM, product-market fit, optionality
- **Macro Analyst**: Economic tailwinds, rate sensitivity, geopolitical risk

**Tactical (modulate sizing, timing, and structure):**
- **Technical Analyst**: Momentum, volume, support/resistance levels
- **Risk Manager**: Downside scenarios, liquidity, portfolio fit
- **Sentiment Analyst**: Social chatter, news flow, institutional positioning, analyst revisions, insider activity
- **Options Analyst**: IV regime, skew, P/C ratio, gamma positioning, and 3-5 concrete vanilla/spread strategies tied to the thesis

## Structure

```markdown
investment-analyst/
├── SKILL.md              # This file
├── analysts/
│   ├── Base/SKILL.md      # Shared analyst format/requirements
│   ├── value-analyst/SKILL.md     # Value investor persona + prompt
│   ├── growth-analyst/SKILL.md    # Growth investor persona + prompt
│   ├── macro-analyst/SKILL.md     # Macro strategist persona + prompt
│   ├── technical-analyst/SKILL.md # Technical analyst persona + prompt
│   ├── risk-analyst/SKILL.md      # Risk manager persona + prompt
│   ├── sentiment-analyst/SKILL.md # Market sentiment analyst persona + prompt
│   └── options-analyst/SKILL.md   # Options strategist persona + prompt
├── references/
│   └── config.md         # Model and config customization guide
└── scripts/
    └── analyze.py         # Main analysis runner (loads from analysts/)
```

Each callable analyst is defined as a separate skill-spec `file SKILL.md` file. To add/modify an analyst, edit the corresponding file in `file analysts/<skill-name>/SKILL.md` (for example, `file analysts/value-analyst/SKILL.md`).

## Configuration

**Default AI Model:** Claude Sonnet 4.6 (`claude-sonnet-4-6`)

This provides the best balance of analytical capability and cost for multi-perspective synthesis. To override:

```bash
python3 Skills/investment-analyst/scripts/analyze.py TICKER --model claude-opus-4-7  # For maximum quality
export ZO_MODEL=claude-opus-4-7  # Set globally for the session
```

For other settings, including provider-qualified `ZO_MODEL` overrides, see `file references/config.md`.

## Usage

**Full analysis (7 analysts + synthesis):**

```bash
python3 Skills/investment-analyst/scripts/analyze.py TSLA
python3 Skills/investment-analyst/scripts/analyze.py TSLA --email colleague@company.com
python3 Skills/investment-analyst/scripts/analyze.py TSLA --model claude-opus-4-7  # For highest quality
```

**Single perspective (faster, fewer tokens):**

```bash
python3 Skills/investment-analyst/scripts/analyze.py TSLA -p value
python3 Skills/investment-analyst/scripts/analyze.py TSLA -p growth --email someone@else.com
python3 Skills/investment-analyst/scripts/analyze.py TSLA -p sentiment
python3 Skills/investment-analyst/scripts/analyze.py TSLA -p options
```

Valid `-p` values: `value`, `growth`, `macro`, `technical`, `risk`, `sentiment`, `options`.

## Output

Returns consolidated analysis with each perspective's:

- Key strengths (3-5 bullets)
- Major concerns/red flags (3-5 bullets)
- Conviction level (High/Medium/Low)
- Suggested position sizing

## Pattern Notes

- Phase 1: Context gatherer runs first, then all 7 analysts run sequentially with 5s gaps (rate-limit safe; see `file AGENTS.md` for the trade-off)
- Phase 2: CIO synthesis combines all perspectives (1 API call, skipped with `-p`)
- Full run: 9 API calls total, \~7-11 minutes (sequential)
- Single perspective: 2 API calls (`-p` short-circuits to just context + one analyst)
- Shared context is placed in the `system` field with `cache_control: {type: "ephemeral"}` so repeated analyst calls can reuse the prompt prefix when the provider supports Anthropic-style prompt caching.
- Analyst prompts loaded dynamically from skill-spec folders like `file analysts/value-analyst/SKILL.md`
- Synthesis treats Value/Growth/Macro as thesis-driving and Technical/Risk/Sentiment/Options as tactical (modulating sizing, timing, hedging, and structure). The CIO picks 1-2 concrete options strategies from the Options analyst's menu to match the thesis — see `SYNTHESIS_PROMPT` in `file scripts/analyze.py`
- Results saved to `file Skills/analysis_results/<TICKER>_analysis.json` (override with `INVESTMENT_ANALYST_RESULTS_DIR`)
- Email routing: if `--email <address>` is passed, saved JSON includes `_email_to` field for custom delivery; otherwise automation uses the user's default email (yale.huang@gmail.com)
- Uses `ZO_CLIENT_IDENTITY_TOKEN` for API auth (auto-set in environment)
- Configuration can be customized via references/config.md
