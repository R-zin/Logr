"""``logr llm status`` and ``logr llm test`` (Phase 10.1): the AI provider's
settings and costs, and one tiny canned extraction to check the settings
work. ``test`` is the only command that calls the provider; it counts
against the monthly budget like any request. Neither prints the API key."""

from __future__ import annotations

import argparse
import json
import sys
import time
from typing import Any

from logr import accounts, extract, llmconfig, llmextract


def _config() -> llmconfig.LLMConfig | None:
    try:
        return llmconfig.load()
    except llmconfig.LLMConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(2) from None


def cmd_status(args: argparse.Namespace, ctx: Any) -> int:
    config = _config()
    s = llmextract.summary(ctx.store.db, config, accounts.utcnow(), days=args.days)
    if args.json:
        print(json.dumps(s, indent=2))
        return 0
    if config is None:
        print("Reading hackathons from text is off: set LOGR_LLM_PROVIDER, LOGR_LLM_MODEL and the rest "
              "(docs/DEPLOY.md).")
    else:
        st = s["settings"]
        print(f"Provider  {st['provider']} at {st['base_url']}")
        print(f"Model     {st['model']}" + (f" (fallback {st['fallback_model']})" if st["fallback_model"] else ""))
        print(f"JSON mode {st['json_mode']}; API key {st['api_key']}")
        print(f"Limits    {st['user_daily']} extractions per user a day; {st['max_input_tokens']} input tokens, "
              f"{st['max_output_tokens']} output tokens")
    m = s["month"]
    budget = f" of {m['budget_usd']:.2f}" if m["budget_usd"] is not None else ""
    state = " (PAUSED: the budget is reached)" if m["paused"] else ""
    print(f"This month {m['spent_usd']:.4f}{budget} USD{state}")
    for f in s["formats"]:
        print(f"Format    {f['model']} at {f['base_url']}: {f['json_mode']} (since {f['recorded_at']})")
    if s["days"]:
        print("Day         requests cached failed   tokens in/out        USD")
        for d in s["days"]:
            print(f"{d['day']}  {d['requests']:>8} {d['cached']:>6} {d['failed']:>6} "
                  f"{d['input_tokens']:>9}/{d['output_tokens']:<9} {d['cost_usd']:>9.4f}")
    return 0


def cmd_test(args: argparse.Namespace, ctx: Any) -> int:
    config = _config()
    if config is None:
        print("error: reading hackathons from text is off: set LOGR_LLM_* first", file=sys.stderr)
        return 2
    ex = extract.get_extractor(ctx.store.db, config)
    assert isinstance(ex, llmextract.LLMExtractor)
    started = time.monotonic()
    try:
        draft = ex.extract(llmextract.TEST_TEXT, source_url=None, user_tz="UTC", now=accounts.utcnow(),
                           purpose=llmextract.PURPOSE_TEST, user_id=None, cache=False)
    except (extract.ExtractorError, extract.ExtractorUnavailable) as exc:
        print(f"error: {exc} (details are in the log above)", file=sys.stderr)
        return 1
    finally:
        ex.close()
    seconds = time.monotonic() - started
    row = ctx.store.db.execute("SELECT model, json_mode, input_tokens, output_tokens, cost_usd FROM llm_usage"
                               " WHERE purpose=? AND outcome='ok' ORDER BY id DESC LIMIT 1",
                               (llmextract.PURPOSE_TEST,)).fetchone()
    v = draft.values
    print(f"OK in {seconds:.1f} s: {row[0] if row else config.model}, format {row[1] if row else '?'}, "
          f"{row[2] if row else 0} + {row[3] if row else 0} tokens, {row[4] if row else 0:.5f} USD")
    print(f"  title: {v.title}  link: {v.url}  team: {v.team_size_min}-{v.team_size_max}")
    print(f"  registration closes: {v.registration_closes_at.isoformat() if v.registration_closes_at else None} "
          "(expected 2027-03-14T18:00:00+00:00)")
    for w in draft.warnings:
        print(f"  warning: {w}")
    return 0


def add_commands(sub: Any) -> None:
    lm = sub.add_parser("llm", help="the AI provider that reads hackathons from text: status, test")
    lms = lm.add_subparsers(dest="llm_cmd", required=True)
    ls = lms.add_parser("status", help="settings (never the key), this month's cost, usage per day, formats")
    ls.add_argument("--days", type=int, default=14, help="days of usage to show (default 14)")
    ls.add_argument("--json", action="store_true")
    ls.set_defaults(fn=cmd_status)
    lt = lms.add_parser("test", help="send one tiny canned extraction to the provider (it costs a request)")
    lt.set_defaults(fn=cmd_test)
