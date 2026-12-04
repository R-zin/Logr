"""Fail the CI security scan on a high-risk ZAP finding.

    python scripts/zap_check.py zap/report.json .zap/rules.tsv

zap-baseline.py treats every rule as a warning unless the rules file marks it
FAIL, and a list of every high-risk rule would go stale as ZAP adds rules. So
the scan runs with -I (warnings don't fail it) and this reads its JSON report
instead: any alert with riskcode 3 (High) fails, unless the rules file marks
that rule IGNORE (each with a comment saying why). A report that scanned no
site fails too: ZAP that couldn't reach the server isn't a pass.
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any

HIGH = 3
RISKS = {0: "informational", 1: "low", 2: "medium", 3: "high"}


def ignored(rules_text: str) -> set[str]:
    """Rule ids the rules file marks IGNORE (tab-separated: id, action, name)."""
    out: set[str] = set()
    for line in rules_text.splitlines():
        if line.startswith("#") or not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) >= 2 and parts[1].strip() == "IGNORE":
            out.add(parts[0].strip())
    return out


def _risk(alert: dict[str, Any]) -> int:
    try:
        return int(alert.get("riskcode", 0))
    except (TypeError, ValueError):
        return HIGH  # an alert we can't read counts as the worst


def main(argv: list[str]) -> int:
    report = json.loads(Path(argv[1]).read_text(encoding="utf-8"))
    skip = ignored(Path(argv[2]).read_text(encoding="utf-8")) if len(argv) > 2 else set()
    sites = report.get("site") or []
    if not sites:
        print("ZAP: nothing was scanned (no site in the report); is the server up?")
        return 1
    seen: Counter[str] = Counter()
    high: list[str] = []
    for site in sites:
        for alert in site.get("alerts") or []:
            risk, rule = _risk(alert), str(alert.get("pluginid", "?"))
            seen[RISKS.get(risk, "high")] += 1
            if risk >= HIGH and rule not in skip:
                name = alert.get("name") or alert.get("alert") or "?"
                high.append(f"{rule} {name}: {alert.get('count', '?')} instance(s) on {site.get('@name', '?')}")
    print("ZAP alerts by risk: " + (", ".join(f"{n} {k}" for k, n in sorted(seen.items())) or "none"))
    for line in high:
        print("HIGH " + line)
    if high:
        print("Fix these, or mark a false positive IGNORE in .zap/rules.tsv with a comment saying why.")
    return 1 if high else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
