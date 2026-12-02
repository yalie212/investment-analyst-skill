"""Deterministic coercion and validation of investment-analyst output.

/zo/ask does not enforce `output_format`, so the model sometimes returns the
synthesis (and context) in its own shape. Observed on PL (2026-12-01) and NEE
(2026-12-02): `summary` instead of `one_line_summary`, `conviction` instead of
`confidence`, a scenario list plus a top-level `killer`, sizing/entry/stop at
the top level instead of inside `action`, and catalysts as {date, event} lists.

analyze.py runs `coerce_synthesis` + `contract_errors` before saving, and
retries the synthesis call when required fields are still missing.
alpha-generator's mapper imports the same functions so older JSON files render
the same way. Pure stdlib, no side effects: safe to import from either skill.
"""

from __future__ import annotations

SCENARIO_NAMES = ("base", "bear", "bull", "killer")
CATALYST_KEYS = ("short_term", "medium_term", "long_term")
REQUIRED_KEYS = (
    "verdict", "confidence", "one_line_summary",
    "bull_case", "bear_case", "scenarios", "risks", "action",
)
ACTION_REQUIRED = ("entry", "time_horizon", "key_metric_to_watch")


def _first(d: dict, *keys):
    for k in keys:
        v = d.get(k)
        if v is not None and v != "":
            return v
    return None


