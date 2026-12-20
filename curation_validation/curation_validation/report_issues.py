"""Reconcile curation validation CSV reports with GitHub issue labels and comments.

Reads input metadata CSVs (to identify every issue validated in the current run)
and curation-validation CSV reports, filters out non-error warnings in
csv_validate_fields.csv, and reconciles GitHub issue state idempotently:

- Issues with true validation errors receive the repair label (default
  "repair needed") and a comment describing the errors, embedded with a
  deterministic content fingerprint marker so repeated runs with unchanged
  errors do not post duplicate comments.
- Issues whose findings change receive an updated comment with the new set of
  errors.
- Validated issues that now pass with zero true errors have the repair label
  removed automatically.
"""

import argparse
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import sys
from typing import Any, Literal, Optional
from urllib.parse import quote

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from curation_validation.core.exceptions import ConfigurationError, GitHubAPIError
from curation_validation.core.io import read_csv

DEFAULT_REPO = "ror-community/ror-updates"
DEFAULT_LABEL = "repair needed"
DEFAULT_GITHUB_API_URL = "https://api.github.com"
DEFAULT_TIMEOUT = 30.0

COMMENT_MARKER_PREFIX = "ror-validation-report"
_MARKER_PATTERN = re.compile(
    r"<!--\s*ror-validation-report\s+fingerprint:([0-9a-f]{16,64})\s*-->"
)
_ISSUE_URL_PATTERN = re.compile(
    r"^https?://github\.com/([^/]+/[^/]+)/issues/(\d+)/?$",
    re.IGNORECASE,
)
_NEXT_LINK_PATTERN = re.compile(r'<([^>]+)>;\s*rel="next"')

ActionType = Literal[
    "comment_and_label",
    "comment_only",
    "add_label_only",
    "remove_label",
    "unchanged",
]

CATEGORY_ORDER = {
    "Input file structure": 0,
    "Field validation": 1,
    "Unprintable characters": 2,
    "Leading/trailing whitespace or punctuation": 3,
    "Duplicate field values": 4,
    "Duplicate external IDs": 5,
    "Duplicate domains": 6,
    "Address validation": 7,
    "Potential production duplicates": 8,
    "Potential in-release duplicates": 9,
}


@dataclass(frozen=True)
class IssueFinding:
    category: str
    message: str
    key: tuple[str, ...]


@dataclass(frozen=True)
class ReconciliationAction:
    issue_number: int
    action: ActionType
    fingerprint: Optional[str]
    comment_body: Optional[str]
    finding_count: int


@dataclass
class ReconciliationSummary:
    checked_count: int = 0
    issues_with_findings: int = 0
    labeled: list[int] = field(default_factory=list)
    commented: list[int] = field(default_factory=list)
    unchanged: list[int] = field(default_factory=list)
    remediated: list[int] = field(default_factory=list)
    errors: list[tuple[int, str]] = field(default_factory=list)


def parse_issue_number(
    issue_url: str,
    expected_repo: Optional[str] = None,
) -> Optional[int]:
    """Extract the GitHub issue number from an issue URL."""
    if not issue_url or not issue_url.strip():
        return None
    match = _ISSUE_URL_PATTERN.match(issue_url.strip())
    if not match:
        return None
    repo, number_str = match.group(1), match.group(2)
    if expected_repo and repo.lower() != expected_repo.strip().lower():
        return None
    return int(number_str)


def load_checked_issues(
    input_csvs: Sequence[Path],
    expected_repo: Optional[str] = None,
) -> set[int]:
    """Return every GitHub issue number present in the validated input metadata CSVs."""
    checked: set[int] = set()
    for csv_path in input_csvs:
        path = Path(csv_path)
        if not path.exists():
            continue
        for row in read_csv(path):
            issue_num = parse_issue_number(row.get("html_url", ""), expected_repo)
            if issue_num is not None:
                checked.add(issue_num)
    return checked


def _is_validate_fields_warning(error_warning: str) -> bool:
    return error_warning.strip().lower().startswith("warning")


