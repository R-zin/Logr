"""scripts/zap_check.py: the CI step that fails the ZAP baseline job on a
high-risk finding the rules file doesn't ignore."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("zap_check", ROOT / "scripts" / "zap_check.py")
assert spec and spec.loader
zap_check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(zap_check)

RULES = "# why each is ignored\n10202\tIGNORE\t(Absence of Anti-CSRF Tokens)\n90004\tWARN\t(Spectre)\n"


def report(*alerts: tuple[str, str]) -> dict:
    """A ZAP JSON report with (pluginid, riskcode) alerts on one site."""
    return {"@programName": "ZAP", "site": [{"@name": "http://127.0.0.1:8000", "alerts": [
        {"pluginid": pid, "name": f"rule {pid}", "riskcode": risk, "riskdesc": "x", "count": "2",
         "instances": [{"uri": "http://127.0.0.1:8000/"}]} for pid, risk in alerts]}]}


def run(tmp_path, data: dict, rules: str = RULES) -> int:
    (tmp_path / "r.json").write_text(json.dumps(data))
    (tmp_path / "rules.tsv").write_text(rules)
    return zap_check.main(["zap_check.py", str(tmp_path / "r.json"), str(tmp_path / "rules.tsv")])


def test_a_high_risk_alert_fails(tmp_path, capsys):
    assert run(tmp_path, report(("10038", "2"), ("40012", "3"))) == 1
    out = capsys.readouterr().out
    assert "40012" in out and "rule 40012" in out and "10038" not in out.split("HIGH")[-1]


def test_medium_low_and_informational_pass(tmp_path):
    assert run(tmp_path, report(("10038", "2"), ("10096", "1"), ("10027", "0"))) == 0


def test_only_rules_marked_ignore_are_skipped(tmp_path):
    assert run(tmp_path, report(("10202", "3"))) == 0  # IGNORE in the rules file
    assert run(tmp_path, report(("90004", "3"))) == 1  # WARN there is not IGNORE


def test_a_report_with_nothing_scanned_fails(tmp_path, capsys):
    # ZAP that couldn't reach the server writes a report without sites: not a pass
    assert run(tmp_path, {"@programName": "ZAP", "site": []}) == 1
    assert "nothing was scanned" in capsys.readouterr().out


def test_the_repository_rules_file_parses_and_says_why(tmp_path):
    text = (ROOT / ".zap" / "rules.tsv").read_text()
    rules = [line for line in text.splitlines() if line.strip() and not line.startswith("#")]
    assert rules, "the rules file has no rules"
    for line in rules:  # zap-baseline.py needs three tab-separated fields
        rule_id, action, name = line.split("\t", 2)
        assert rule_id.isdigit() and action in {"IGNORE", "INFO", "WARN", "FAIL"} and name
    ignored = zap_check.ignored(text)
    for rule_id in ignored:  # every ignore has its reason in a comment above it
        before = text.split(f"\n{rule_id}\t", 1)[0].rstrip().splitlines()[-1]
        assert before.startswith("#"), f"rule {rule_id} is ignored without a comment saying why"
