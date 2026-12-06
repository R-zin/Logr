"""Evaluate the configured LLM extractor on the labelled samples (docs/PLAN.md §5,
"Choosing a model"; targets in §6).

    PYTHONPATH=src python scripts/eval_extractor.py [--samples tests/fixtures/eval] [--only ID] [--json]

It reads ``LOGR_LLM_*`` like the server (the provider, model, key and prices of
the candidate), sends every sample once (no cache, a throwaway database, no
user), and reports for each sample and overall:

- dates correct to the minute and timezone (the same instant and the same UTC
  offset as the label), target 95%;
- dates the text doesn't give that come back null, target 98%;
- title and link exactly right, target 95% each; and is_hackathon right;
- cost (USD, from the provider or the prices) and response time.

The run starts from an empty database, so LOGR_LLM_BUDGET_USD caps what it spends.

This costs money and sends the samples (all invented) to the provider: it is
never run in CI. Run it for 2 or 3 candidate models and compare.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from logr import extract, llmconfig
from logr.extract import DATES, Draft, Extraction, zone
from logr.store import Store

SAMPLES = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "eval"
TARGETS = {"dates_correct": 0.95, "absent_null": 0.98, "title_exact": 0.95, "url_exact": 0.95}


@dataclass
class Sample:
    id: str
    text: str
    labels: dict[str, Any]

    @property
    def now(self) -> datetime:
        return datetime.fromisoformat(self.labels["now"].replace("Z", "+00:00"))


@dataclass
class Score:
    id: str
    hackathon_ok: bool
    dates: int = 0
    dates_ok: int = 0
    absent: int = 0
    absent_ok: int = 0
    title_ok: bool | None = None  # None: the label has no title to check (not a hackathon)
    url_ok: bool | None = None
    cost_usd: float = 0.0
    seconds: float = 0.0
    error: str | None = None
    problems: list[str] = field(default_factory=list)


def load_samples(folder: Path = SAMPLES) -> list[Sample]:
    """samples.txt (blocks after ``### <id>`` lines) with labels.json."""
    labels = json.loads((folder / "labels.json").read_text())
    texts: dict[str, list[str]] = {}
    current: list[str] | None = None
    for line in (folder / "samples.txt").read_text().splitlines():
        if line.startswith("### "):
            current = texts.setdefault(line[4:].strip(), [])
        elif current is not None:
            current.append(line)
    out = []
    for sid, lines in texts.items():
        if sid not in labels["samples"]:
            raise ValueError(f"{sid} has no labels")
        out.append(Sample(sid, "\n".join(lines).strip() + "\n", labels["defaults"] | labels["samples"][sid]))
    missing = set(labels["samples"]) - set(texts)
    if missing:
        raise ValueError(f"labels without a sample: {sorted(missing)}")
    return out


def parse_label(value: str) -> tuple[datetime, str]:
    """'YYYY-MM-DD HH:MM Zone' -> (the aware datetime, the zone's name)."""
    day, clock, name = value.split(" ")
    where = zone(name)
    if where is None:
        raise ValueError(f"unknown zone in label {value!r}")
    return datetime.fromisoformat(f"{day}T{clock}").replace(tzinfo=where), name


def expected_dates(sample: Sample) -> dict[str, tuple[datetime, str] | None]:
    """Each Extraction date field -> its label, or None (the text doesn't give it)."""
    given = sample.labels.get("dates") or {}
    unknown = set(given) - set(DATES)
    if unknown:
        raise ValueError(f"{sample.id}: unknown date fields {sorted(unknown)}")
    return {f: (parse_label(given[f]) if f in given else None) for f in DATES}


def score(sample: Sample, draft: Draft) -> Score:
    lab = sample.labels
    s = Score(sample.id, hackathon_ok=draft.is_hackathon == lab["is_hackathon"])
    if not s.hackathon_ok:
        s.problems.append(f"is_hackathon {draft.is_hackathon}")
    for f, want in expected_dates(sample).items():
        got = getattr(draft.values, DATES[f])
        if want is None:
            s.absent += 1
            if got is None:
                s.absent_ok += 1
            else:
                s.problems.append(f"{f}: {got.isoformat()} given, the text has none")
            continue
        s.dates += 1
        at, name = want
        info = draft.fields.get(DATES[f])
        got_zone = zone(info.tz) if info and info.tz else None
        same_zone = got_zone is not None and got is not None and got.astimezone(got_zone).utcoffset() == at.utcoffset()
        if got is not None and got == at and same_zone:
            s.dates_ok += 1
        else:
            s.problems.append(f"{f}: {got.isoformat() if got else None} in {info.tz if info else None}, "
                              f"expected {at.isoformat()} ({name})")
    if lab["is_hackathon"]:
        s.title_ok = " ".join((draft.values.title or "").split()) == lab.get("title")
        s.url_ok = draft.values.url == lab.get("url")
        if not s.title_ok:
            s.problems.append(f"title {draft.values.title!r}")
        if not s.url_ok:
            s.problems.append(f"url {draft.values.url!r}")
    return s


def evaluate(extractor: extract.Extractor, samples: list[Sample], db: sqlite3.Connection) -> list[Score]:
    out = []
    for sample in samples:
        last = db.execute("SELECT COALESCE(MAX(id), 0) FROM llm_usage").fetchone()[0]
        started = time.monotonic()
        kw: dict[str, Any] = {"cache": False} if hasattr(extractor, "client") else {}
        try:
            draft = extractor.extract(sample.text, source_url=sample.labels.get("source_url"),
                                      user_tz=sample.labels["user_tz"], now=sample.now, purpose="eval",
                                      user_id=None, **kw)
        except (extract.ExtractorError, extract.ExtractorUnavailable) as exc:
            s = Score(sample.id, hackathon_ok=False, error=str(exc))
            exp = expected_dates(sample)
            s.dates = sum(v is not None for v in exp.values())
            s.absent = sum(v is None for v in exp.values())
            if sample.labels["is_hackathon"]:
                s.title_ok = s.url_ok = False
        else:
            s = score(sample, draft)
        s.seconds = round(time.monotonic() - started, 2)
        s.cost_usd = db.execute("SELECT COALESCE(SUM(cost_usd), 0) FROM llm_usage WHERE id > ?", (last,)).fetchone()[0]
        out.append(s)
    return out


def summarize(scores: list[Score]) -> dict[str, Any]:
    def rate(ok: int, n: int) -> float | None:
        return round(ok / n, 4) if n else None

    titles = [s.title_ok for s in scores if s.title_ok is not None]
    urls = [s.url_ok for s in scores if s.url_ok is not None]
    out: dict[str, Any] = {
        "samples": len(scores),
        "dates_correct": rate(sum(s.dates_ok for s in scores), sum(s.dates for s in scores)),
        "absent_null": rate(sum(s.absent_ok for s in scores), sum(s.absent for s in scores)),
        "title_exact": rate(sum(titles), len(titles)),
        "url_exact": rate(sum(urls), len(urls)),
        "is_hackathon": rate(sum(s.hackathon_ok for s in scores), len(scores)),
        "errors": sum(s.error is not None for s in scores),
        "cost_usd": round(sum(s.cost_usd for s in scores), 6),
        "seconds_mean": round(sum(s.seconds for s in scores) / len(scores), 2) if scores else None,
        "seconds_max": max((s.seconds for s in scores), default=None),
    }
    out["targets_met"] = {k: (out[k] is not None and out[k] >= v) for k, v in TARGETS.items()}
    return out


def oracle(sample: Sample) -> Extraction:
    """The answer a perfect model would give, from the labels: used to check
    the harness itself (its tests, or a fake provider), never as a score."""
    lab = sample.labels
    data: dict[str, Any] = {"is_hackathon": lab["is_hackathon"], "reason": "labelled"}
    if lab["is_hackathon"]:
        if lab.get("title"):
            data["title"] = {"value": lab["title"], "confidence": "high", "evidence": lab["title"]}
        if lab.get("url") and lab["url"] != lab.get("source_url"):
            data["url"] = {"value": lab["url"], "confidence": "high", "evidence": lab["url"]}
    for f, want in expected_dates(sample).items():
        if want is not None:
            at, name = want
            data[f] = {"local": at.strftime("%Y-%m-%d %H:%M"), "tz": name, "tz_source": "stated",
                       "confidence": "high", "evidence": None}
    return Extraction.model_validate(data)


def _print(scores: list[Score], total: dict[str, Any]) -> None:
    print(f"{'sample':32} {'dates':>7} {'absent':>7} title url  {'USD':>9} {'s':>6}  problems")
    for s in scores:
        mark = {True: "ok", False: "NO", None: "-"}
        problems = s.error or "; ".join(s.problems)
        print(f"{s.id:32} {s.dates_ok:>3}/{s.dates:<3} {s.absent_ok:>3}/{s.absent:<3} {mark[s.title_ok]:>5} "
              f"{mark[s.url_ok]:>3}  {s.cost_usd:>9.5f} {s.seconds:>6.2f}  {problems}")
    print()
    for k in ("dates_correct", "absent_null", "title_exact", "url_exact"):
        met = "meets" if total["targets_met"][k] else "BELOW"
        print(f"{k:14} {total[k]!s:>7}  ({met} the target {TARGETS[k]:.0%})")
    print(f"is_hackathon   {total['is_hackathon']!s:>7}")
    print(f"cost {total['cost_usd']:.4f} USD for {total['samples']} samples; mean {total['seconds_mean']} s, "
          f"slowest {total['seconds_max']} s; {total['errors']} failed")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--samples", type=Path, default=SAMPLES)
    ap.add_argument("--only", action="append", metavar="ID", help="only these samples (repeatable)")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    try:
        config = llmconfig.load()
    except llmconfig.LLMConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if config is None:
        print("error: set LOGR_LLM_* for the model to evaluate", file=sys.stderr)
        return 2
    samples = [s for s in load_samples(args.samples) if not args.only or s.id in args.only]
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(Path(tmp) / "eval.db")
        extractor = extract.get_extractor(store.db, config)
        scores = evaluate(extractor, samples, store.db)
        store.close()
    total = summarize(scores)
    if args.json:
        print(json.dumps({"model": config.model, "base_url": config.base_url, "summary": total,
                          "samples": [asdict(s) for s in scores]}, indent=2, ensure_ascii=False))
    else:
        print(f"{config.model} at {config.base_url}\n")
        _print(scores, total)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