def _parse_input_file_structure(
    rows: list[dict[str, Any]],
    expected_repo: Optional[str],
) -> dict[int, list[IssueFinding]]:
    by_issue: dict[int, list[IssueFinding]] = defaultdict(list)
    for row in rows:
        error_type = (row.get("error_type") or "").strip()
        if error_type == "encoding_warning":
            continue
        issue_num = parse_issue_number(row.get("issue_url", ""), expected_repo)
        if issue_num is None:
            continue
        field_name = (row.get("field") or "").strip()
        value = (row.get("value") or "").strip()
        message = (row.get("message") or "").strip()
        if not message:
            message = f"Structure error ({error_type})"
        display = (
            f"`{field_name}`: {message}"
            if field_name and field_name not in message
            else message
        )
        # Exclude row_number so issue ordering changes do not alter the fingerprint.
        key = ("input_file_structure", error_type, field_name, value, message)
        by_issue[issue_num].append(
            IssueFinding(category="Input file structure", message=display, key=key)
        )
    return by_issue


def _parse_validate_fields(
    rows: list[dict[str, Any]],
    expected_repo: Optional[str],
) -> dict[int, list[IssueFinding]]:
    by_issue: dict[int, list[IssueFinding]] = defaultdict(list)
    for row in rows:
        error_warning = (row.get("error_warning") or "").strip()
        if not error_warning or _is_validate_fields_warning(error_warning):
            continue
        issue_num = parse_issue_number(row.get("issue_url", ""), expected_repo)
        if issue_num is None:
            continue
        key = ("validate_fields", error_warning)
        by_issue[issue_num].append(
            IssueFinding(category="Field validation", message=error_warning, key=key)
        )
    return by_issue


def _parse_leading_trailing(
    rows: list[dict[str, Any]],
    expected_repo: Optional[str],
) -> dict[int, list[IssueFinding]]:
    by_issue: dict[int, list[IssueFinding]] = defaultdict(list)
    for row in rows:
        issue_num = parse_issue_number(row.get("issue_url", ""), expected_repo)
        if issue_num is None:
            continue
        field_name = (row.get("field") or "").strip()
        value = row.get("value") or ""
        issue_kind = (row.get("issue") or "").strip()
        display = f"`{field_name}` has {issue_kind} whitespace or punctuation: `{value}`"
        key = ("leading_trailing", field_name, issue_kind, value)
        by_issue[issue_num].append(
            IssueFinding(
                category="Leading/trailing whitespace or punctuation",
                message=display,
                key=key,
            )
        )
    return by_issue


def _parse_unprintable_chars(
    rows: list[dict[str, Any]],
    expected_repo: Optional[str],
) -> dict[int, list[IssueFinding]]:
    by_issue: dict[int, list[IssueFinding]] = defaultdict(list)
    for row in rows:
        issue_num = parse_issue_number(row.get("issue_url", ""), expected_repo)
        if issue_num is None:
            continue
        field_name = (row.get("field") or "").strip()
        value = row.get("value") or ""
        chars = (row.get("unprintable_chars") or "").strip()
        display = f"`{field_name}` contains unprintable character(s) {chars} in `{value}`"
        key = ("unprintable_chars", field_name, chars, value)
        by_issue[issue_num].append(
            IssueFinding(category="Unprintable characters", message=display, key=key)
        )
    return by_issue


def _parse_duplicate_values(
    rows: list[dict[str, Any]],
    expected_repo: Optional[str],
) -> dict[int, list[IssueFinding]]:
    by_issue: dict[int, list[IssueFinding]] = defaultdict(list)
    for row in rows:
        issue_num = parse_issue_number(row.get("issue_url", ""), expected_repo)
        if issue_num is None:
            continue
        value = (row.get("value") or "").strip()
        f1, f2 = sorted([(row.get("field1") or "").strip(), (row.get("field2") or "").strip()])
        display = f"Duplicate value `{value}` appears in both `{f1}` and `{f2}`"
        key = ("duplicate_values", value, f1, f2)
        by_issue[issue_num].append(
            IssueFinding(category="Duplicate field values", message=display, key=key)
        )
    return by_issue


