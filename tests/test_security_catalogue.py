from __future__ import annotations

import re
import sys
from pathlib import Path
from types import SimpleNamespace

import yaml

from cerebro import config
from cerebro.__main__ import main
from cerebro.process import prerank, weekly
from cerebro.sink import roundup, security

EXPECTED_GROUPS = [
    "threat-intelligence",
    "blue-team",
    "red-team",
    "ai-security",
    "reverse-engineering",
    "safeguards",
]


def test_security_catalogue_has_exact_counts_groups_and_safety_rules() -> None:
    cat = security.load_catalogue()
    groups = [g["key"] for g in cat["groups"]]
    assert groups == EXPECTED_GROUPS

    items = cat["items"]
    assert len(items) == 62
    assert len(cat["cross_references"]) == 3

    for it in items:
        assert it["group"] in EXPECTED_GROUPS
        assert it["source_ref"].startswith("005xz:")
        if it["status"] == "unlinked":
            assert it["url"] is None
        else:
            assert isinstance(it["url"], str) and it["url"].startswith("https://")

    unlinked = sorted(it["title"] for it in items if it["status"] == "unlinked")
    assert unlinked == [
        "AgentKeys",
        "Agentic offensive framework watchlist",
        "Clawsec",
        "Keychains.dev",
        "Oktsec",
    ]

    gmail_ref = next(it for it in items if it["title"] == "gmail-account-creator")
    assert gmail_ref["status"] == "abuse-pattern-ref"
    assert "do not run" in gmail_ref["caveats"].lower()

    raw_text = Path("config/security_catalogue.yaml").read_text(encoding="utf-8")
    assert "\u2014" not in raw_text, "no em-dashes allowed"
    for forbidden in ("royal mail", "royalmail", "p-bt", "digital and dotcom"):
        assert not re.search(forbidden, raw_text, re.I), f"work-specific term leaked: {forbidden}"


def test_render_is_deterministic_and_matches_docs_security_cyber() -> None:
    cat = security.load_catalogue()
    a = security.render(cat)
    b = security.render(cat)
    assert a == b
    assert "\u2014" not in a
    for heading in (
        "## Threat intelligence (12)",
        "## Blue team (5)",
        "## Red team (10)",
        "## AI security (11)",
        "## Reverse engineering (14)",
        "## Safeguards (10)",
        "## Cross-references (3)",
        "## Live feed status",
    ):
        assert heading in a
    assert "[abuse-pattern reference only: do not run]" in a
    assert "*(unlinked)* `[name-only]`" in a

    docs_path = Path("docs/security-cyber.md")
    assert docs_path.is_file(), "docs/security-cyber.md must be committed"
    assert docs_path.read_text(encoding="utf-8") == a


def test_write_honours_dry_run_and_write_modes(tmp_path: Path) -> None:
    dry = security.write(SimpleNamespace(vault_path=tmp_path, dry_run=True))
    assert dry["path"] == str(tmp_path / "_scratch" / "Security" / "index.md")
    assert dry["dry_run"] is True
    assert Path(dry["path"]).is_file()

    real = security.write(SimpleNamespace(vault_path=tmp_path, dry_run=False))
    assert real["path"] == str(tmp_path / "Security" / "index.md")
    assert real["dry_run"] is False
    assert Path(real["path"]).is_file()


def test_security_catalogue_cli_writes_explicit_out(monkeypatch, tmp_path: Path, capsys) -> None:
    settings = SimpleNamespace(vault_path=tmp_path, dry_run=True)
    monkeypatch.setattr(config, "load", lambda **kw: settings)
    import cerebro.__main__ as main_mod
    monkeypatch.setattr(main_mod, "load", lambda **kw: settings, raising=False)

    out_file = tmp_path / "out" / "security.md"
    old = sys.argv
    sys.argv = ["cerebro", "security-catalogue", "--out", str(out_file)]
    try:
        main()
    finally:
        sys.argv = old

    assert out_file.is_file()
    assert "# Security & Cyber" in out_file.read_text(encoding="utf-8")
    assert str(out_file) in capsys.readouterr().out


def test_interest_matrix_weekly_and_roundup_include_security_cyber() -> None:
    matrix = yaml.safe_load(Path("config/interest-matrix.yaml").read_text(encoding="utf-8"))
    cats = {c["key"]: c for c in matrix["categories"]}
    assert "security-cyber" in cats
    assert "security" in cats["security-cyber"]["tags"]
    assert "security-cyber" in weekly.CATEGORY_ORDER
    assert roundup.CATEGORY_LABELS["security-cyber"] == "Security & Cyber"

    terms = prerank._matrix_terms(matrix)
    assert {"security", "ransomware", "safeguards", "pentesting"} <= terms
