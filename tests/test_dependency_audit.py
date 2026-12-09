"""Tests for the dependency audit. No network and no subprocesses: the
pip/PyPI boundaries are replaced with fakes."""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), "src"))

from stock_hunter import dependency_audit as da


# ---- requirements parsing --------------------------------------------------

def test_parse_requirements_skips_comments_and_options():
    text = """
    # a comment
    yfinance>=0.2.36
    requests >= 2.31.0

    -r other.txt
    -e .
    --index-url https://example.invalid/simple
    numpy>=1.24.0  # inline comment
    """
    deps = {dep.name: dep for dep in da.parse_requirements_text(text, source="req.txt")}
    assert set(deps) == {"yfinance", "requests", "numpy"}
    assert deps["requests"].specifier == ">=2.31.0"
    assert deps["numpy"].minimum == "1.24.0"
    assert deps["yfinance"].source == "req.txt"


def test_parse_requirements_handles_extras_and_markers():
    text = "uvicorn[standard]>=0.30; python_version >= '3.10'\n"
    (dep,) = da.parse_requirements_text(text)
    assert dep.name == "uvicorn"
    assert dep.specifier == ">=0.30"
    assert dep.minimum == "0.30"


def test_parse_requirements_raises_on_garbage():
    with pytest.raises(ValueError):
        da.parse_requirements_text("this is not a requirement !!!")


def test_minimum_version_picks_lowest_lower_bound():
    from packaging.requirements import Requirement

    spec = Requirement("foo>=2.0,<3,>=2.1").specifier
    assert da.minimum_version(spec) == "2.0"


def test_minimum_version_none_without_lower_bound():
    from packaging.requirements import Requirement

    assert da.minimum_version(Requirement("foo<3").specifier) is None
    assert da.minimum_version(Requirement("foo").specifier) is None


def test_minimum_version_tolerates_wildcard():
    from packaging.requirements import Requirement

    assert da.minimum_version(Requirement("functions-framework==3.*").specifier) == "3.*"


# ---- audit normalization ---------------------------------------------------

def test_normalize_audit_maps_vulnerabilities():
    payload = [
        {
            "name": "Urllib3",
            "version": "2.2.1",
            "vulns": [
                {
                    "id": "GHSA-abc",
                    "aliases": ["CVE-2024-0001"],
                    "fix_versions": ["2.2.2"],
                    "description": "something bad",
                }
            ],
        }
    ]
    (pkg,) = da.normalize_audit(payload)
    assert pkg.name == "urllib3"
    assert pkg.version == "2.2.1"
    assert pkg.vulns[0].id == "GHSA-abc"
    assert pkg.vulns[0].aliases == ("CVE-2024-0001",)
    assert pkg.vulns[0].fix_versions == ("2.2.2",)


def test_normalize_audit_skips_nameless_entries():
    assert da.normalize_audit([{"version": "1.0"}]) == []


def test_normalize_audit_accepts_new_envelope():
    payload = {
        "dependencies": [
            {"name": "urllib3", "version": "2.0.0", "vulns": [{"id": "X"}]}
        ],
        "fixes": [],
    }
    (pkg,) = da.normalize_audit(payload)
    assert pkg.name == "urllib3"
    assert pkg.vulns[0].id == "X"


# ---- recommendation helpers ------------------------------------------------

def test_recommended_fix_picks_highest_fix():
    vulns = [
        da.Vulnerability(id="a", fix_versions=("2.0.1",)),
        da.Vulnerability(id="b", fix_versions=("2.0.3", "2.0.2")),
    ]
    assert da.recommended_fix(vulns) == "2.0.3"


def test_recommended_fix_returns_none_without_fix():
    assert da.recommended_fix([da.Vulnerability(id="a")]) is None


@pytest.mark.parametrize(
    "current,latest,expected",
    [
        ("1.0.0", "1.0.1", True),
        ("2.0.0", "2.0.0", False),
        ("2.1.0", "2.0.0", False),
        (None, "1.0.0", False),
        ("not-a-version", "1.0.0", False),
    ],
)
def test_is_outdated(current, latest, expected):
    assert da.is_outdated(current, latest) is expected


# ---- conflict checks -------------------------------------------------------

def test_requirements_with_pin_rewrites_declared_line(tmp_path):
    req = tmp_path / "requirements.txt"
    req.write_text(
        "# keep me\nurllib3==2.0.0  # old pin\nrequests>=2.31.0\n",
        encoding="utf-8",
    )
    text = da._requirements_with_pin(req, "urllib3", "2.8.0")
    assert "# keep me" in text
    assert "urllib3==2.8.0" in text
    assert "urllib3==2.0.0" not in text
    assert "requests>=2.31.0" in text


def test_requirements_with_pin_appends_transitive(tmp_path):
    req = tmp_path / "requirements.txt"
    req.write_text("requests>=2.31.0\n", encoding="utf-8")
    text = da._requirements_with_pin(req, "urllib3", "2.8.0")
    assert text.strip().endswith("urllib3==2.8.0")


def test_requirements_with_pin_preserves_extras_and_marker(tmp_path):
    req = tmp_path / "requirements.txt"
    req.write_text(
        "uvicorn[standard]>=0.30; python_version >= '3.10'\n", encoding="utf-8"
    )
    text = da._requirements_with_pin(req, "uvicorn", "0.40.0")
    assert "uvicorn[standard]==0.40.0" in text
    assert "python_version" in text
    assert ">=0.30" not in text