def _parse_duplicate_external_ids(
    rows: list[dict[str, Any]],
    expected_repo: Optional[str],
) -> dict[int, list[IssueFinding]]:
    by_issue: dict[int, list[IssueFinding]] = defaultdict(list)
    for row in rows:
        issue_num = parse_issue_number(row.get("issue_url", ""), expected_repo)
        if issue_num is None:
            continue
        ext_id = (row.get("overlapping_external_id") or "").strip()
        dump_id = (row.get("data_dump_id") or "").strip()
        dump_name = (row.get("data_dump_ror_display_name") or "").strip()
        target = f"**{dump_name}** ({dump_id})" if dump_name else dump_id
        display = f"External ID `{ext_id}` already exists on {target}"
        key = ("duplicate_external_ids", ext_id, dump_id)
        by_issue[issue_num].append(
            IssueFinding(category="Duplicate external IDs", message=display, key=key)
        )
    return by_issue


def _parse_duplicate_domains(
    rows: list[dict[str, Any]],
    expected_repo: Optional[str],
) -> dict[int, list[IssueFinding]]:
    by_issue: dict[int, list[IssueFinding]] = defaultdict(list)
    for row in rows:
        issue_num = parse_issue_number(row.get("issue_url", ""), expected_repo)
        if issue_num is None:
            continue
        domain = (row.get("input_domain") or "").strip()
        dump_id = (row.get("data_dump_id") or "").strip()
        dump_name = (row.get("data_dump_ror_display_name") or "").strip()
        target = f"**{dump_name}** ({dump_id})" if dump_name else dump_id
        display = f"Domain `{domain}` already exists on {target}"
        key = ("duplicate_domains", domain.lower(), dump_id)
        by_issue[issue_num].append(
            IssueFinding(category="Duplicate domains", message=display, key=key)
        )
    return by_issue


def _parse_address_discrepancies(
    rows: list[dict[str, Any]],
    expected_repo: Optional[str],
) -> dict[int, list[IssueFinding]]:
    by_issue: dict[int, list[IssueFinding]] = defaultdict(list)
    for row in rows:
        issue_num = parse_issue_number(row.get("issue_url", ""), expected_repo)
        if issue_num is None:
            continue
        geonames_id = (row.get("geonames_id") or "").strip()
        csv_city = (row.get("csv_city") or "").strip()
        csv_country = (row.get("csv_country") or "").strip()
        geo_city = (row.get("geonames_city") or "").strip()
        geo_country = (row.get("geonames_country") or "").strip()
        issue = (row.get("issue") or "").strip()
        prob = (row.get("discrepancy_probability") or "").strip()

        if issue.startswith("Invalid Geonames ID") or issue.startswith("API error"):
            display = issue
            key = ("address_discrepancies", geonames_id, issue)
        else:
            display = (
                f"{issue}: input `{csv_city}, {csv_country}` vs GeoNames "
                f"`{geo_city}, {geo_country}` (GeoNames ID `{geonames_id}`)"
            )
            if prob == "refusal":
                display += " (manual review required)"
            # Exclude numeric probability so minor LLM score drift does not re-comment.
            key = (
                "address_discrepancies",
                geonames_id,
                csv_city,
                csv_country,
                geo_city,
                geo_country,
                issue,
            )

        by_issue[issue_num].append(
            IssueFinding(category="Address validation", message=display, key=key)
        )
    return by_issue


