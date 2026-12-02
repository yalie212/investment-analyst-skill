# Configuration

## AI Model

The skill uses `ZO_MODEL` env var. The current code default is `claude-sonnet-4-6`.

To force a specific provider/model route for all runs, set the env var explicitly:

```bash
export ZO_MODEL=your-preferred-model
```

One-off override via CLI:

```bash
python3 Skills/investment-analyst/scripts/analyze.py TSLA --model claude-opus-4-7
```

Notes:

- `claude-sonnet-4-6` only works if Zo can route that model to a funded provider.
- If you want to force your own provider path, set `ZO_MODEL` to the exact provider-qualified model string you use in Zo.
- The script does not resolve provider preference itself; it just forwards `model_name` to `/zo/ask`.

## Prompt Caching

Analyst and synthesis calls now split the shared context into the `system` field with:

```json
{"cache_control": {"type": "ephemeral"}}
```

This is only effective when the provider behind `/zo/ask` supports Anthropic-style prompt caching and the shared `system` text is byte-identical across repeated calls.

## Other Config

| Env Var | Default | Description |
| --- | --- | --- |
| `ZO_CLIENT_IDENTITY_TOKEN` | (required) | Auth token, auto-set by Zo |
| `INVESTMENT_ANALYST_RESULTS_DIR` | `Skills/analysis_results/` | Where JSON reports are saved (preferred name) |
| `ANALYSIS_RESULTS_DIR` | `Skills/analysis_results/` | Legacy alias, honored if `INVESTMENT_ANALYST_RESULTS_DIR` unset |
| `SEC_EDGAR_CONTACT` | placeholder `admin@example.com` | Contact address SEC requires in the EDGAR User-Agent. Set it as a Zo secret; never commit it. Only sent in request headers; redacted from output. |