def test_conflict_check_reports_no_changes():
    baseline = {"a": "1.0", "b": "2.0", "c": "3.0"}
    candidate = {"a": "1.1", "b": "2.0", "c": "3.0"}
    result = da.check_upgrade_conflict(
        "requirements.txt",
        "a",
        "1.1",
        baseline=baseline,
        resolve=lambda *a, **k: (candidate, None),
    )
    assert result.status == "ok"


def test_conflict_check_reports_side_effects():
    baseline = {"a": "1.0", "b": "2.0"}
    candidate = {"a": "1.1", "b": "1.9", "d": "4.0"}
    result = da.check_upgrade_conflict(
        "requirements.txt",
        "a",
        "1.1",
        baseline=baseline,
        resolve=lambda *a, **k: (candidate, None),
    )
    assert result.status == "changes"
    assert "b 2.0→1.9" in result.detail
    assert "+d 4.0" in result.detail


def test_conflict_check_reports_resolution_failure():
    result = da.check_upgrade_conflict(
        "requirements.txt",
        "a",
        "9.9",
        baseline={"a": "1.0"},
        resolve=lambda *a, **k: (None, "ResolutionImpossible: boom"),
    )
    assert result.status == "conflict"
    assert "ResolutionImpossible" in result.detail


def test_conflict_check_flags_downgrade():
    result = da.check_upgrade_conflict(
        "requirements.txt",
        "a",
        "0.9",
        baseline={"a": "1.0"},
        resolve=lambda *a, **k: ({"a": "0.9"}, None),
    )
    assert result.status == "changes"
    assert "older" in result.detail


# ---- latest-version lookup -------------------------------------------------

class _FakeResponse:
    def __init__(self, payload):
        self._body = json.dumps(payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self._body


def test_fetch_latest_version_reads_info_version():
    opener = lambda request, timeout: _FakeResponse({"info": {"version": "9.9.9"}})
    assert da.fetch_latest_version("requests", opener=opener) == "9.9.9"


def test_fetch_latest_version_returns_none_on_error():
    def opener(request, timeout):
        raise OSError("no network")

    assert da.fetch_latest_version("requests", opener=opener) is None


# ---- report building -------------------------------------------------------

def _vulnerable_report():
    declared = [
        da.DeclaredDependency("a", ">=1.0", "1.0", "requirements.txt", "a>=1.0"),
        da.DeclaredDependency("b", ">=2.0", "2.0", "requirements.txt", "b>=2.0"),
    ]
    findings = [
        da.Finding(
            source="requirements.txt",
            package="a",
            current="1.0",
            target="1.1",
            kind="vulnerability",
            scope="direct",
            vulns=[da.Vulnerability(id="GHSA-1", aliases=("CVE-2024-1",), fix_versions=("1.1",))],
            conflict=da.ConflictResult("a", "1.1", "ok", "no other packages change"),
        )
    ]
    return da.SourceReport(
        path="requirements.txt",
        declared=declared,
        resolved={"a": "1.0", "b": "2.0"},
        latest={"a": "1.1", "b": "2.0"},
        findings=findings,
    )


def test_has_findings_true_for_vulnerability():
    assert da.has_findings([_vulnerable_report()]) is True


def test_has_findings_false_for_transitive_outdated():
    report = da.SourceReport(
        path="requirements.txt",
        declared=[da.DeclaredDependency("a", ">=1.0", "1.0", "req", "a>=1.0")],
        resolved={"a": "1.0", "t": "1.0"},
        latest={"a": "1.0", "t": "2.0"},
        findings=[
            da.Finding(
                source="requirements.txt",
                package="t",
                current="1.0",
                target="2.0",
                kind="outdated",
                scope="transitive",
            )
        ],
    )
    assert da.has_findings([report]) is False


def test_render_markdown_contains_tables_and_findings():
    markdown = da.render_markdown(
        [_vulnerable_report()], generated_at="2026-12-09 06:23 UTC", commit="abc1234"
    )
    assert "# 🔍 Weekly Python dependency audit" in markdown
    assert "GHSA-1" in markdown
    assert "CVE-2024-1" in markdown
    assert "✅ no conflicts" in markdown
    assert "abc1234" in markdown
    assert "| Package | Declared | Installed | Latest | Status |" in markdown


def test_render_markdown_clean_report_says_so():
    report = da.SourceReport(
        path="requirements.txt",
        declared=[da.DeclaredDependency("a", ">=1.0", "1.0", "req", "a>=1.0")],
        resolved={"a": "1.0"},
        latest={"a": "1.0"},
        findings=[],
    )
    markdown = da.render_markdown([report], generated_at="now")
    assert "✅ No actionable findings" in markdown
    assert "_No known vulnerabilities._" in markdown


def test_report_to_dict_is_json_serializable_and_flags_findings():
    payload = da.report_to_dict([_vulnerable_report()], generated_at="now")
    json.dumps(payload)  # must not raise
    assert payload["has_findings"] is True
    assert payload["sources"][0]["findings"][0]["package"] == "a"