def _parse_production_duplicates(
    rows: list[dict[str, Any]],
    expected_repo: Optional[str],
) -> dict[int, list[IssueFinding]]:
    by_issue: dict[int, list[IssueFinding]] = defaultdict(list)
    for row in rows:
        issue_num = parse_issue_number(row.get("issue_url", ""), expected_repo)
        if issue_num is None:
            continue
        matched_ror_id = (row.get("matched_ror_id") or "").strip()
        matched_display = (row.get("matched_display_name") or "").strip()
        match_type = (row.get("match_type") or "").strip()
        matched_input_name = (row.get("matched_input_name") or "").strip()
        matched_ror_name = (row.get("matched_ror_name") or "").strip()
        match_ratio = (row.get("match_ratio") or "").strip()
        input_url = (row.get("input_url") or "").strip()
        matched_url = (row.get("matched_url") or "").strip()
        prob = (row.get("duplicate_probability") or "").strip()

        target = f"**{matched_display}** ({matched_ror_id})" if matched_display else matched_ror_id
        reasons = []
        if match_type in ("name", "name+url") or (not match_type and matched_input_name):
            ratio_part = f"{match_ratio}%: " if match_ratio else ""
            reasons.append(f"name ({ratio_part}`{matched_input_name}` vs `{matched_ror_name}`)")
        if match_type in ("url", "name+url"):
            reasons.append(f"URL (`{input_url}` vs `{matched_url}`)")
        reason_text = " and ".join(reasons) if reasons else "potential match"

        display = f"Matches existing ROR record {target} by {reason_text}"
        if prob == "refusal":
            display += " (manual review required)"

        # Exclude numeric probability so minor LLM score drift does not re-comment.
        key = (
            "production_duplicates",
            matched_ror_id,
            match_type,
            matched_input_name,
            matched_ror_name,
            input_url,
            matched_url,
        )
        by_issue[issue_num].append(
            IssueFinding(
                category="Potential production duplicates",
                message=display,
                key=key,
            )
        )
    return by_issue


def _parse_in_release_duplicates(
    rows: list[dict[str, Any]],
    expected_repo: Optional[str],
) -> dict[int, list[IssueFinding]]:
    # Group rows per (issue_num, other_issue_num) so URL + name matches merge into one bullet.
    pair_details: dict[tuple[int, int], dict[str, Any]] = {}

    def _record_side(
        issue_num: int,
        other_num: int,
        other_name: str,
        other_url: str,
        match_type: str,
        similarity: str,
        prob: str,
    ) -> None:
        entry = pair_details.setdefault(
            (issue_num, other_num),
            {
                "other_name": other_name,
                "other_url": other_url,
                "match_types": set(),
                "best_name_score": 0,
                "refusal": False,
            },
        )
        if not entry["other_name"] and other_name:
            entry["other_name"] = other_name
        if not entry["other_url"] and other_url:
            entry["other_url"] = other_url
        if match_type:
            entry["match_types"].add(match_type)
        if match_type != "url" and similarity.isdigit():
            entry["best_name_score"] = max(entry["best_name_score"], int(similarity))
        if prob == "refusal":
            entry["refusal"] = True

    for row in rows:
        num1 = parse_issue_number(row.get("record1_issue_url", ""), expected_repo)
        num2 = parse_issue_number(row.get("record2_issue_url", ""), expected_repo)
        if num1 is None or num2 is None or num1 == num2:
            continue
        name1 = (row.get("record1_display_name") or "").strip()
        name2 = (row.get("record2_display_name") or "").strip()
        url1 = (row.get("record1_url") or "").strip()
        url2 = (row.get("record2_url") or "").strip()
        match_type = (row.get("match_type") or "").strip()
        similarity = (row.get("similarity_score") or "").strip()
        prob = (row.get("duplicate_probability") or "").strip()

        _record_side(num1, num2, name2, url2, match_type, similarity, prob)
        _record_side(num2, num1, name1, url1, match_type, similarity, prob)

    by_issue: dict[int, list[IssueFinding]] = defaultdict(list)
    for (issue_num, other_num), info in sorted(pair_details.items()):
        match_types = sorted(info["match_types"])
        reasons = []
        if "url" in match_types:
            reasons.append("website URL")
        if "name_exact" in match_types:
            reasons.append("exact name")
        elif "name_fuzzy" in match_types:
            score = info["best_name_score"]
            reasons.append(f"fuzzy name ({score}%)" if score else "fuzzy name")
        reason_text = " and ".join(reasons) if reasons else "name/URL match"

        other_label = f"#{other_num} (**{info['other_name']}**)" if info["other_name"] else f"#{other_num}"
        display = f"Matches open release issue {other_label} by {reason_text}"
        if info["refusal"]:
            display += " (manual review required)"

        key = ("in_release_duplicates", str(other_num), ",".join(match_types))
        by_issue[issue_num].append(
            IssueFinding(
                category="Potential in-release duplicates",
                message=display,
                key=key,
            )
        )
    return by_issue


