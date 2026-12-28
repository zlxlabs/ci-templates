"""Caller contract for this repo's gate.yml (ci-templates#93)."""
import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "gate.yml"


def _workflow():
    return yaml.safe_load(WORKFLOW.read_text())


def _jobs():
    return _workflow()["jobs"]


def _pull_request_trigger():
    data = _workflow()
    event = data["on"] if "on" in data else data[True]
    return event["pull_request"]


def test_gate_uses_gate_v2_at_main():
    assert _jobs()["gate"]["uses"] == (
        "zlxlabs/gate/.github/workflows/gate-v2.yml@main"
    )


def test_gate_tier_is_internal():
    assert _jobs()["gate"]["with"]["tier"] == "internal"


def test_gate_tier_matches_agents_risk_tier():
    agents = (REPO_ROOT / "AGENTS.md").read_text()
    risk_tiers = re.findall(r"^risk-tier:\s*(.*?)\s*$", agents, re.MULTILINE)
    assert len(risk_tiers) == 1
    assert _jobs()["gate"]["with"]["tier"] == risk_tiers[0]


def test_gate_has_no_tested_evidence_job():
    assert "tested-evidence" not in _jobs()


def test_gate_pull_request_has_no_paths_ignore():
    # Re-adding paths-ignore skips the whole gate run on doc-only PRs.
    assert "paths-ignore" not in _pull_request_trigger()


def test_gate_review_exempt_paths_is_docs_only():
    # A wildcard such as **.md voids the whole declaration (still review).
    assert _jobs()["gate"]["with"]["review_exempt_paths"] == "docs/**\n"
