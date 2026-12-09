"""Weekly Python dependency audit.

Scans one or more ``requirements*.txt`` files for:

* **known vulnerabilities** -- resolved with pip, then audited with
  ``pip-audit`` against the PyPI/OSV advisory databases;
* **outdated versions** -- the version pip would actually install for each
  declaration, compared to the latest release on PyPI;
* **upgrade conflicts** -- whether pinning a flagged package to its
  recommended version would force the rest of the requirement set to change
  or fail to resolve. This is done with pip's own resolver in ``--dry-run``
  mode, so the report reflects what ``pip install`` would really do.

The output is a Markdown report designed to be posted as a GitHub issue, plus
a machine-readable JSON payload and GitHub Actions outputs.

Run in CI::

    PYTHONPATH=src python -m stock_hunter.dependency_audit \
        --requirements requirements.txt \
        --output-dir dependency-audit \
        --github-output "$GITHUB_OUTPUT"

Run locally::

    PYTHONPATH=src python -m stock_hunter.dependency_audit

The command exits 0 even when findings exist -- the caller decides whether to
open an issue based on the ``has_findings`` output. Pass ``--fail-on-findings``
to exit 2 instead (handy for a pre-merge check).

A note on open version ranges: because this project declares dependencies as
``pkg>=x`` rather than exact pins, a clean install always resolves to the
newest compatible release, so "outdated" findings are rare by construction.
The scan therefore focuses on vulnerabilities (including transitive
dependencies, which are often capped by a parent package) and on how far the
declared floor lags latest.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

PYPI_JSON_URL = "https://pypi.org/pypi/{name}/json"
USER_AGENT = "stock-hunter-dependency-audit/1.0"
_LOWER_BOUND_OPERATORS = {">=", "==", "===", "~="}
_DEFAULT_REQUIREMENTS = ("requirements.txt",)


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DeclaredDependency:
    """A single line in a requirements file."""

    name: str
    specifier: str
    minimum: str | None
    source: str
    raw: str


@dataclass(frozen=True)
class Vulnerability:
    id: str
    aliases: tuple[str, ...] = ()
    fix_versions: tuple[str, ...] = ()
    description: str = ""


@dataclass
class AuditedPackage:
    name: str
    version: str
    vulns: list[Vulnerability] = field(default_factory=list)


@dataclass
class ConflictResult:
    package: str
    target: str
    status: str  # "ok" | "changes" | "conflict" | "skipped"
    detail: str


@dataclass
class Finding:
    source: str
    package: str
    current: str
    target: str | None
    kind: str  # "vulnerability" | "outdated"
    scope: str  # "direct" | "transitive"
    vulns: list[Vulnerability] = field(default_factory=list)
    declared_minimum: str | None = None
    conflict: ConflictResult | None = None


@dataclass
class SourceReport:
    path: str
    declared: list[DeclaredDependency]
    resolved: dict[str, str]
    latest: dict[str, str | None]
    findings: list[Finding]


# ---------------------------------------------------------------------------
# Requirements parsing
# ---------------------------------------------------------------------------


def minimum_version(specifier: Iterable[Any]) -> str | None:
    """Return the lowest version an ``Iterable`` of Specifier objects allows.

    For a range like ``>=2.31.0,<3`` this returns ``2.31.0``. Returns ``None``
    when the declaration has no lower bound (e.g. a bare package name).
    """

    candidates: list[str] = []
    for spec in specifier:
        operator = getattr(spec, "operator", "")
        version = getattr(spec, "version", "")
        if operator in _LOWER_BOUND_OPERATORS and version:
            candidates.append(version)
    if not candidates:
        return None
    try:
        return str(min(candidates, key=Version))
    except InvalidVersion:
        # Wildcards such as ``==1.*`` are not valid Version objects; keep the
        # first candidate so the report still shows something useful.
        return candidates[0]


def parse_requirements_text(text: str, *, source: str = "<inline>") -> list[DeclaredDependency]:
    """Parse requirements-file text into :class:`DeclaredDependency` objects.

    Comments, blank lines, and option lines (``-r``, ``-e``, ``--extra-index``,
    etc.) are skipped. Callers that need transitive ``-r`` includes should pass
    each file explicitly.
    """

    dependencies: list[DeclaredDependency] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        # Drop trailing inline comments (only when preceded by whitespace, so
        # that URLs with ``#`` survive).
        line = re.split(r"\s+#", line, maxsplit=1)[0].strip()
        if not line or line.startswith("-"):
            continue
        try:
            requirement = Requirement(line)
        except InvalidRequirement as exc:
            raise ValueError(f"{source}: cannot parse requirement {raw_line!r}: {exc}") from exc
        dependencies.append(
            DeclaredDependency(
                name=canonicalize_name(requirement.name),
                specifier=str(requirement.specifier),
                minimum=minimum_version(requirement.specifier),
                source=source,
                raw=line,
            )
        )
    return dependencies


def parse_requirements_file(path: str | os.PathLike[str]) -> list[DeclaredDependency]:
    text = Path(path).read_text(encoding="utf-8")
    return parse_requirements_text(text, source=str(path))


# ---------------------------------------------------------------------------
# Resolution and auditing
# ---------------------------------------------------------------------------


def _tail(message: str, lines: int = 8) -> str:
    parts = [part for part in (message or "").strip().splitlines() if part.strip()]
    return " | ".join(parts[-lines:]) if parts else ""


def resolve_requirements(
    requirements_path: str | os.PathLike[str],
    *,
    pin: str | None = None,
    timeout: int = 900,
) -> tuple[dict[str, str] | None, str | None]:
    """Resolve a requirements file without installing anything.

    Returns ``(name -> version, None)`` on success or ``(None, error)`` when
    pip cannot resolve the set. ``pin`` adds one extra requirement, which is
    how upgrade-conflict checks are performed.
    """

    with tempfile.TemporaryDirectory() as tmpdir:
        report_path = Path(tmpdir) / "report.json"
        command = [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--dry-run",
            "--ignore-installed",
            "--quiet",
            "--report",
            str(report_path),
            "-r",
            str(requirements_path),
        ]
        if pin:
            command.append(pin)
        try:
            completed = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return None, "pip resolution timed out"

        if completed.returncode != 0:
            return None, _tail(completed.stderr or completed.stdout)

        try:
            payload = json.loads(report_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return None, f"could not read pip report: {exc}"

        resolved: dict[str, str] = {}
        for item in payload.get("install", []):
            metadata = item.get("metadata", {})
            name = metadata.get("name")
            version = metadata.get("version")
            if name and version:
                resolved[canonicalize_name(name)] = version
        return resolved, None


def normalize_audit(payload: Any) -> list[AuditedPackage]:
    """Normalize ``pip-audit --format json`` output.

    pip-audit <= 2.9 emitted a bare list of dependencies; newer releases wrap
    it in ``{"dependencies": [...], "fixes": [...]}``. Accept both.
    """

    if isinstance(payload, dict):
        payload = payload.get("dependencies", [])
    packages: list[AuditedPackage] = []
    for item in payload or []:
        if not isinstance(item, dict):
            continue
        name = canonicalize_name(str(item.get("name", "")))
        if not name:
            continue
        vulns = [
            Vulnerability(
                id=str(vuln.get("id", "")),
                aliases=tuple(str(alias) for alias in (vuln.get("aliases") or [])),
                fix_versions=tuple(str(fix) for fix in (vuln.get("fix_versions") or [])),
                description=str(vuln.get("description") or "").strip(),
            )
            for vuln in (item.get("vulns") or [])
        ]
        packages.append(
            AuditedPackage(name=name, version=str(item.get("version", "")), vulns=vulns)
        )
    return packages


def run_pip_audit(
    requirements_path: str | os.PathLike[str],
    *,
    timeout: int = 1800,
) -> list[AuditedPackage]:
    """Run pip-audit against an exact-pinned requirements file."""

    with tempfile.TemporaryDirectory() as tmpdir:
        output_path = Path(tmpdir) / "audit.json"
        command = [
            sys.executable,
            "-m",
            "pip_audit",
            "-r",
            str(requirements_path),
            "--format",
            "json",
            "--output",
            str(output_path),
        ]
        try:
            completed = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("pip-audit timed out") from exc

        # pip-audit exits 1 when it finds vulnerabilities but still writes the
        # report, so judge success by the file rather than the exit code.
        if not output_path.exists():
            raise RuntimeError(
                "pip-audit produced no report "
                f"(exit {completed.returncode}): {_tail(completed.stderr or completed.stdout)}"
            )
        payload = json.loads(output_path.read_text(encoding="utf-8") or "[]")

    return normalize_audit(payload)


def fetch_latest_version(
    name: str,
    *,
    timeout: int = 15,
    opener: Callable[..., Any] | None = None,
) -> str | None:
    """Return the latest stable version of ``name`` on PyPI, or ``None``."""

    opener = opener or urllib.request.urlopen
    url = PYPI_JSON_URL.format(name=urllib.parse.quote(canonicalize_name(name)))
    request = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"}
    )
    try:
        with opener(request, timeout=timeout) as response:
            payload = json.load(response)
    except Exception:
        return None
    version = (payload.get("info") or {}).get("version")
    return str(version) if version else None


# ---------------------------------------------------------------------------
# Analysis
# ---------------------------------------------------------------------------


def recommended_fix(vulns: Sequence[Vulnerability]) -> str | None:
    """Highest version that fixes every advisory that has a fix available."""

    fixes: list[Version] = []
    for vuln in vulns:
        for candidate in vuln.fix_versions:
            try:
                fixes.append(Version(candidate))
            except InvalidVersion:
                continue
    if not fixes:
        return None
    return str(max(fixes))


def is_outdated(current: str | None, latest: str | None) -> bool:
    if not current or not latest:
        return False
    try:
        return Version(current) < Version(latest)
    except InvalidVersion:
        return False


def _requirements_with_pin(
    requirements_path: str | os.PathLike[str], package: str, target: str
) -> str:
    """Return requirements text with ``package`` pinned to ``target``.

    Declared lines are *rewritten* (an upgrade means editing the pin, not
    adding a second contradictory one). Transitive packages that never appear
    in the file are appended as an explicit constraint.
    """

    text = Path(requirements_path).read_text(encoding="utf-8")
    output: list[str] = []
    replaced = False
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith("-"):
            output.append(line)
            continue
        candidate = re.split(r"\s+#", stripped, maxsplit=1)[0].strip()
        try:
            requirement = Requirement(candidate)
        except InvalidRequirement:
            output.append(line)
            continue
        if canonicalize_name(requirement.name) == package:
            extras = ""
            if requirement.extras:
                extras = "[" + ",".join(sorted(requirement.extras)) + "]"
            marker = f"; {requirement.marker}" if requirement.marker else ""
            output.append(f"{package}{extras}=={target}{marker}")
            replaced = True
        else:
            output.append(line)
    if not replaced:
        output.append(f"{package}=={target}")
    return "\n".join(output).rstrip("\n") + "\n"


def check_upgrade_conflict(
    requirements_path: str | os.PathLike[str],
    package: str,
    target: str,
    *,
    baseline: dict[str, str],
    resolve: Callable[..., tuple[dict[str, str] | None, str | None]] = resolve_requirements,
) -> ConflictResult:
    """Check whether upgrading ``package`` to ``target`` changes the set."""

    with tempfile.TemporaryDirectory() as tmpdir:
        rewritten = Path(tmpdir) / "requirements.txt"
        rewritten.write_text(
            _requirements_with_pin(requirements_path, package, target), encoding="utf-8"
        )
        candidate, error = resolve(rewritten)
    if candidate is None:
        return ConflictResult(
            package=package,
            target=target,
            status="conflict",
            detail=error or "pip could not resolve the upgrade",
        )

    changes: list[str] = []
    for name in sorted(set(baseline) | set(candidate)):
        if name == package:
            continue
        before = baseline.get(name)
        after = candidate.get(name)
        if before == after:
            continue
        if before is None:
            changes.append(f"+{name} {after}")
        elif after is None:
            changes.append(f"-{name} {before}")
        else:
            changes.append(f"{name} {before}→{after}")

    try:
        downgrade = Version(target) < Version(baseline.get(package, target))
    except InvalidVersion:
        downgrade = False

    if changes:
        prefix = "downgrade; " if downgrade else ""
        return ConflictResult(
            package=package,
            target=target,
            status="changes",
            detail=prefix + "; ".join(changes),
        )
    if downgrade:
        return ConflictResult(
            package=package,
            target=target,
            status="changes",
            detail="requested version is older than the currently resolved one",
        )
    return ConflictResult(
        package=package,
        target=target,
        status="ok",
        detail="no other packages change",
    )


def analyze_source(
    requirements_path: str | os.PathLike[str],
    *,
    display_path: str | None = None,
    check_conflicts: bool = True,
    latest_fetcher: Callable[[str], str | None] = fetch_latest_version,
    resolve: Callable[..., tuple[dict[str, str] | None, str | None]] = resolve_requirements,
    audit: Callable[[str | os.PathLike[str]], list[AuditedPackage]] = run_pip_audit,
    log: Callable[[str], None] = print,
) -> SourceReport:
    """Resolve, audit, and assess one requirements file."""

    path = Path(requirements_path)
    label = display_path or str(path)
    declared = parse_requirements_file(path)

    log(f"[{label}] resolving requirements with pip...")
    resolved, error = resolve(path)
    if resolved is None:
        raise RuntimeError(f"{label}: pip could not resolve requirements: {error}")

    # Audit exactly the resolved set by pinning it to a temporary file. This
    # avoids pip-audit re-resolving and drifting from the versions we report.
    log(f"[{label}] auditing {len(resolved)} resolved packages with pip-audit...")
    with tempfile.TemporaryDirectory() as tmpdir:
        pinned_path = Path(tmpdir) / "resolved.txt"
        pinned_path.write_text(
            "\n".join(f"{name}=={version}" for name, version in sorted(resolved.items())) + "\n",
            encoding="utf-8",
        )
        audited = audit(pinned_path)
    vulns_by_name = {pkg.name: pkg.vulns for pkg in audited if pkg.vulns}

    log(f"[{label}] looking up latest versions on PyPI...")
    latest: dict[str, str | None] = {}
    for name in sorted(resolved):
        latest[name] = latest_fetcher(name)

    declared_names = {dep.name for dep in declared}
    declared_minimums: dict[str, str | None] = {}
    for dep in declared:
        declared_minimums.setdefault(dep.name, dep.minimum)

    findings: list[Finding] = []
    for name in sorted(resolved):
        current = resolved[name]
        vulns = vulns_by_name.get(name, [])
        scope = "direct" if name in declared_names else "transitive"
        if vulns:
            findings.append(
                Finding(
                    source=label,
                    package=name,
                    current=current,
                    target=recommended_fix(vulns),
                    kind="vulnerability",
                    scope=scope,
                    vulns=vulns,
                    declared_minimum=declared_minimums.get(name),
                )
            )
        elif scope == "direct" and is_outdated(current, latest.get(name)):
            findings.append(
                Finding(
                    source=label,
                    package=name,
                    current=current,
                    target=latest.get(name),
                    kind="outdated",
                    scope=scope,
                    declared_minimum=declared_minimums.get(name),
                )
            )

    if check_conflicts:
        for finding in findings:
            if not finding.target:
                finding.conflict = ConflictResult(
                    package=finding.package,
                    target="",
                    status="skipped",
                    detail="no fixed version published yet",
                )
                continue
            if finding.target == finding.current:
                continue
            log(f"[{label}] checking upgrade conflict for {finding.package}=={finding.target}...")
            finding.conflict = check_upgrade_conflict(
                path,
                finding.package,
                finding.target,
                baseline=resolved,
                resolve=resolve,
            )

    return SourceReport(
        path=label,
        declared=declared,
        resolved=resolved,
        latest=latest,
        findings=findings,
    )


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------


def has_findings(reports: Sequence[SourceReport]) -> bool:
    """True when there is something worth opening an issue for.

    Vulnerabilities always count (direct or transitive). Outdated findings
    only count for direct dependencies -- an outdated transitive package is
    usually capped by a parent and is not independently actionable.
    """

    for report in reports:
        for finding in report.findings:
            if finding.kind == "vulnerability":
                return True
            if finding.kind == "outdated" and finding.scope == "direct":
                return True
    return False


def _escape_cell(value: Any) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ")


def _markdown_table(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    if not rows:
        return "_None._\n"
    lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]
    for row in rows:
        lines.append("| " + " | ".join(_escape_cell(cell) for cell in row) + " |")
    return "\n".join(lines) + "\n"


def _conflict_cell(conflict: ConflictResult | None) -> str:
    if conflict is None:
        return "—"
    if conflict.status == "ok":
        return "✅ no conflicts"
    if conflict.status == "changes":
        return f"⚠️ {conflict.detail}"
    if conflict.status == "conflict":
        return f"❌ {conflict.detail}"
    return f"➖ {conflict.detail}"


def _vuln_cells(vulns: Sequence[Vulnerability]) -> tuple[str, str, str]:
    ids = []
    aliases = []
    fixes = []
    for vuln in vulns:
        if vuln.id:
            ids.append(vuln.id)
        aliases.extend(vuln.aliases)
        fixes.extend(vuln.fix_versions)
    advisory = "<br>".join(dict.fromkeys(ids)) or "—"
    alias_text = "<br>".join(dict.fromkeys(aliases)) or "—"
    fix_text = ", ".join(dict.fromkeys(fixes)) or "none published"
    return advisory, alias_text, fix_text


def _render_source(report: SourceReport) -> list[str]:
    lines: list[str] = [f"## `{report.path}`", ""]
    lines.append(
        f"Resolved **{len(report.resolved)}** packages from "
        f"**{len({dep.name for dep in report.declared})}** declared dependencies."
    )
    lines.append("")

    vulnerable = [f for f in report.findings if f.kind == "vulnerability"]
    outdated_direct = [
        f for f in report.findings if f.kind == "outdated" and f.scope == "direct"
    ]
    vulnerable_names = {f.package for f in vulnerable}
    outdated_names = {f.package for f in outdated_direct}

    lines.append("### 🚨 Vulnerabilities")
    lines.append("")
    if vulnerable:
        rows = []
        for finding in vulnerable:
            advisory, aliases, fixed_in = _vuln_cells(finding.vulns)
            rows.append(
                [
                    f"`{finding.package}`",
                    finding.current,
                    advisory,
                    aliases,
                    fixed_in,
                    finding.target or "—",
                    _conflict_cell(finding.conflict),
                ]
            )
        lines.append(
            _markdown_table(
                [
                    "Package",
                    "Installed",
                    "Advisory",
                    "Aliases (CVE…)",
                    "Fixed in",
                    "Recommended",
                    "Upgrade check",
                ],
                rows,
            )
        )
    else:
        lines.append("_No known vulnerabilities._\n")

    lines.append("### ⬆️ Outdated direct dependencies")
    lines.append("")
    if outdated_direct:
        rows = [
            [
                f"`{finding.package}`",
                finding.declared_minimum or "any",
                finding.current,
                finding.target or "—",
                _conflict_cell(finding.conflict),
            ]
            for finding in outdated_direct
        ]
        lines.append(
            _markdown_table(
                ["Package", "Declared floor", "Installed", "Latest", "Upgrade check"],
                rows,
            )
        )
    else:
        lines.append("_Every direct dependency is at its latest version._\n")

    lines.append("### 📦 Direct dependency inventory")
    lines.append("")
    seen: set[str] = set()
    rows = []
    for dep in report.declared:
        if dep.name in seen:
            continue
        seen.add(dep.name)
        current = report.resolved.get(dep.name, "—")
        latest = report.latest.get(dep.name) or "—"
        if dep.name in vulnerable_names:
            status = "🚨 vulnerable"
        elif dep.name in outdated_names:
            status = "⬆️ outdated"
        elif current != "—" and latest != "—":
            status = "✅ current"
        else:
            status = "—"
        rows.append([f"`{dep.name}`", dep.specifier or "any", current, latest, status])
    lines.append(
        _markdown_table(
            ["Package", "Declared", "Installed", "Latest", "Status"],
            rows,
        )
    )

    outdated_transitive = [
        f
        for f in report.findings
        if f.kind == "outdated" and f.scope == "transitive"
    ]
    if outdated_transitive:
        lines.append("### ℹ️ Outdated transitive dependencies (informational)")
        lines.append("")
        lines.append(
            "These are older than the latest release but are normally capped by a "
            "parent package, so they are not reported as actionable findings."
        )
        lines.append("")
        rows = [
            [f"`{finding.package}`", finding.current, finding.target or "—"]
            for finding in outdated_transitive
        ]
        lines.append(_markdown_table(["Package", "Installed", "Latest"], rows))

    lines.append("")
    return lines


def render_markdown(
    reports: Sequence[SourceReport],
    *,
    generated_at: str | None = None,
    commit: str | None = None,
    run_url: str | None = None,
) -> str:
    """Render the full audit report as GitHub-flavoured Markdown."""

    generated_at = generated_at or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    all_findings = [f for report in reports for f in report.findings]
    vulnerable = [f for f in all_findings if f.kind == "vulnerability"]
    outdated_direct = [
        f for f in all_findings if f.kind == "outdated" and f.scope == "direct"
    ]
    outdated_transitive = [
        f for f in all_findings if f.kind == "outdated" and f.scope == "transitive"
    ]
    conflicts = [
        f
        for f in all_findings
        if f.conflict is not None and f.conflict.status in {"conflict", "changes"}
    ]

    lines: list[str] = [
        "<!-- dependency-audit-report -->",
        "# 🔍 Weekly Python dependency audit",
        "",
        f"**Generated:** {generated_at}",
    ]
    meta_bits = []
    if commit:
        meta_bits.append(f"**Commit:** `{commit}`")
    if run_url:
        meta_bits.append(f"**Run:** {run_url}")
    if meta_bits:
        lines.append("  \n".join(meta_bits))
    lines.append("")

    lines.append(
        _markdown_table(
            ["Metric", "Count"],
            [
                ["Requirements files scanned", len(reports)],
                ["Packages resolved", sum(len(r.resolved) for r in reports)],
                ["Vulnerable packages", len(vulnerable)],
                ["Outdated direct dependencies", len(outdated_direct)],
                ["Outdated transitive (informational)", len(outdated_transitive)],
                ["Upgrades with conflicts / side effects", len(conflicts)],
            ],
        )
    )

    if not has_findings(reports):
        lines.extend(
            [
                "## ✅ No actionable findings",
                "",
                "No known vulnerabilities and no outdated direct dependencies were found.",
                "",
            ]
        )

    for report in reports:
        lines.extend(_render_source(report))

    lines.extend(
        [
            "<details>",
            "<summary>How this report is produced & caveats</summary>",
            "",
            "1. Each requirements file is resolved with `pip install --dry-run "
            "--ignore-installed --report` to learn the exact version set a fresh "
            "install would use, without installing anything.",
            "2. That resolved set is pinned to a temporary file and audited with "
            "`pip-audit` against the PyPI/OSV advisory database.",
            "3. For every flagged package, a second dry-run resolution pins the "
            "recommended version. If pip has to change other packages -- or cannot "
            "resolve the set at all -- the **Upgrade check** column says so.",
            "",
            "**Open version ranges.** This repo declares `pkg>=x` rather than exact "
            "pins, so a clean install already picks the newest compatible release. "
            "That means \"outdated\" findings are rare by design; the report focuses "
            "on vulnerabilities (including transitive ones) and how far the declared "
            "floor lags latest. For change-by-change reproducibility, consider "
            "committing a lock file.",
            "",
            "**Advisory fixes are recommendations, not proof of compatibility.** The "
            "upgrade check covers the Python dependency graph only; it does not run "
            "your tests. Treat a ✅ as \"pip can resolve this\", then let CI verify "
            "behaviour before merging an upgrade.",
            "",
            "</details>",
            "",
        ]
    )
    return "\n".join(lines)


def report_to_dict(reports: Sequence[SourceReport], *, generated_at: str) -> dict[str, Any]:
    return {
        "generated_at": generated_at,
        "has_findings": has_findings(reports),
        "sources": [
            {
                "path": report.path,
                "declared": [
                    {
                        "name": dep.name,
                        "specifier": dep.specifier,
                        "minimum": dep.minimum,
                        "raw": dep.raw,
                    }
                    for dep in report.declared
                ],
                "resolved": report.resolved,
                "latest": report.latest,
                "findings": [
                    {
                        "package": finding.package,
                        "current": finding.current,
                        "target": finding.target,
                        "kind": finding.kind,
                        "scope": finding.scope,
                        "declared_minimum": finding.declared_minimum,
                        "vulns": [
                            {
                                "id": vuln.id,
                                "aliases": list(vuln.aliases),
                                "fix_versions": list(vuln.fix_versions),
                            }
                            for vuln in finding.vulns
                        ],
                        "conflict": (
                            {
                                "status": finding.conflict.status,
                                "detail": finding.conflict.detail,
                            }
                            if finding.conflict
                            else None
                        ),
                    }
                    for finding in report.findings
                ],
            }
            for report in reports
        ],
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _write_github_output(path: str | None, values: dict[str, str]) -> None:
    if not path:
        return
    with open(path, "a", encoding="utf-8") as handle:
        for key, value in values.items():
            handle.write(f"{key}={value}\n")


def _git_commit(root: Path) -> str | None:
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    commit = completed.stdout.strip()
    return commit or None


def _run_url() -> str | None:
    server = os.environ.get("GITHUB_SERVER_URL")
    repository = os.environ.get("GITHUB_REPOSITORY")
    run_id = os.environ.get("GITHUB_RUN_ID")
    if server and repository and run_id:
        return f"{server}/{repository}/actions/runs/{run_id}"
    return None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Weekly Python dependency audit (vulnerabilities, outdated versions, upgrade conflicts)."
    )
    parser.add_argument(
        "--requirements",
        action="append",
        dest="requirements",
        metavar="PATH",
        help="Requirements file to scan (repeatable). Defaults to requirements.txt.",
    )
    parser.add_argument(
        "--output-dir",
        default="dependency-audit",
        help="Directory for dependency-audit.md and dependency-audit.json (default: %(default)s).",
    )
    parser.add_argument(
        "--github-output",
        default=None,
        help="Path to $GITHUB_OUTPUT for has_findings/report_path outputs.",
    )
    parser.add_argument(
        "--summary",
        default=None,
        help="Optional path to append the Markdown report to (e.g. $GITHUB_STEP_SUMMARY).",
    )
    parser.add_argument(
        "--no-conflict-check",
        action="store_true",
        help="Skip the slower pip dry-run upgrade checks.",
    )
    parser.add_argument(
        "--fail-on-findings",
        action="store_true",
        help="Exit 2 when actionable findings exist (default: exit 0).",
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Repository root used to resolve paths (default: %(default)s).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    root = Path(args.repo_root).resolve()
    requirements = args.requirements or list(_DEFAULT_REQUIREMENTS)

    reports: list[SourceReport] = []
    for requirement in requirements:
        path = (root / requirement).resolve()
        if not path.exists():
            raise SystemExit(f"error: requirements file not found: {path}")
        display = os.path.relpath(path, root)
        if display.startswith(".."):
            # Keep an absolute path readable when it lives outside the repo.
            display = str(path)
        reports.append(
            analyze_source(
                path,
                display_path=display,
                check_conflicts=not args.no_conflict_check,
            )
        )

    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    markdown = render_markdown(
        reports,
        generated_at=generated_at,
        commit=_git_commit(root),
        run_url=_run_url(),
    )
    payload = report_to_dict(reports, generated_at=generated_at)

    output_dir = (root / args.output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    markdown_path = output_dir / "dependency-audit.md"
    json_path = output_dir / "dependency-audit.json"
    markdown_path.write_text(markdown, encoding="utf-8")
    json_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    if args.summary:
        with open(args.summary, "a", encoding="utf-8") as handle:
            handle.write(markdown)
            handle.write("\n")

    _write_github_output(
        args.github_output,
        {
            "has_findings": "true" if payload["has_findings"] else "false",
            "report_path": str(markdown_path),
            "findings_count": str(
                sum(
                    1
                    for report in reports
                    for finding in report.findings
                    if finding.kind == "vulnerability"
                    or (finding.kind == "outdated" and finding.scope == "direct")
                )
            ),
        },
    )

    print(markdown)
    return 2 if args.fail_on_findings and payload["has_findings"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