def _parse_generic_report(
    report_name: str,
    rows: list[dict[str, Any]],
    expected_repo: Optional[str],
) -> dict[int, list[IssueFinding]]:
    by_issue: dict[int, list[IssueFinding]] = defaultdict(list)
    for row in rows:
        issue_num = parse_issue_number(row.get("issue_url", ""), expected_repo)
        if issue_num is None:
            continue
        details = [
            f"{k}={v}"
            for k, v in sorted(row.items())
            if k != "issue_url" and v is not None and str(v).strip()
        ]
        detail_str = ", ".join(details) if details else "Validation issue reported"
        key = (report_name, detail_str)
        by_issue[issue_num].append(
            IssueFinding(category=report_name, message=detail_str, key=key)
        )
    return by_issue


_REPORT_PARSERS = {
    "csv_input_file_structure.csv": _parse_input_file_structure,
    "csv_validate_fields.csv": _parse_validate_fields,
    "csv_leading_trailing.csv": _parse_leading_trailing,
    "csv_unprintable_chars.csv": _parse_unprintable_chars,
    "csv_duplicate_values.csv": _parse_duplicate_values,
    "csv_duplicate_external_ids.csv": _parse_duplicate_external_ids,
    "csv_duplicate_domains.csv": _parse_duplicate_domains,
    "csv_address_discrepancies.csv": _parse_address_discrepancies,
    "csv_production_duplicates.csv": _parse_production_duplicates,
    "csv_in_release_duplicates.csv": _parse_in_release_duplicates,
}


def parse_report_file(
    report_path: Path,
    expected_repo: Optional[str] = None,
) -> dict[int, list[IssueFinding]]:
    """Parse one curation-validation CSV report into per-issue findings."""
    path = Path(report_path)
    if not path.exists():
        return {}
    rows = read_csv(path)
    if not rows:
        return {}
    parser = _REPORT_PARSERS.get(path.name)
    if parser is not None:
        return parser(rows, expected_repo)
    return _parse_generic_report(path.name, rows, expected_repo)


def collect_findings(
    report_dirs: Sequence[Path],
    expected_repo: Optional[str] = None,
) -> dict[int, list[IssueFinding]]:
    """Collect, deduplicate, and deterministically sort true findings across report dirs."""
    raw_by_issue: dict[int, dict[tuple[str, ...], IssueFinding]] = defaultdict(dict)

    for report_dir in report_dirs:
        directory = Path(report_dir)
        if not directory.exists() or not directory.is_dir():
            continue
        for csv_path in sorted(directory.glob("csv_*.csv")):
            parsed = parse_report_file(csv_path, expected_repo)
            for issue_num, findings in parsed.items():
                for finding in findings:
                    raw_by_issue[issue_num].setdefault(finding.key, finding)

    sorted_by_issue: dict[int, list[IssueFinding]] = {}
    for issue_num, findings_map in raw_by_issue.items():
        findings = sorted(
            findings_map.values(),
            key=lambda f: (CATEGORY_ORDER.get(f.category, 99), f.category, f.key),
        )
        sorted_by_issue[issue_num] = findings
    return sorted_by_issue


