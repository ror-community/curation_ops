"""Reconcile curation validation CSV reports with GitHub issue labels and comments.

Reads input metadata CSVs (to identify every issue validated in the current run)
and curation-validation CSV reports, filters out non-error warnings in
csv_validate_fields.csv and website rows in csv_leading_trailing.csv, and
reconciles GitHub issue state idempotently as github-actions[bot]:

- Only comments authored by the verified bot actor carrying the fixed
  validation marker are recognized, updated, or deduplicated; third-party
  comments are never edited or deleted.
- Issues with true validation errors receive the repair label (default
  "repair needed") and a single bot-authored validation comment, updated in
  place via PATCH when findings change and left untouched when unchanged.
- Validated issues that now pass with zero true errors have the repair label
  removed automatically, and any existing bot validation comment is updated in
  place to reflect that the issues are resolved.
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
import time
from typing import Any, Literal, Optional
from urllib.parse import parse_qs, quote, urlsplit

import requests

from curation_validation.core.exceptions import ConfigurationError, GitHubAPIError
from curation_validation.core.io import read_csv

DEFAULT_REPO = "ror-community/ror-updates"
DEFAULT_LABEL = "repair needed"
DEFAULT_GITHUB_API_URL = "https://api.github.com"
DEFAULT_TIMEOUT = 30.0
DEFAULT_USER_AGENT = "ror-curation-validation-reporter"

GITHUB_ACTIONS_BOT_LOGIN = "github-actions[bot]"
GITHUB_ACTIONS_BOT_ID = 41898282
VALIDATION_COMMENT_MARKER = "<!-- ror-validation-report:v1 -->"

_TRANSIENT_STATUSES = frozenset({500, 502, 503, 504})
_IGNORED_LEADING_TRAILING_FIELDS = frozenset({"links.type.website"})
_MAX_RATE_LIMIT_WAIT_SECONDS = 60.0
_MAX_PAGINATION_PAGES = 50
_ISSUE_URL_PATTERN = re.compile(
    r"^https?://github\.com/([^/]+/[^/]+)/issues/(\d+)/?$",
    re.IGNORECASE,
)
_NEXT_LINK_PATTERN = re.compile(r'<([^>]+)>;\s*rel="next"')

CommentActionType = Literal["none", "create", "update"]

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


def _normalize_lf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _positive_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        parsed = int(value.strip())
        return parsed if parsed > 0 else None
    return None


@dataclass(frozen=True)
class BotActorIdentity:
    """Verified GitHub actor identity used to authenticate bot marker comments."""

    login: str
    user_id: Optional[int] = None
    author_type: str = "Bot"

    def matches_comment(self, comment: dict[str, Any]) -> bool:
        user = comment.get("user")
        if not isinstance(user, dict):
            return False
        author_id = _positive_int(user.get("id"))
        if self.user_id is not None and author_id is not None:
            return self.user_id == author_id
        if not self.login.strip():
            return False
        author_type = str(user.get("type") or "")
        if self.author_type == "Bot" and author_type != "Bot":
            return False
        author_login = str(user.get("login") or "").strip().lower()
        return self.login.strip().lower() == author_login


DEFAULT_GHA_BOT = BotActorIdentity(
    login=GITHUB_ACTIONS_BOT_LOGIN,
    user_id=GITHUB_ACTIONS_BOT_ID,
    author_type="Bot",
)


@dataclass(frozen=True)
class IssueFinding:
    category: str
    message: str
    key: tuple[str, ...]


@dataclass(frozen=True)
class ReconciliationAction:
    issue_number: int
    add_label: bool = False
    remove_label: bool = False
    comment_action: CommentActionType = "none"
    target_comment_id: Optional[int] = None
    duplicate_comment_ids: tuple[int, ...] = ()
    comment_body: Optional[str] = None
    fingerprint: Optional[str] = None
    finding_count: int = 0

    @property
    def is_noop(self) -> bool:
        return (
            not self.add_label
            and not self.remove_label
            and self.comment_action == "none"
            and not self.duplicate_comment_ids
        )


@dataclass
class ReconciliationSummary:
    checked_count: int = 0
    issues_with_findings: int = 0
    labeled: list[int] = field(default_factory=list)
    comments_created: list[int] = field(default_factory=list)
    comments_updated: list[int] = field(default_factory=list)
    duplicate_comments_deleted: int = 0
    unchanged: list[int] = field(default_factory=list)
    remediated: list[int] = field(default_factory=list)
    skipped_closed: list[int] = field(default_factory=list)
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
        # Exclude row_number so issue ordering changes do not alter rendered comments.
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
        field_name = (row.get("field") or "").strip()
        if field_name.lower() in _IGNORED_LEADING_TRAILING_FIELDS:
            continue
        issue_num = parse_issue_number(row.get("issue_url", ""), expected_repo)
        if issue_num is None:
            continue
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
            # Exclude numeric probability so minor LLM score drift does not trigger edits.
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

        # Exclude numeric probability so minor LLM score drift does not trigger edits.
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

        other_label = (
            f"#{other_num} (**{info['other_name']}**)"
            if info["other_name"]
            else f"#{other_num}"
        )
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


def is_own_marker_comment(
    comment: dict[str, Any],
    bot_actor: BotActorIdentity = DEFAULT_GHA_BOT,
    marker: str = VALIDATION_COMMENT_MARKER,
) -> bool:
    """Return True only when a comment is authored by bot_actor and begins with marker."""
    if not bot_actor.matches_comment(comment):
        return False
    body_lf = _normalize_lf(str(comment.get("body") or ""))
    return body_lf.startswith(f"{marker}\n") or body_lf.strip() == marker


def find_own_marker_comments(
    comments: Sequence[dict[str, Any]],
    bot_actor: BotActorIdentity = DEFAULT_GHA_BOT,
    marker: str = VALIDATION_COMMENT_MARKER,
) -> list[dict[str, Any]]:
    """Return bot-authored marker comments ordered oldest-to-newest by comment ID."""
    matched = [
        c
        for c in comments
        if _positive_int(c.get("id")) is not None
        and is_own_marker_comment(c, bot_actor=bot_actor, marker=marker)
    ]
    matched.sort(key=lambda c: int(c["id"]))
    return matched


def format_issue_comment(
    findings: Sequence[IssueFinding],
    label: str = DEFAULT_LABEL,
    marker: str = VALIDATION_COMMENT_MARKER,
) -> str:
    """Render a deterministic markdown issue comment prefixed with the bot marker."""
    grouped: dict[str, list[IssueFinding]] = defaultdict(list)
    for finding in findings:
        grouped[finding.category].append(finding)

    ordered_categories = sorted(
        grouped.keys(),
        key=lambda c: (CATEGORY_ORDER.get(c, 99), c),
    )

    lines = [
        marker,
        "### Automated metadata QA validation issues",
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


def format_resolved_comment(
    label: str = DEFAULT_LABEL,
    marker: str = VALIDATION_COMMENT_MARKER,
) -> str:
    """Render the in-place update body when all previously reported issues are resolved."""
    return "\n".join(
        [
            marker,
            "### Automated metadata QA validation",
            "",
            "All previously reported metadata validation issues on this record are now "
            f"resolved, and the `{label}` label has been removed.",
        ]
    )


def plan_issue_action(
    issue_number: int,
    findings: Sequence[IssueFinding],
    has_label: bool,
    comments: Sequence[dict[str, Any]],
    *,
    bot_actor: BotActorIdentity = DEFAULT_GHA_BOT,
    label: str = DEFAULT_LABEL,
    marker: str = VALIDATION_COMMENT_MARKER,
) -> ReconciliationAction:
    """Decide the idempotent label and in-place bot-comment actions for one issue."""
    own_comments = find_own_marker_comments(comments, bot_actor=bot_actor, marker=marker)

    if not findings:
        if not has_label:
            return ReconciliationAction(issue_number=issue_number)

        if not own_comments:
            return ReconciliationAction(
                issue_number=issue_number,
                remove_label=True,
            )

        keeper = own_comments[-1]
        keeper_id = int(keeper["id"])
        duplicate_ids = tuple(int(c["id"]) for c in own_comments[:-1])
        resolved_body = format_resolved_comment(label=label, marker=marker)
        needs_update = _normalize_lf(str(keeper.get("body") or "")) != _normalize_lf(resolved_body)
        return ReconciliationAction(
            issue_number=issue_number,
            remove_label=True,
            comment_action="update" if needs_update else "none",
            target_comment_id=keeper_id if needs_update else None,
            duplicate_comment_ids=duplicate_ids,
            comment_body=resolved_body if needs_update else None,
        )

    fingerprint = compute_fingerprint(findings)
    desired_body = format_issue_comment(findings, label=label, marker=marker)
    add_label = not has_label

    if not own_comments:
        return ReconciliationAction(
            issue_number=issue_number,
            add_label=add_label,
            comment_action="create",
            comment_body=desired_body,
            fingerprint=fingerprint,
            finding_count=len(findings),
        )

    keeper = own_comments[-1]
    keeper_id = int(keeper["id"])
    duplicate_ids = tuple(int(c["id"]) for c in own_comments[:-1])
    needs_update = _normalize_lf(str(keeper.get("body") or "")) != _normalize_lf(desired_body)
    return ReconciliationAction(
        issue_number=issue_number,
        add_label=add_label,
        comment_action="update" if needs_update else "none",
        target_comment_id=keeper_id if needs_update else None,
        duplicate_comment_ids=duplicate_ids,
        comment_body=desired_body if needs_update else None,
        fingerprint=fingerprint,
        finding_count=len(findings),
    )


def _is_rate_limit_response(response: requests.Response) -> bool:
    if response.status_code == 429:
        return True
    if response.status_code != 403:
        return False
    if (response.headers.get("X-RateLimit-Remaining") or "").strip() == "0":
        return True
    text_lower = response.text.lower()
    return "rate limit" in text_lower or "abuse detection" in text_lower


def _redact_secret(text: str, secret: str) -> str:
    if secret and secret in text:
        return text.replace(secret, "[REDACTED]")
    return text


def _issue_label_names(issue_data: dict[str, Any]) -> set[str]:
    labels: set[str] = set()
    for item in issue_data.get("labels") or ():
        if isinstance(item, dict) and isinstance(item.get("name"), str):
            labels.add(item["name"])
        elif isinstance(item, str):
            labels.add(item)
    return labels


class GitHubIssuesClient:
    """Minimal REST client for reconciling labels and bot-authored comments on GitHub issues."""

    def __init__(
        self,
        repo: str,
        token: str,
        *,
        base_url: Optional[str] = None,
        timeout: float = DEFAULT_TIMEOUT,
        session: Optional[requests.Session] = None,
        bot_actor_login: Optional[str] = None,
        bot_actor_id: Optional[int] = None,
        min_write_interval_seconds: float = 1.0,
        retry_base_seconds: float = 1.0,
    ):
        if not repo or "/" not in repo:
            raise ConfigurationError(f"Invalid GitHub repository '{repo}'; expected 'owner/repo'")
        if not token or not token.strip():
            raise ConfigurationError("GitHub token is required (pass --token or set GITHUB_TOKEN)")
        if bot_actor_id is not None and bot_actor_id <= 0:
            raise ConfigurationError(f"bot_actor_id must be > 0, got {bot_actor_id}")

        self.repo = repo.strip()
        self.token = token.strip()
        self.base_url = (
            base_url or os.environ.get("GITHUB_API_URL") or DEFAULT_GITHUB_API_URL
        ).rstrip("/")
        self._base_parts = urlsplit(self.base_url)
        self.timeout = timeout
        self._owns_session = session is None
        self._session = session or requests.Session()
        self._min_write_interval_seconds = max(0.0, min_write_interval_seconds)
        self._retry_base_seconds = max(0.0, retry_base_seconds)
        self._last_write_monotonic = 0.0

        cleaned_login = (bot_actor_login or "").strip()
        self._should_probe_user = False
        if cleaned_login or bot_actor_id is not None:
            inferred_type = (
                "Bot"
                if (not cleaned_login or cleaned_login.lower().endswith("[bot]"))
                else "User"
            )
            self._bot_actor = BotActorIdentity(
                login=cleaned_login,
                user_id=bot_actor_id,
                author_type=inferred_type,
            )
        else:
            self._bot_actor = DEFAULT_GHA_BOT
            # Outside Actions, a non-installation (non-ghs_) token resolves its actor via GET /user.
            in_actions = os.environ.get("GITHUB_ACTIONS", "").lower() == "true"
            self._should_probe_user = not in_actions and not self.token.startswith("ghs_")

    @property
    def bot_actor(self) -> BotActorIdentity:
        return self._bot_actor

    def _resolve_pat_bot_actor(self) -> None:
        try:
            response = self._request(
                "GET",
                f"{self.base_url}/user",
                allow_404=True,
                retry_transient=False,
                max_attempts=1,
            )
        except GitHubAPIError:
            return
        if response.status_code != 200:
            return
        try:
            data = response.json()
        except ValueError:
            return
        if isinstance(data, dict) and (login := str(data.get("login") or "").strip()):
            raw_type = str(data.get("type") or "User")
            author_type = raw_type if raw_type in {"User", "Bot", "Organization"} else "User"
            self._bot_actor = BotActorIdentity(
                login=login,
                user_id=_positive_int(data.get("id")),
                author_type=author_type,
            )

    def close(self) -> None:
        if self._owns_session:
            self._session.close()

    def __enter__(self) -> "GitHubIssuesClient":
        if self._should_probe_user:
            self._resolve_pat_bot_actor()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": DEFAULT_USER_AGENT,
        }

    def _pace_write(self) -> None:
        if self._min_write_interval_seconds <= 0:
            return
        elapsed = time.monotonic() - self._last_write_monotonic
        if self._last_write_monotonic > 0 and elapsed < self._min_write_interval_seconds:
            time.sleep(self._min_write_interval_seconds - elapsed)
        self._last_write_monotonic = time.monotonic()

    def _retry_delay(self, response: requests.Response, attempt: int) -> float:
        retry_after = (response.headers.get("Retry-After") or "").strip()
        remaining = (response.headers.get("X-RateLimit-Remaining") or "").strip()
        reset_raw = (response.headers.get("X-RateLimit-Reset") or "").strip()
        if retry_after.isdigit():
            wait = float(int(retry_after))
        elif remaining == "0" and reset_raw.isdigit():
            wait = max(1.0, float(int(reset_raw) - int(time.time()) + 1))
        else:
            wait = self._retry_base_seconds * (2 ** attempt)
        return min(wait, _MAX_RATE_LIMIT_WAIT_SECONDS)

    def _validate_same_origin(self, url: str) -> None:
        parts = urlsplit(url)
        if (
            parts.scheme.lower() != self._base_parts.scheme.lower()
            or parts.netloc.lower() != self._base_parts.netloc.lower()
        ):
            raise GitHubAPIError(f"Refusing off-origin GitHub API URL: {url}")

    def _request(
        self,
        method: str,
        url: str,
        *,
        params: Optional[dict[str, Any]] = None,
        json_body: Any = None,
        allow_404: bool = False,
        is_write: bool = False,
        retry_transient: Optional[bool] = None,
        max_attempts: int = 4,
    ) -> requests.Response:
        self._validate_same_origin(url)
        method_upper = method.upper()
        idempotent = method_upper in {"GET", "PATCH", "PUT", "DELETE"}
        can_retry = idempotent if retry_transient is None else retry_transient

        for attempt in range(max_attempts):
            has_retry_left = attempt + 1 < max_attempts
            if is_write:
                self._pace_write()
            try:
                response = self._session.request(
                    method_upper,
                    url,
                    headers=self._headers(),
                    params=params,
                    json=json_body,
                    timeout=self.timeout,
                    allow_redirects=False,
                )
            except requests.RequestException as exc:
                if can_retry and has_retry_left:
                    if self._retry_base_seconds > 0:
                        time.sleep(self._retry_base_seconds * (2 ** attempt))
                    continue
                raise GitHubAPIError(
                    _redact_secret(f"GitHub API request failed: {exc}", self.token)
                ) from exc

            if _is_rate_limit_response(response):
                if has_retry_left:
                    delay = self._retry_delay(response, attempt)
                    if delay > 0:
                        time.sleep(delay)
                    continue

            if allow_404 and response.status_code == 404:
                return response

            if can_retry and response.status_code in _TRANSIENT_STATUSES and has_retry_left:
                delay = self._retry_delay(response, attempt)
                if delay > 0:
                    time.sleep(delay)
                continue

            if response.status_code >= 300:
                try:
                    body = response.json()
                    detail = body.get("message", str(body)) if isinstance(body, dict) else str(body)
                except ValueError:
                    detail = response.text.strip() or f"HTTP {response.status_code}"
                msg = f"GitHub API {method_upper} {url} returned HTTP {response.status_code}: {detail}"
                raise GitHubAPIError(
                    _redact_secret(msg, self.token),
                    status_code=response.status_code,
                )
            return response

        raise GitHubAPIError(f"GitHub API {method_upper} {url} exhausted retries")

    def _parse_next_link(self, link_header: str, *, current_page: int) -> Optional[tuple[str, int]]:
        match = _NEXT_LINK_PATTERN.search(link_header)
        if not match:
            return None
        next_url = match.group(1).strip()
        self._validate_same_origin(next_url)
        page_vals = parse_qs(urlsplit(next_url).query, keep_blank_values=False).get("page")
        if page_vals:
            if len(page_vals) != 1 or not page_vals[0].isdigit():
                raise GitHubAPIError(f"Invalid page parameter in Link rel='next': {next_url}")
            next_page = int(page_vals[0])
            if next_page <= current_page:
                raise GitHubAPIError(
                    f"Non-monotonic pagination Link rel='next' page {next_page} <= {current_page}"
                )
            return next_url, next_page
        return next_url, current_page + 1

    def _get_paginated(self, url: str, params: Optional[dict[str, Any]] = None) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        next_url: Optional[str] = url
        next_params = params
        current_page = 1
        seen_urls: set[str] = set()

        for _ in range(_MAX_PAGINATION_PAGES):
            if not next_url:
                break
            if next_url in seen_urls:
                raise GitHubAPIError(f"Pagination loop detected for {next_url}")
            seen_urls.add(next_url)

            response = self._request("GET", next_url, params=next_params)
            next_params = None
            data = response.json()
            if not isinstance(data, list):
                raise GitHubAPIError(f"Expected list response from {next_url}")
            items.extend(data)

            next_info = self._parse_next_link(
                response.headers.get("Link", ""),
                current_page=current_page,
            )
            if next_info is None:
                break
            next_url, current_page = next_info
        return items

    def get_issue(self, issue_number: int) -> dict[str, Any]:
        url = f"{self.base_url}/repos/{self.repo}/issues/{issue_number}"
        data = self._request("GET", url).json()
        if not isinstance(data, dict):
            raise GitHubAPIError(f"Expected object response from {url}")
        return data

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
        self._request(
            "POST",
            url,
            json_body={"labels": [label]},
            is_write=True,
            retry_transient=True,
        )

    def remove_label(self, issue_number: int, label: str) -> None:
        encoded = quote(label, safe="")
        url = f"{self.base_url}/repos/{self.repo}/issues/{issue_number}/labels/{encoded}"
        self._request("DELETE", url, allow_404=True, is_write=True)

    def create_comment(self, issue_number: int, body: str) -> None:
        url = f"{self.base_url}/repos/{self.repo}/issues/{issue_number}/comments"
        self._request(
            "POST",
            url,
            json_body={"body": body},
            is_write=True,
            retry_transient=False,
            max_attempts=4,
        )

    def update_comment(self, comment_id: int, body: str) -> None:
        url = f"{self.base_url}/repos/{self.repo}/issues/comments/{comment_id}"
        self._request("PATCH", url, json_body={"body": body}, is_write=True)

    def delete_comment(self, comment_id: int) -> None:
        url = f"{self.base_url}/repos/{self.repo}/issues/comments/{comment_id}"
        self._request("DELETE", url, allow_404=True, is_write=True)

    def create_marker_comment_safely(
        self,
        issue_number: int,
        body: str,
        *,
        marker: str = VALIDATION_COMMENT_MARKER,
        max_attempts: int = 3,
    ) -> Literal["created", "updated", "unchanged"]:
        """Post a bot marker comment without double-posting on transient POST failures."""
        for attempt in range(max_attempts):
            try:
                self.create_comment(issue_number, body)
                return "created"
            except GitHubAPIError as exc:
                if exc.status_code is not None and exc.status_code not in _TRANSIENT_STATUSES:
                    raise
                # Re-fetch comments before retrying so an already-landed POST becomes a PATCH.
                refreshed = self.list_issue_comments(issue_number)
                landed = find_own_marker_comments(
                    refreshed,
                    bot_actor=self.bot_actor,
                    marker=marker,
                )
                if landed:
                    keeper = landed[-1]
                    for dup in landed[:-1]:
                        self.delete_comment(int(dup["id"]))
                    if _normalize_lf(str(keeper.get("body") or "")) != _normalize_lf(body):
                        self.update_comment(int(keeper["id"]), body)
                        return "updated"
                    return "unchanged"
                if attempt + 1 >= max_attempts:
                    raise
                if self._retry_base_seconds > 0:
                    time.sleep(self._retry_base_seconds * (2 ** attempt))
        raise GitHubAPIError(f"Failed to post validation comment on issue #{issue_number}")


def reconcile_validation_issues(
    *,
    input_csvs: Sequence[Path],
    report_dirs: Sequence[Path],
    client: GitHubIssuesClient,
    repo: str = DEFAULT_REPO,
    label: str = DEFAULT_LABEL,
    dry_run: bool = False,
) -> ReconciliationSummary:
    """Reconcile validation reports with GitHub issue labels and in-place bot comments."""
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
    bot_actor = client.bot_actor

    for issue_num in all_issues:
        findings = findings_by_issue.get(issue_num, [])
        has_label = issue_num in currently_labeled

        # Skip clean issues that are unlabeled or were not validated in this run.
        if not findings and (not has_label or issue_num not in checked_issues):
            summary.unchanged.append(issue_num)
            continue

        try:
            if findings:
                issue_data = client.get_issue(issue_num)
                state = str(issue_data.get("state") or "open").lower()
                if state != "open":
                    print(f"{prefix}#{issue_num}: skipping closed issue (state={state})")
                    summary.skipped_closed.append(issue_num)
                    continue
                has_label = label in _issue_label_names(issue_data)

            comments = client.list_issue_comments(issue_num)
            plan = plan_issue_action(
                issue_number=issue_num,
                findings=findings,
                has_label=has_label,
                comments=comments,
                bot_actor=bot_actor,
                label=label,
            )

            if plan.is_noop:
                summary.unchanged.append(issue_num)
                continue

            # Reconcile bot comments first so partial failures leave label state retriable.
            for dup_id in plan.duplicate_comment_ids:
                print(f"{prefix}#{issue_num}: deleting duplicate bot comment #{dup_id}")
                if not dry_run:
                    client.delete_comment(dup_id)
                summary.duplicate_comments_deleted += 1

            if plan.comment_action == "create" and plan.comment_body:
                print(
                    f"{prefix}#{issue_num}: creating validation comment "
                    f"({plan.finding_count} issue(s), fingerprint {plan.fingerprint})"
                )
                if not dry_run:
                    outcome = client.create_marker_comment_safely(issue_num, plan.comment_body)
                    if outcome == "updated":
                        summary.comments_updated.append(issue_num)
                    else:
                        summary.comments_created.append(issue_num)
                else:
                    summary.comments_created.append(issue_num)
            elif (
                plan.comment_action == "update"
                and plan.target_comment_id is not None
                and plan.comment_body
            ):
                reason = (
                    "marking resolved"
                    if plan.remove_label
                    else f"{plan.finding_count} issue(s), fingerprint {plan.fingerprint}"
                )
                print(
                    f"{prefix}#{issue_num}: updating bot comment #{plan.target_comment_id} "
                    f"in place ({reason})"
                )
                if not dry_run:
                    client.update_comment(plan.target_comment_id, plan.comment_body)
                summary.comments_updated.append(issue_num)

            if plan.add_label:
                print(
                    f"{prefix}#{issue_num}: adding label '{label}' "
                    f"({plan.finding_count} issue(s), fingerprint {plan.fingerprint})"
                )
                if not dry_run:
                    client.add_label(issue_num, label)
                summary.labeled.append(issue_num)

            if plan.remove_label:
                print(f"{prefix}#{issue_num}: remediated -> removing label '{label}'")
                if not dry_run:
                    client.remove_label(issue_num, label)
                summary.remediated.append(issue_num)

        except GitHubAPIError as exc:
            logging.error("Failed to reconcile issue #%d: %s", issue_num, exc)
            summary.errors.append((issue_num, str(exc)))

    return summary


def format_step_summary(summary: ReconciliationSummary, *, label: str, dry_run: bool) -> str:
    mode = " (dry run)" if dry_run else ""
    lines = [
        f"## Nightly metadata QA reconciliation{mode}",
        "",
        "| Metric | Count |",
        "|--------|-------|",
        f"| Issues validated | {summary.checked_count} |",
        f"| Issues with true validation findings | {summary.issues_with_findings} |",
        f"| Added `{label}` label | {len(summary.labeled)} |",
        f"| Created bot comments | {len(summary.comments_created)} |",
        f"| Updated bot comments in place | {len(summary.comments_updated)} |",
        f"| Duplicate bot comments removed | {summary.duplicate_comments_deleted} |",
        f"| Remediated (removed `{label}`) | {len(summary.remediated)} |",
        f"| Skipped closed issues | {len(summary.skipped_closed)} |",
        f"| Unchanged | {len(summary.unchanged)} |",
        f"| API errors | {len(summary.errors)} |",
    ]
    if summary.comments_created:
        lines.append("")
        lines.append(
            "Created comments on: " + ", ".join(f"#{n}" for n in summary.comments_created)
        )
    if summary.comments_updated:
        lines.append("")
        lines.append(
            "Updated comments on: " + ", ".join(f"#{n}" for n in summary.comments_updated)
        )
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
            "Tag and manage in-place github-actions[bot] comments on GitHub issues with true "
            "validation errors (excluding csv_validate_fields warnings) and remove the label "
            "when remediated."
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
        help="GitHub token (default: GITHUB_TOKEN or GH_TOKEN env var)",
    )
    parser.add_argument(
        "--bot-login",
        type=str,
        default=None,
        help=(
            "Expected bot actor login for comment authentication "
            f"(default: {GITHUB_ACTIONS_BOT_LOGIN} in Actions, or resolved via GET /user)"
        ),
    )
    parser.add_argument(
        "--bot-id",
        type=int,
        default=None,
        help="Expected numeric GitHub user ID for comment authentication",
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

    token = args.token or os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""
    if not token.strip():
        print(
            "Error: GitHub token is required (pass --token or set GITHUB_TOKEN)",
            file=sys.stderr,
        )
        return 1

    bot_login = args.bot_login or os.environ.get("BOT_ACTOR_LOGIN") or None
    bot_id = args.bot_id
    if bot_id is None and (raw_bot_id := (os.environ.get("BOT_ACTOR_ID") or "").strip()):
        bot_id = _positive_int(raw_bot_id)
        if bot_id is None:
            print(f"Error: BOT_ACTOR_ID must be a positive integer, got '{raw_bot_id}'", file=sys.stderr)
            return 1

    try:
        with GitHubIssuesClient(
            repo=args.repo,
            token=token,
            bot_actor_login=bot_login,
            bot_actor_id=bot_id,
        ) as client:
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
        f"comments_created={len(summary.comments_created)}, "
        f"comments_updated={len(summary.comments_updated)}, "
        f"duplicates_deleted={summary.duplicate_comments_deleted}, "
        f"remediated={len(summary.remediated)}, "
        f"skipped_closed={len(summary.skipped_closed)}, "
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