def _num(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return v
    try:
        return float(str(v).replace("$", "").replace("%", "").replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def _money(v) -> str:
    n = _num(v)
    return f"${n:,.2f}" if n is not None else str(v)


def _text(v) -> str | None:
    """Flatten a str / list / dict value into one plain sentence-ish string."""
    if v is None:
        return None
    if isinstance(v, str):
        return v.strip() or None
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return _money(v)
    if isinstance(v, list):
        parts = [_text(x) for x in v]
        return "; ".join(p.rstrip(".;") for p in parts if p) or None
    if isinstance(v, dict):
        when = _first(v, "date", "when", "timing")
        what = _first(v, "event", "catalyst", "description", "detail", "text")
        if what is not None:
            return f"{when}: {_text(what)}" if when else _text(what)
        parts = [_text(x) for x in v.values()]
        return "; ".join(p for p in parts if p) or None
    return str(v)


def _scenario(item: dict) -> dict:
    thesis = _first(item, "thesis", "description", "rationale", "drivers",
                    "assumptions", "scenario")
    name = item.get("name")
    if thesis and name and str(name).strip().lower() not in SCENARIO_NAMES:
        thesis = f"{name}: {thesis}"
    elif not thesis and name:
        thesis = str(name)
    basis = item.get("basis")
    if thesis and basis and str(basis) not in str(thesis):
        thesis = f"{str(thesis).rstrip('.')}. {basis}"
    return {
        "probability_pct": _num(_first(item, "probability_pct", "prob_pct", "probability")),
        "price_target": _num(_first(item, "price_target", "target", "target_price")),
        "thesis": _text(thesis),
    }


def _coerce_scenarios(syn: dict, log: list) -> None:
    sc = syn.get("scenarios")
    if isinstance(sc, list):
        by_name = {}
        for item in sc:
            if isinstance(item, dict):
                name = str(item.get("name", "")).strip().lower().replace(" case", "")
                name = "killer" if "killer" in name else name
                if name in SCENARIO_NAMES:
                    by_name[name] = _scenario(item)
        syn["scenarios"] = by_name
        log.append("scenarios: list -> dict")
    elif isinstance(sc, dict):
        sc = syn["scenarios"] = dict(sc)
        for name, item in list(sc.items()):
            if isinstance(item, dict) and not item.get("thesis"):
                sc[name] = _scenario(item)
    else:
        syn["scenarios"] = {}
    for alias in ("killer", "thesis_killer"):
        k = syn.get(alias)
        if isinstance(k, dict) and "killer" not in syn["scenarios"]:
            syn["scenarios"]["killer"] = _scenario(k)
            log.append(f"{alias} -> scenarios.killer")


def _coerce_action(syn: dict, log: list) -> None:
    action = syn.get("action")
    if isinstance(action, dict) and action.get("entry"):
        return
    action = dict(action) if isinstance(action, dict) else {}
    if isinstance(syn.get("action"), str) and syn["action"].strip():
        action = {"entry": syn["action"].strip()}

    sizing = next((syn[k] for k in ("sizing", "position_sizing", "target_position_pct")
                   if isinstance(syn.get(k), dict)), {})
    size = _first(syn, "position_size_pct", "position_pct", "recommended_position_pct")
    if size is None:
        size = _first(sizing, "recommended_pct", "position_size_pct", "low")
    if size is not None and action.get("position_size_pct") is None:
        action["position_size_pct"] = _num(size) if _num(size) is not None else size

    entry = syn.get("entry") or syn.get("entry_exit") or syn.get("entry_guidance") or syn.get("action_plan")
    if entry is None and any(k in sizing for k in ("add_below", "zone_low", "entry_zone_low", "rationale")):
        entry = {**sizing, "note": sizing.get("rationale")}
    stop = syn.get("stop") or syn.get("stop_loss")
    if isinstance(entry, dict):
        bits = []
        lo = _first(entry, "zone_low", "entry_zone_low")
        hi = _first(entry, "zone_high", "entry_zone_high")
        if lo is not None and hi is not None:
            bits.append(f"Entry zone {_money(lo)}-{_money(hi)}")
        for k, label in (("add_below", "Add below"), ("deep_value_add_below", "Deep-value add below"),
                         ("aggressive_add_below", "Add aggressively below"), ("trim_above", "Trim above")):
            if entry.get(k) is not None:
                bits.append(f"{label} {_money(entry[k])}")
        prose = _first(entry, "strategy", "note", "plan")
        if prose:
            bits.append(str(prose))
        if not action.get("entry") and bits:
            action["entry"] = ". ".join(b.rstrip(".") for b in bits)
        if stop is None and entry.get("stop_loss") is not None:
            stop = {"level": entry["stop_loss"], "note": entry.get("stop_note")}
    elif isinstance(entry, (str, list)) and not action.get("entry"):
        action["entry"] = _text(entry)
    if not action.get("entry"):
        tb = syn.get("tactical_bias") or (sizing.get("scale_in_plan") if sizing else None)
        if tb:
            action["entry"] = str(tb)

    if stop is not None and not action.get("stop_loss"):
        if isinstance(stop, dict):
            level = _first(stop, "level", "price", "stop_loss")
            note = _first(stop, "note", "stop_note", "basis", "rationale")
            action["stop_loss"] = " ".join(
                x for x in (f"Close below {_money(level)}." if level is not None else None, note) if x)
        else:
            action["stop_loss"] = _text(stop)

    if not action.get("time_horizon"):
        th = _first(syn, "time_horizon", "horizon") or (sizing.get("time_horizon") if sizing else None)
        action["time_horizon"] = _text(th) or "12 months (scenario horizon)"
    if not action.get("key_metric_to_watch"):
        km = syn.get("key_metric_to_watch")
        if not km and isinstance(syn.get("catalysts"), dict):
            km = syn["catalysts"].get("short_term")
            if isinstance(km, list) and km:
                km = next((c for c in km if any(w in (_text(c) or "").lower()
                                                 for w in ("earnings", "print", "results", "guidance"))), km[0])
        if km:
            action["key_metric_to_watch"] = _text(km)

    if action:
        syn["action"] = action
        log.append("action rebuilt from top-level fields")


def coerce_synthesis(syn: dict) -> tuple[dict, list[str]]:
    """Map known alternate shapes onto SYNTHESIS_SCHEMA. Returns (synthesis, notes)."""
    if not isinstance(syn, dict):
        return syn, []
    syn = dict(syn)
    log: list[str] = []

    if not syn.get("confidence"):
        c = _first(syn, "conviction", "overall_conviction")
        if isinstance(c, str):
            syn["confidence"] = c.strip().title()
            log.append("conviction -> confidence")
    if not syn.get("one_line_summary"):
        s = _first(syn, "summary", "thesis_summary", "bottom_line", "thesis", "verdict_note", "verdict_detail")
        if isinstance(s, str):
            syn["one_line_summary"] = s.strip()
            log.append("summary -> one_line_summary")

    _coerce_scenarios(syn, log)
    _coerce_action(syn, log)

    cat = syn.get("catalysts")
    if isinstance(cat, dict):
        cat = syn["catalysts"] = dict(cat)
        for k in CATALYST_KEYS:
            if k in cat and not isinstance(cat[k], str):
                cat[k] = _text(cat[k]) or ""
                log.append(f"catalysts.{k} -> string")
    elif isinstance(cat, list):
        syn["catalysts"] = {"short_term": _text(cat) or "", "medium_term": "", "long_term": ""}
        log.append("catalysts list -> dict")

    overlay = syn.get("options_overlay")
    if isinstance(overlay, list):
        syn["options_overlay"] = [
            o if not isinstance(o, dict) or "strategy" in o else {
                "strategy": o.get("name", "Options overlay"),
                "structure": o.get("structure", ""),
                "when_to_use": o.get("when_to_use") or o.get("rationale", ""),
                "risk_warning": o.get("risk_warning", ""),
            }
            for o in overlay
        ]

    for k in ("bull_case", "bear_case"):
        if isinstance(syn.get(k), str):
            syn[k] = [syn[k]]
    return syn, log


def contract_errors(syn: dict) -> list[str]:
    """Required-field check against SYNTHESIS_SCHEMA (risks are checked separately)."""
    errs = []
    for k in REQUIRED_KEYS:
        if k == "risks":
            continue
        v = syn.get(k)
        if v in (None, "", [], {}):
            errs.append(f"`{k}` is missing.")
    for k in ("bull_case", "bear_case"):
        v = syn.get(k)
        if v and (not isinstance(v, list) or len(v) < 2):
            errs.append(f"`{k}` must be an array of 2-5 strings.")
    sc = syn.get("scenarios") if isinstance(syn.get("scenarios"), dict) else {}
    for name in SCENARIO_NAMES:
        s = sc.get(name)
        if not isinstance(s, dict):
            errs.append(f"`scenarios.{name}` is missing; scenarios is an object keyed base/bear/bull/killer.")
            continue
        for f in ("probability_pct", "price_target"):
            if _num(s.get(f)) is None:
                errs.append(f"`scenarios.{name}.{f}` must be a number.")
        if not s.get("thesis"):
            errs.append(f"`scenarios.{name}.thesis` is missing.")
    action = syn.get("action") if isinstance(syn.get("action"), dict) else {}
    for f in ACTION_REQUIRED:
        if syn.get("action") is not None and not action.get(f):
            errs.append(f"`action.{f}` is missing.")
    cat = syn.get("catalysts")
    if isinstance(cat, dict):
        cat = syn["catalysts"] = dict(cat)
        for k in CATALYST_KEYS:
            if not isinstance(cat.get(k), str) or not cat.get(k):
                errs.append(f"`catalysts.{k}` must be a non-empty string.")
    return errs


def coerce_context(ctx: dict) -> tuple[dict, list[str]]:
    """Flatten nested price/valuation objects onto the flat CONTEXT_SCHEMA keys."""
    if not isinstance(ctx, dict):
        return ctx, []
    ctx = dict(ctx)
    log = []
    for container in ("price", "price_data"):
        p = ctx.get(container)
        if not isinstance(p, dict):
            continue
        cur = _first(p, "current_price", "current", "price", "last_close", "close")
        for dst, keys in (
            ("ytd_return_pct", ("ytd_return_pct",)),
            ("week52_low", ("week52_low", "52_week_low", "fifty_two_week_low", "week_52_low")),
            ("week52_high", ("week52_high", "52_week_high", "fifty_two_week_high", "week_52_high")),
        ):
            if ctx.get(dst) is None and _first(p, *keys) is not None:
                ctx[dst] = _first(p, *keys)
        ctx[f"{container}_detail"] = p
        if container == "price" or ctx.get("price") is None:
            ctx["price"] = cur
        log.append(f"context.{container} flattened")
    if ctx.get("price") is None and ctx.get("current_price") is not None:
        ctx["price"] = ctx["current_price"]
    for container in ("valuation", "financials"):
        v = ctx.get(container)
        if isinstance(v, dict):
            for k in ("market_cap_usd", "pe_ttm", "eps_ttm", "dividend_yield_pct",
                      "revenue_ttm_usd", "net_income_ttm_usd"):
                if ctx.get(k) is None and v.get(k) is not None:
                    ctx[k] = v[k]
    return ctx, log