def compute_fingerprint(findings: Sequence[IssueFinding]) -> str:
    """Compute a deterministic 16-char SHA-256 fingerprint for a set of findings."""
    canonical_keys = sorted(list(f.key) for f in findings)
    payload = json.dumps(canonical_keys, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def extract_latest_report_fingerprint(comments: Sequence[dict[str, Any]]) -> Optional[str]:
    """Return the fingerprint from the most recent validation report comment, if any."""
    latest: Optional[str] = None
    for comment in comments:
        body = comment.get("body") or ""
        match = _MARKER_PATTERN.search(body)
        if match:
            latest = match.group(1)
    return latest


def format_issue_comment(
    findings: Sequence[IssueFinding],
    fingerprint: str,
    label: str = DEFAULT_LABEL,
) -> str:
    """Render a clean markdown issue comment with an embedded state marker."""
    grouped: dict[str, list[IssueFinding]] = defaultdict(list)
    for finding in findings:
        grouped[finding.category].append(finding)

    ordered_categories = sorted(
        grouped.keys(),
        key=lambda c: (CATEGORY_ORDER.get(c, 99), c),
    )

    lines = [
        f"<!-- {COMMENT_MARKER_PREFIX} fingerprint:{fingerprint} -->",
        "### Automated Metadata QA Validation Issues",
        "",
        "Nightly metadata validation found the following issue(s) on this record:",
        "",
    ]
    for category in ordered_categories:
        lines.append(f"**{category}**")
        for finding in grouped[category]:
            lines.append(f"- {finding.message}")
        lines.append("")

    lines.append(
        f"Once these issues are fixed in the issue description, the `{label}` "
        "label will be removed automatically on the next validation run."
    )
    return "\n".join(lines)


def plan_issue_action(
    issue_number: int,
    findings: Sequence[IssueFinding],
    has_label: bool,
    comments: Sequence[dict[str, Any]],
    label: str = DEFAULT_LABEL,
) -> ReconciliationAction:
    """Decide the idempotent label/comment action for a single validated issue."""
    if not findings:
        if has_label:
            return ReconciliationAction(
                issue_number=issue_number,
                action="remove_label",
                fingerprint=None,
                comment_body=None,
                finding_count=0,
            )
        return ReconciliationAction(
            issue_number=issue_number,
            action="unchanged",
            fingerprint=None,
            comment_body=None,
            finding_count=0,
        )

    fingerprint = compute_fingerprint(findings)
    latest_fp = extract_latest_report_fingerprint(comments)
    needs_comment = latest_fp != fingerprint
    needs_label = not has_label

    if needs_comment and needs_label:
        action: ActionType = "comment_and_label"
    elif needs_comment:
        action = "comment_only"
    elif needs_label:
        action = "add_label_only"
    else:
        action = "unchanged"

    comment_body = format_issue_comment(findings, fingerprint, label=label) if needs_comment else None
    return ReconciliationAction(
        issue_number=issue_number,
        action=action,
        fingerprint=fingerprint,
        comment_body=comment_body,
        finding_count=len(findings),
    )


def _create_github_session(max_retries: int = 3) -> requests.Session:
    session = requests.Session()
    # Only retry safe/idempotent methods so POST /comments never double-posts.
    retry = Retry(
        total=max_retries,
        backoff_factor=1.0,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=frozenset(["GET", "DELETE"]),
        respect_retry_after_header=True,
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


class GitHubIssuesClient:
    """Minimal REST client for listing labels/comments and updating GitHub issues."""

    def __init__(
        self,
        repo: str,
        token: str,
        *,
        base_url: Optional[str] = None,
        timeout: float = DEFAULT_TIMEOUT,
        session: Optional[requests.Session] = None,
    ):
        if not repo or "/" not in repo:
            raise ConfigurationError(f"Invalid GitHub repository '{repo}'; expected 'owner/repo'")
        if not token or not token.strip():
            raise ConfigurationError("GitHub token is required (pass --token or set GITHUB_TOKEN)")

        self.repo = repo.strip()
        self.token = token.strip()
        self.base_url = (base_url or os.environ.get("GITHUB_API_URL") or DEFAULT_GITHUB_API_URL).rstrip("/")
        self.timeout = timeout
        self._owns_session = session is None
        self._session = session or _create_github_session()

    def close(self) -> None:
        if self._owns_session:
            self._session.close()

    def __enter__(self) -> "GitHubIssuesClient":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    def _request(
        self,
        method: str,
        url: str,
        *,
        params: Optional[dict[str, Any]] = None,
        json_body: Any = None,
        allow_404: bool = False,
    ) -> requests.Response:
        try:
            response = self._session.request(
                method,
                url,
                headers=self._headers(),
                params=params,
                json=json_body,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise GitHubAPIError(f"GitHub API request failed: {exc}") from exc

        if allow_404 and response.status_code == 404:
            return response

        if response.status_code >= 400:
            try:
                body = response.json()
                detail = body.get("message", str(body)) if isinstance(body, dict) else str(body)
            except ValueError:
                detail = response.text.strip() or f"HTTP {response.status_code}"
            raise GitHubAPIError(
                f"GitHub API {method} {url} returned HTTP {response.status_code}: {detail}",
                status_code=response.status_code,
            )
        return response

    def _get_paginated(self, url: str, params: Optional[dict[str, Any]] = None) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        next_url: Optional[str] = url
        next_params = params
        while next_url:
            response = self._request("GET", next_url, params=next_params)
            next_params = None
            data = response.json()
            if not isinstance(data, list):
                raise GitHubAPIError(f"Expected list response from {next_url}")
            items.extend(data)
            link_header = response.headers.get("Link", "")
            match = _NEXT_LINK_PATTERN.search(link_header)
            next_url = match.group(1) if match else None
        return items

    def list_open_issues_with_label(self, label: str) -> set[int]:
        url = f"{self.base_url}/repos/{self.repo}/issues"
        items = self._get_paginated(
            url,
            params={"labels": label, "state": "open", "per_page": 100},
        )
        return {
            int(item["number"])
            for item in items
            if "pull_request" not in item and "number" in item
        }

    def list_issue_comments(self, issue_number: int) -> list[dict[str, Any]]:
        url = f"{self.base_url}/repos/{self.repo}/issues/{issue_number}/comments"
        return self._get_paginated(url, params={"per_page": 100})

    def add_label(self, issue_number: int, label: str) -> None:
        url = f"{self.base_url}/repos/{self.repo}/issues/{issue_number}/labels"
        self._request("POST", url, json_body={"labels": [label]})

    def remove_label(self, issue_number: int, label: str) -> None:
        encoded = quote(label, safe="")
        url = f"{self.base_url}/repos/{self.repo}/issues/{issue_number}/labels/{encoded}"
        self._request("DELETE", url, allow_404=True)

    def create_comment(self, issue_number: int, body: str) -> None:
        url = f"{self.base_url}/repos/{self.repo}/issues/{issue_number}/comments"
        self._request("POST", url, json_body={"body": body})


def reconcile_validation_issues(
    *,
    input_csvs: Sequence[Path],
    report_dirs: Sequence[Path],
    client: GitHubIssuesClient,
    repo: str = DEFAULT_REPO,
    label: str = DEFAULT_LABEL,
    dry_run: bool = False,
) -> ReconciliationSummary:
    """Reconcile validation reports with GitHub issue labels and comments."""
    checked_issues = load_checked_issues(input_csvs, expected_repo=repo)
    findings_by_issue = collect_findings(report_dirs, expected_repo=repo)

    summary = ReconciliationSummary(
        checked_count=len(checked_issues),
        issues_with_findings=len(findings_by_issue),
    )

    all_issues = sorted(checked_issues | set(findings_by_issue.keys()))
    if not all_issues:
        print("No validated issues to reconcile.")
        return summary

    currently_labeled = client.list_open_issues_with_label(label)
    prefix = "[DRY RUN] " if dry_run else ""

    for issue_num in all_issues:
        findings = findings_by_issue.get(issue_num, [])
        has_label = issue_num in currently_labeled

        # Only remove the label from issues that were actually validated in this run.
        if not findings and (not has_label or issue_num not in checked_issues):
            summary.unchanged.append(issue_num)
            continue

        try:
            comments = client.list_issue_comments(issue_num) if findings else []
            plan = plan_issue_action(
                issue_number=issue_num,
                findings=findings,
                has_label=has_label,
                comments=comments,
                label=label,
            )

            if plan.action == "unchanged":
                summary.unchanged.append(issue_num)
                continue

            if plan.action == "remove_label":
                print(f"{prefix}#{issue_num}: remediated -> removing label '{label}'")
                if not dry_run:
                    client.remove_label(issue_num, label)
                summary.remediated.append(issue_num)
                continue

            if plan.action in ("comment_and_label", "add_label_only"):
                print(
                    f"{prefix}#{issue_num}: adding label '{label}' "
                    f"({plan.finding_count} issue(s), fingerprint {plan.fingerprint})"
                )
                if not dry_run:
                    client.add_label(issue_num, label)
                summary.labeled.append(issue_num)

            if plan.action in ("comment_and_label", "comment_only") and plan.comment_body:
                print(
                    f"{prefix}#{issue_num}: posting validation comment "
                    f"({plan.finding_count} issue(s), fingerprint {plan.fingerprint})"
                )
                if not dry_run:
                    client.create_comment(issue_num, plan.comment_body)
                summary.commented.append(issue_num)

        except GitHubAPIError as exc:
            logging.error("Failed to reconcile issue #%d: %s", issue_num, exc)
            summary.errors.append((issue_num, str(exc)))

    return summary


def format_step_summary(summary: ReconciliationSummary, *, label: str, dry_run: bool) -> str:
    mode = " (dry run)" if dry_run else ""
    lines = [
        f"## Nightly Metadata QA Reconciliation{mode}",
        "",
        "| Metric | Count |",
        "|--------|-------|",
        f"| Issues validated | {summary.checked_count} |",
        f"| Issues with true validation findings | {summary.issues_with_findings} |",
        f"| Added `{label}` label | {len(summary.labeled)} |",
        f"| Posted new/updated comments | {len(summary.commented)} |",
        f"| Remediated (removed `{label}`) | {len(summary.remediated)} |",
        f"| Unchanged | {len(summary.unchanged)} |",
        f"| API errors | {len(summary.errors)} |",
    ]
    if summary.commented:
        lines.append("")
        lines.append("Commented issues: " + ", ".join(f"#{n}" for n in summary.commented))
    if summary.remediated:
        lines.append("")
        lines.append("Remediated issues: " + ", ".join(f"#{n}" for n in summary.remediated))
    if summary.errors:
        lines.append("")
        lines.append("### Errors")
        for issue_num, msg in summary.errors:
            lines.append(f"- #{issue_num}: {msg}")
    return "\n".join(lines) + "\n"


def parse_args(args: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="curation-validation-report",
        description=(
            "Tag and comment on GitHub issues with true validation errors "
            "(excluding csv_validate_fields warnings) and remove the label when remediated."
        ),
    )
    parser.add_argument(
        "--repo",
        type=str,
        default=DEFAULT_REPO,
        help=f"GitHub repository in owner/repo format (default: {DEFAULT_REPO})",
    )
    parser.add_argument(
        "--input-csv",
        action="append",
        required=True,
        type=Path,
        dest="input_csvs",
        help="Validated input metadata CSV path (repeatable)",
    )
    parser.add_argument(
        "--report-dir",
        action="append",
        required=True,
        type=Path,
        dest="report_dirs",
        help="Directory containing csv_*.csv validation reports (repeatable)",
    )
    parser.add_argument(
        "--label",
        type=str,
        default=DEFAULT_LABEL,
        help=f"Label to add on errors and remove on remediation (default: '{DEFAULT_LABEL}')",
    )
    parser.add_argument(
        "--token",
        type=str,
        default=None,
        help="GitHub token (default: GITHUB_TOKEN env var)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Log planned label and comment updates without modifying GitHub issues",
    )
    return parser.parse_args(args)


def main(argv: Optional[list[str]] = None) -> int:
    sys.stdout.reconfigure(line_buffering=True)
    args = parse_args(argv)

    token = args.token or os.environ.get("GITHUB_TOKEN") or ""
    if not token.strip():
        print(
            "Error: GitHub token is required (pass --token or set GITHUB_TOKEN)",
            file=sys.stderr,
        )
        return 1

    try:
        with GitHubIssuesClient(repo=args.repo, token=token) as client:
            summary = reconcile_validation_issues(
                input_csvs=args.input_csvs,
                report_dirs=args.report_dirs,
                client=client,
                repo=args.repo,
                label=args.label,
                dry_run=args.dry_run,
            )
    except (ConfigurationError, GitHubAPIError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print(
        f"Summary: checked={summary.checked_count}, "
        f"with_findings={summary.issues_with_findings}, "
        f"labeled={len(summary.labeled)}, "
        f"commented={len(summary.commented)}, "
        f"remediated={len(summary.remediated)}, "
        f"unchanged={len(summary.unchanged)}, "
        f"errors={len(summary.errors)}"
    )

    step_summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary_path:
        with open(step_summary_path, "a", encoding="utf-8") as f:
            f.write(format_step_summary(summary, label=args.label, dry_run=args.dry_run))

    return 1 if summary.errors else 0


if __name__ == "__main__":
    sys.exit(main())
