import csv
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import requests

from curation_validation.core.exceptions import ConfigurationError, GitHubAPIError
from curation_validation.report_issues import (
    DEFAULT_GHA_BOT,
    DEFAULT_LABEL,
    DEFAULT_REPO,
    GITHUB_ACTIONS_BOT_ID,
    GITHUB_ACTIONS_BOT_LOGIN,
    VALIDATION_COMMENT_MARKER,
    BotActorIdentity,
    GitHubIssuesClient,
    IssueFinding,
    collect_findings,
    compute_fingerprint,
    find_own_marker_comments,
    format_issue_comment,
    format_resolved_comment,
    format_step_summary,
    is_own_marker_comment,
    load_checked_issues,
    main,
    parse_args,
    parse_issue_number,
    parse_report_file,
    plan_issue_action,
    reconcile_validation_issues,
)


def _write_csv(path: Path, fieldnames: list[str], rows: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    return path


def _mock_response(status_code=200, json_body=None, headers=None, text=""):
    resp = MagicMock(spec=requests.Response)
    resp.status_code = status_code
    resp.headers = headers or {}
    resp.text = text
    if json_body is not None:
        resp.json.return_value = json_body
    else:
        resp.json.side_effect = ValueError("not json")
    return resp


def _bot_comment(comment_id: int, body: str) -> dict:
    return {
        "id": comment_id,
        "body": body,
        "user": {
            "login": GITHUB_ACTIONS_BOT_LOGIN,
            "id": GITHUB_ACTIONS_BOT_ID,
            "type": "Bot",
        },
    }


def _user_comment(comment_id: int, body: str, login: str = "someone", user_id: int = 99999) -> dict:
    return {
        "id": comment_id,
        "body": body,
        "user": {
            "login": login,
            "id": user_id,
            "type": "User",
        },
    }


class FakeGitHubClient:
    """Stateful in-memory GitHubIssuesClient double for reconciliation tests."""

    def __init__(
        self,
        *,
        labeled_issues: set[int] | None = None,
        closed_issues: set[int] | None = None,
        comments_by_issue: dict[int, list[dict]] | None = None,
        fail_on_issue: set[int] | None = None,
        fail_on_comment_update: set[int] | None = None,
        bot_actor: BotActorIdentity = DEFAULT_GHA_BOT,
    ):
        self.bot_actor = bot_actor
        self.labeled_issues: set[int] = set(labeled_issues or ())
        self.closed_issues: set[int] = set(closed_issues or ())
        self.comments_by_issue: dict[int, list[dict]] = {
            k: [dict(c) for c in v] for k, v in (comments_by_issue or {}).items()
        }
        self.fail_on_issue: set[int] = set(fail_on_issue or ())
        self.fail_on_comment_update: set[int] = set(fail_on_comment_update or ())
        self.comment_fetches: list[int] = []
        self.labels_added: list[tuple[int, str]] = []
        self.labels_removed: list[tuple[int, str]] = []
        self.comments_created: list[tuple[int, str]] = []
        self.comments_updated: list[tuple[int, str]] = []
        self.comments_deleted: list[int] = []
        self._next_comment_id = 1000

    def get_issue(self, issue_number: int) -> dict:
        if issue_number in self.fail_on_issue:
            raise GitHubAPIError("boom", status_code=500)
        labels = [{"name": DEFAULT_LABEL}] if issue_number in self.labeled_issues else []
        state = "closed" if issue_number in self.closed_issues else "open"
        return {"number": issue_number, "state": state, "labels": labels}

    def list_open_issues_with_label(self, label: str) -> set[int]:
        return {n for n in self.labeled_issues if n not in self.closed_issues}

    def list_issue_comments(self, issue_number: int) -> list[dict]:
        self.comment_fetches.append(issue_number)
        if issue_number in self.fail_on_issue:
            raise GitHubAPIError("boom", status_code=500)
        return [dict(c) for c in self.comments_by_issue.get(issue_number, [])]

    def add_label(self, issue_number: int, label: str) -> None:
        if issue_number in self.fail_on_issue:
            raise GitHubAPIError("boom", status_code=500)
        self.labels_added.append((issue_number, label))
        self.labeled_issues.add(issue_number)

    def remove_label(self, issue_number: int, label: str) -> None:
        if issue_number in self.fail_on_issue:
            raise GitHubAPIError("boom", status_code=500)
        self.labels_removed.append((issue_number, label))
        self.labeled_issues.discard(issue_number)

    def create_marker_comment_safely(self, issue_number: int, body: str) -> str:
        if issue_number in self.fail_on_issue:
            raise GitHubAPIError("boom", status_code=500)
        self._next_comment_id += 1
        comment_id = self._next_comment_id
        self.comments_created.append((issue_number, body))
        self.comments_by_issue.setdefault(issue_number, []).append(_bot_comment(comment_id, body))
        return "created"

    def update_comment(self, comment_id: int, body: str) -> None:
        if comment_id in self.fail_on_comment_update:
            raise GitHubAPIError("update failed", status_code=500)
        self.comments_updated.append((comment_id, body))
        for comments in self.comments_by_issue.values():
            for comment in comments:
                if comment.get("id") == comment_id:
                    comment["body"] = body
                    return

    def delete_comment(self, comment_id: int) -> None:
        self.comments_deleted.append(comment_id)
        for issue_num, comments in self.comments_by_issue.items():
            self.comments_by_issue[issue_num] = [
                c for c in comments if c.get("id") != comment_id
            ]


class TestParseIssueNumber:
    def test_parses_standard_url(self):
        assert parse_issue_number(
            "https://github.com/ror-community/ror-updates/issues/45123",
            expected_repo="ror-community/ror-updates",
        ) == 45123

    def test_handles_trailing_slash_and_case(self):
        assert parse_issue_number(
            "https://github.com/ROR-Community/ROR-Updates/issues/42/",
            expected_repo="ror-community/ror-updates",
        ) == 42

    def test_rejects_mismatched_repo_or_invalid_url(self):
        assert parse_issue_number(
            "https://github.com/other/repo/issues/42",
            expected_repo="ror-community/ror-updates",
        ) is None
        assert parse_issue_number("not-a-url") is None
        assert parse_issue_number("") is None


class TestReportParsers:
    def test_validate_fields_excludes_warnings_and_keeps_errors(self, tmp_path):
        report = _write_csv(
            tmp_path / "csv_validate_fields.csv",
            ["issue_url", "ror_id", "error_warning"],
            [
                {
                    "issue_url": "https://github.com/ror-community/ror-updates/issues/101",
                    "ror_id": "",
                    "error_warning": "Warning in 'FiR.mt*en': Potential invalid value(s)",
                },
                {
                    "issue_url": "https://github.com/ror-community/ror-updates/issues/102",
                    "ror_id": "",
                    "error_warning": "Warning in 'city': no city in record",
                },
                {
                    "issue_url": "https://github.com/ror-community/ror-updates/issues/103",
                    "ror_id": "",
                    "error_warning": "Error in 'links': Invalid URL(s) - bad.example",
                },
                {
                    "issue_url": "https://github.com/ror-community/ror-updates/issues/104",
                    "ror_id": "https://ror.org/012345678",
                    "error_warning": "Invalid change type: 'swap' in field 'status'.",
                },
            ],
        )

        parsed = parse_report_file(report, expected_repo=DEFAULT_REPO)

        assert set(parsed.keys()) == {103, 104}
        assert parsed[103][0].category == "Field validation"
        assert "Invalid URL(s)" in parsed[103][0].message
        assert "Invalid change type" in parsed[104][0].message

    def test_input_file_structure_ignores_row_number_and_encoding_warning(self, tmp_path):
        report_a = _write_csv(
            tmp_path / "a" / "csv_input_file_structure.csv",
            ["issue_url", "row_number", "error_type", "field", "value", "message"],
            [
                {
                    "issue_url": "",
                    "row_number": "0",
                    "error_type": "encoding_warning",
                    "field": "",
                    "value": "latin-1",
                    "message": "Encoding warning",
                },
                {
                    "issue_url": "https://github.com/ror-community/ror-updates/issues/201",
                    "row_number": "2",
                    "error_type": "missing_required",
                    "field": "status",
                    "value": "",
                    "message": "Required field 'status' is empty",
                },
            ],
        )
        report_b = _write_csv(
            tmp_path / "b" / "csv_input_file_structure.csv",
            ["issue_url", "row_number", "error_type", "field", "value", "message"],
            [
                {
                    "issue_url": "https://github.com/ror-community/ror-updates/issues/201",
                    "row_number": "17",
                    "error_type": "missing_required",
                    "field": "status",
                    "value": "",
                    "message": "Required field 'status' is empty",
                },
            ],
        )

        parsed_a = parse_report_file(report_a, expected_repo=DEFAULT_REPO)
        parsed_b = parse_report_file(report_b, expected_repo=DEFAULT_REPO)

        assert set(parsed_a.keys()) == {201}
        assert format_issue_comment(parsed_a[201]) == format_issue_comment(parsed_b[201])

    def test_production_duplicates_comment_ignores_probability_drift(self, tmp_path):
        fields = [
            "issue_url", "input_id", "input_display_name", "matched_ror_id",
            "matched_display_name", "match_type", "matched_input_name",
            "matched_ror_name", "match_ratio", "input_url", "matched_url",
            "duplicate_probability",
        ]
        base_row = {
            "issue_url": "https://github.com/ror-community/ror-updates/issues/301",
            "input_id": "",
            "input_display_name": "Harvard University*en",
            "matched_ror_id": "https://ror.org/03vek6s52",
            "matched_display_name": "Harvard University",
            "match_type": "name+url",
            "matched_input_name": "Harvard University*en",
            "matched_ror_name": "Harvard University",
            "match_ratio": "100",
            "input_url": "https://harvard.edu",
            "matched_url": "https://www.harvard.edu",
            "duplicate_probability": "0.99",
        }
        r1 = _write_csv(tmp_path / "r1" / "csv_production_duplicates.csv", fields, [base_row])
        r2 = _write_csv(
            tmp_path / "r2" / "csv_production_duplicates.csv",
            fields,
            [{**base_row, "duplicate_probability": "0.96"}],
        )

        f1 = parse_report_file(r1, DEFAULT_REPO)[301]
        f2 = parse_report_file(r2, DEFAULT_REPO)[301]

        assert compute_fingerprint(f1) == compute_fingerprint(f2)
        assert format_issue_comment(f1) == format_issue_comment(f2)
        assert "Harvard University" in f1[0].message
        assert "https://ror.org/03vek6s52" in f1[0].message

    def test_address_discrepancies_comment_ignores_probability_drift(self, tmp_path):
        fields = [
            "issue_url", "ror_display_name", "ror_id", "geonames_id",
            "csv_city", "csv_country", "geonames_city", "geonames_country",
            "issue", "discrepancy_probability",
        ]
        row = {
            "issue_url": "https://github.com/ror-community/ror-updates/issues/401",
            "ror_display_name": "Test Org",
            "ror_id": "",
            "geonames_id": "4931972",
            "csv_city": "Chicago",
            "csv_country": "United States",
            "geonames_city": "Cambridge",
            "geonames_country": "United States",
            "issue": "city mismatch",
            "discrepancy_probability": "0.99",
        }
        r1 = _write_csv(tmp_path / "a1" / "csv_address_discrepancies.csv", fields, [row])
        r2 = _write_csv(
            tmp_path / "a2" / "csv_address_discrepancies.csv",
            fields,
            [{**row, "discrepancy_probability": "0.92"}],
        )

        f1 = parse_report_file(r1, DEFAULT_REPO)[401]
        f2 = parse_report_file(r2, DEFAULT_REPO)[401]
        assert format_issue_comment(f1) == format_issue_comment(f2)

    def test_in_release_duplicates_tags_both_issues_and_merges_match_types(self, tmp_path):
        fields = [
            "record1_issue_url", "record2_issue_url", "record1_display_name",
            "record1_url", "record2_display_name", "record2_url",
            "match_type", "similarity_score", "duplicate_probability",
        ]
        report = _write_csv(
            tmp_path / "csv_in_release_duplicates.csv",
            fields,
            [
                {
                    "record1_issue_url": "https://github.com/ror-community/ror-updates/issues/501",
                    "record2_issue_url": "https://github.com/ror-community/ror-updates/issues/502",
                    "record1_display_name": "Cascadia Institute*en",
                    "record1_url": "https://cascadia.example.org",
                    "record2_display_name": "Cascadia Institute*en",
                    "record2_url": "https://www.cascadia.example.org",
                    "match_type": "url",
                    "similarity_score": "100",
                    "duplicate_probability": "1.0",
                },
                {
                    "record1_issue_url": "https://github.com/ror-community/ror-updates/issues/501",
                    "record2_issue_url": "https://github.com/ror-community/ror-updates/issues/502",
                    "record1_display_name": "Cascadia Institute*en",
                    "record1_url": "https://cascadia.example.org",
                    "record2_display_name": "Cascadia Institute*en",
                    "record2_url": "https://www.cascadia.example.org",
                    "match_type": "name_exact",
                    "similarity_score": "100",
                    "duplicate_probability": "1.0",
                },
            ],
        )

        parsed = parse_report_file(report, DEFAULT_REPO)

        assert set(parsed.keys()) == {501, 502}
        assert len(parsed[501]) == 1
        assert len(parsed[502]) == 1
        assert "#502" in parsed[501][0].message
        assert "website URL and exact name" in parsed[501][0].message
        assert "#501" in parsed[502][0].message

    def test_other_report_parsers_and_deduplication(self, tmp_path):
        _write_csv(
            tmp_path / "csv_duplicate_domains.csv",
            ["issue_url", "ror_display_name", "ror_id", "data_dump_id",
             "data_dump_ror_display_name", "input_domain", "data_dump_domain"],
            [{
                "issue_url": "https://github.com/ror-community/ror-updates/issues/601",
                "ror_display_name": "Org A",
                "ror_id": "",
                "data_dump_id": "https://ror.org/01",
                "data_dump_ror_display_name": "Existing Org",
                "input_domain": "example.edu",
                "data_dump_domain": "example.edu",
            }],
        )
        _write_csv(
            tmp_path / "csv_duplicate_external_ids.csv",
            ["issue_url", "id", "ror_display_name", "data_dump_id",
             "data_dump_ror_display_name", "overlapping_external_id"],
            [{
                "issue_url": "https://github.com/ror-community/ror-updates/issues/601",
                "id": "",
                "ror_display_name": "Org A",
                "data_dump_id": "https://ror.org/02",
                "data_dump_ror_display_name": "Other Org",
                "overlapping_external_id": "Q12345",
            }],
        )
        _write_csv(
            tmp_path / "csv_leading_trailing.csv",
            ["issue_url", "record_id", "field", "value", "issue"],
            [
                {
                    "issue_url": "https://github.com/ror-community/ror-updates/issues/601",
                    "record_id": "",
                    "field": "links.type.website",
                    "value": "https://example.edu/",
                    "issue": "trailing",
                },
                {
                    "issue_url": "https://github.com/ror-community/ror-updates/issues/601",
                    "record_id": "",
                    "field": "domains",
                    "value": ".example.edu",
                    "issue": "leading",
                },
            ],
        )
        _write_csv(
            tmp_path / "csv_unprintable_chars.csv",
            ["issue_url", "record_id", "field", "value", "unprintable_chars"],
            [{
                "issue_url": "https://github.com/ror-community/ror-updates/issues/601",
                "record_id": "",
                "field": "names.types.ror_display",
                "value": "Bad\x00Name",
                "unprintable_chars": "'\\x00'",
            }],
        )
        _write_csv(
            tmp_path / "csv_duplicate_values.csv",
            ["issue_url", "record_id", "value", "field1", "field2"],
            [{
                "issue_url": "https://github.com/ror-community/ror-updates/issues/601",
                "record_id": "",
                "value": "Same",
                "field1": "names.types.alias",
                "field2": "names.types.acronym",
            }],
        )

        collected = collect_findings([tmp_path], expected_repo=DEFAULT_REPO)
        categories = [f.category for f in collected[601]]
        assert categories == [
            "Unprintable characters",
            "Leading/trailing whitespace or punctuation",
            "Duplicate field values",
            "Duplicate external IDs",
            "Duplicate domains",
        ]
        lt_findings = [
            f for f in collected[601]
            if f.category == "Leading/trailing whitespace or punctuation"
        ]
        assert len(lt_findings) == 1
        assert "`domains`" in lt_findings[0].message

    def test_leading_trailing_excludes_websites_and_keeps_other_fields(self, tmp_path):
        report = _write_csv(
            tmp_path / "csv_leading_trailing.csv",
            ["issue_url", "record_id", "field", "value", "issue"],
            [
                {
                    "issue_url": "https://github.com/ror-community/ror-updates/issues/701",
                    "record_id": "",
                    "field": "links.type.website",
                    "value": "https://example.org/",
                    "issue": "trailing",
                },
                {
                    "issue_url": "https://github.com/ror-community/ror-updates/issues/702",
                    "record_id": "",
                    "field": "domains",
                    "value": ".ac.id",
                    "issue": "leading",
                },
                {
                    "issue_url": "https://github.com/ror-community/ror-updates/issues/703",
                    "record_id": "",
                    "field": "names.types.alias",
                    "value": ".",
                    "issue": "trailing",
                },
            ],
        )

        parsed = parse_report_file(report, expected_repo=DEFAULT_REPO)

        assert set(parsed.keys()) == {702, 703}
        assert "`domains`" in parsed[702][0].message
        assert "`names.types.alias`" in parsed[703][0].message


class TestBotCommentAuthentication:
    def test_matches_github_actions_bot_and_rejects_spoofed_comments(self):
        valid = _bot_comment(10, f"{VALIDATION_COMMENT_MARKER}\nHello")
        valid_crlf = _bot_comment(11, f"{VALIDATION_COMMENT_MARKER}\r\nHello")
        spoofed_user = _user_comment(12, f"{VALIDATION_COMMENT_MARKER}\nFake", login="attacker")
        spoofed_login_as_user = {
            "id": 13,
            "body": f"{VALIDATION_COMMENT_MARKER}\nFake",
            "user": {"login": GITHUB_ACTIONS_BOT_LOGIN, "type": "User"},
        }
        other_bot = {
            "id": 14,
            "body": f"{VALIDATION_COMMENT_MARKER}\nOther",
            "user": {"login": "dependabot[bot]", "id": 49699333, "type": "Bot"},
        }
        marker_not_at_top = _bot_comment(15, f"Quoted:\n{VALIDATION_COMMENT_MARKER}\nHello")

        assert is_own_marker_comment(valid) is True
        assert is_own_marker_comment(valid_crlf) is True
        assert is_own_marker_comment(spoofed_user) is False
        assert is_own_marker_comment(spoofed_login_as_user) is False
        assert is_own_marker_comment(other_bot) is False
        assert is_own_marker_comment(marker_not_at_top) is False

        found = find_own_marker_comments([valid_crlf, spoofed_user, other_bot, valid])
        assert [c["id"] for c in found] == [10, 11]


class TestStateMachineAndReconciliation:
    def _finding(self, msg="Error in 'links': Invalid URL"):
        return IssueFinding(category="Field validation", message=msg, key=("validate_fields", msg))

    def test_plan_issue_action_all_transitions(self):
        f1 = [self._finding("Error A")]
        body1 = format_issue_comment(f1)
        c1 = _bot_comment(100, body1)

        f2 = [self._finding("Error B")]
        body2 = format_issue_comment(f2)
        c2 = _bot_comment(200, body2)

        spoofed = _user_comment(50, body1, login="attacker")

        # New failure -> create comment and add label
        p = plan_issue_action(1, f1, has_label=False, comments=[])
        assert p.add_label is True
        assert p.comment_action == "create"
        assert p.comment_body == body1

        # Spoofed marker comment from non-bot -> ignored; bot still creates its own comment
        p_spoof = plan_issue_action(1, f1, has_label=False, comments=[spoofed])
        assert p_spoof.add_label is True
        assert p_spoof.comment_action == "create"
        assert p_spoof.duplicate_comment_ids == ()

        # Same failure, already labeled & commented by bot -> no-op
        p_noop = plan_issue_action(1, f1, has_label=True, comments=[c1])
        assert p_noop.is_noop is True

        # Same failure, bot comment exists, label manually stripped -> add label only
        p_relabel = plan_issue_action(1, f1, has_label=False, comments=[c1])
        assert p_relabel.add_label is True
        assert p_relabel.comment_action == "none"

        # Changed failure while labeled -> PATCH existing bot comment in place
        p_update = plan_issue_action(1, f2, has_label=True, comments=[c1])
        assert p_update.add_label is False
        assert p_update.comment_action == "update"
        assert p_update.target_comment_id == 100
        assert p_update.comment_body == body2

        # Duplicate bot comments -> delete older, update newest if needed
        p_dedup = plan_issue_action(1, f2, has_label=True, comments=[c1, c2])
        assert p_dedup.duplicate_comment_ids == (100,)
        assert p_dedup.comment_action == "none"  # c2 already matches body2

        p_dedup_update = plan_issue_action(1, f1, has_label=True, comments=[c1, c2])
        assert p_dedup_update.duplicate_comment_ids == (100,)
        assert p_dedup_update.comment_action == "update"
        assert p_dedup_update.target_comment_id == 200
        assert p_dedup_update.comment_body == body1

        # Remediated with bot comment -> remove label and update bot comment to resolved
        p_rem = plan_issue_action(1, [], has_label=True, comments=[spoofed, c1])
        assert p_rem.remove_label is True
        assert p_rem.comment_action == "update"
        assert p_rem.target_comment_id == 100
        assert p_rem.duplicate_comment_ids == ()
        assert p_rem.comment_body == format_resolved_comment()

        # Remediated without any bot comment (manual label) -> remove label only
        p_rem_manual = plan_issue_action(1, [], has_label=True, comments=[spoofed])
        assert p_rem_manual.remove_label is True
        assert p_rem_manual.comment_action == "none"

        # Clean issue without label -> no-op
        assert plan_issue_action(1, [], has_label=False, comments=[]).is_noop is True

        # Re-broken after remediation -> re-add label and PATCH resolved comment in place
        resolved_comment = _bot_comment(100, format_resolved_comment())
        p_rebreak = plan_issue_action(1, f1, has_label=False, comments=[resolved_comment])
        assert p_rebreak.add_label is True
        assert p_rebreak.comment_action == "update"
        assert p_rebreak.target_comment_id == 100
        assert p_rebreak.comment_body == body1

    def test_idempotent_multi_night_lifecycle_with_in_place_updates(self, tmp_path):
        input_csv = _write_csv(
            tmp_path / "input" / "new_records_metadata.csv",
            ["html_url", "id"],
            [
                {"html_url": "https://github.com/ror-community/ror-updates/issues/1", "id": ""},
                {"html_url": "https://github.com/ror-community/ror-updates/issues/2", "id": ""},
                {"html_url": "https://github.com/ror-community/ror-updates/issues/3", "id": ""},
                {"html_url": "https://github.com/ror-community/ror-updates/issues/4", "id": ""},
            ],
        )
        report_dir = tmp_path / "reports"
        # #1 has real error (and a spoofed user comment); #2 has warning only;
        # #3 is clean (manually labeled); #4 is closed (must be skipped);
        # #99 is labeled but not in input_csv (must not be touched).
        _write_csv(
            report_dir / "csv_validate_fields.csv",
            ["issue_url", "ror_id", "error_warning"],
            [
                {
                    "issue_url": "https://github.com/ror-community/ror-updates/issues/1",
                    "ror_id": "",
                    "error_warning": "Error in 'links': Invalid URL",
                },
                {
                    "issue_url": "https://github.com/ror-community/ror-updates/issues/2",
                    "ror_id": "",
                    "error_warning": "Warning in 'AcR*en': Potential invalid value(s)",
                },
                {
                    "issue_url": "https://github.com/ror-community/ror-updates/issues/4",
                    "ror_id": "",
                    "error_warning": "Error in 'status': bad",
                },
            ],
        )

        spoofed = _user_comment(55, f"{VALIDATION_COMMENT_MARKER}\nspoofed", login="attacker")
        client = FakeGitHubClient(
            labeled_issues={3, 99},
            closed_issues={4},
            comments_by_issue={1: [spoofed]},
        )

        # Night 1: #1 labeled + bot comment created (spoofed ignored); #2 ignored;
        # #3 remediated (label removed, no comment posted); #4 skipped (closed); #99 untouched.
        s1 = reconcile_validation_issues(
            input_csvs=[input_csv],
            report_dirs=[report_dir],
            client=client,
        )
        assert s1.checked_count == 4
        assert s1.labeled == [1]
        assert s1.comments_created == [1]
        assert s1.comments_updated == []
        assert s1.remediated == [3]
        assert s1.skipped_closed == [4]
        assert client.labeled_issues == {1, 99}
        # Only #1 (flagged) and #3 (remediated with label) fetched comments, not #2 or #4.
        assert client.comment_fetches == [1, 3]
        assert len(client.comments_by_issue[1]) == 2  # spoofed + 1 bot comment
        bot_comment_id = client.comments_by_issue[1][1]["id"]

        # Night 2 (identical state): zero writes!
        client.labels_added.clear()
        client.labels_removed.clear()
        client.comments_created.clear()
        client.comments_updated.clear()
        s2 = reconcile_validation_issues(
            input_csvs=[input_csv],
            report_dirs=[report_dir],
            client=client,
        )
        assert s2.labeled == []
        assert s2.comments_created == []
        assert s2.comments_updated == []
        assert s2.remediated == []
        assert s2.unchanged == [1, 2, 3]
        assert client.labels_added == []
        assert client.comments_created == []
        assert client.comments_updated == []

        # Night 3 (findings on #1 change): PATCH bot comment in place, no new comment!
        _write_csv(
            report_dir / "csv_validate_fields.csv",
            ["issue_url", "ror_id", "error_warning"],
            [
                {
                    "issue_url": "https://github.com/ror-community/ror-updates/issues/1",
                    "ror_id": "",
                    "error_warning": "Error in 'types': Invalid type",
                },
            ],
        )
        s3 = reconcile_validation_issues(
            input_csvs=[input_csv],
            report_dirs=[report_dir],
            client=client,
        )
        assert s3.comments_created == []
        assert s3.comments_updated == [1]
        assert s3.labeled == []
        assert len(client.comments_by_issue[1]) == 2  # still spoofed + 1 bot comment
        assert client.comments_by_issue[1][0]["body"] == spoofed["body"]  # untouched
        assert "Invalid type" in client.comments_by_issue[1][1]["body"]
        assert client.comments_updated == [(bot_comment_id, client.comments_by_issue[1][1]["body"])]

        # Night 4 (#1 fixed): update bot comment to resolved in place and remove label!
        client.comments_updated.clear()
        (report_dir / "csv_validate_fields.csv").unlink()
        s4 = reconcile_validation_issues(
            input_csvs=[input_csv],
            report_dirs=[report_dir],
            client=client,
        )
        assert s4.remediated == [1]
        assert s4.comments_updated == [1]
        assert client.labeled_issues == {99}
        assert "resolved" in client.comments_by_issue[1][1]["body"]
        assert client.comments_by_issue[1][0]["body"] == spoofed["body"]  # untouched

        # Night 5 (#1 breaks again): PATCH resolved bot comment back to error & re-add label!
        client.comments_updated.clear()
        client.labels_added.clear()
        _write_csv(
            report_dir / "csv_validate_fields.csv",
            ["issue_url", "ror_id", "error_warning"],
            [
                {
                    "issue_url": "https://github.com/ror-community/ror-updates/issues/1",
                    "ror_id": "",
                    "error_warning": "Error in 'status': Missing value",
                },
            ],
        )
        s5 = reconcile_validation_issues(
            input_csvs=[input_csv],
            report_dirs=[report_dir],
            client=client,
        )
        assert s5.labeled == [1]
        assert s5.comments_created == []
        assert s5.comments_updated == [1]
        assert "Missing value" in client.comments_by_issue[1][1]["body"]

    def test_duplicate_bot_comments_are_cleaned_up(self, tmp_path):
        input_csv = _write_csv(
            tmp_path / "new.csv",
            ["html_url"],
            [{"html_url": "https://github.com/ror-community/ror-updates/issues/7"}],
        )
        report_dir = tmp_path / "reports"
        _write_csv(
            report_dir / "csv_validate_fields.csv",
            ["issue_url", "ror_id", "error_warning"],
            [{
                "issue_url": "https://github.com/ror-community/ror-updates/issues/7",
                "ror_id": "",
                "error_warning": "Error in 'status': bad",
            }],
        )
        client = FakeGitHubClient(
            labeled_issues={7},
            comments_by_issue={
                7: [
                    _bot_comment(10, f"{VALIDATION_COMMENT_MARKER}\nold 1"),
                    _bot_comment(20, f"{VALIDATION_COMMENT_MARKER}\nold 2"),
                ]
            },
        )

        summary = reconcile_validation_issues(
            input_csvs=[input_csv],
            report_dirs=[report_dir],
            client=client,
        )

        assert summary.duplicate_comments_deleted == 1
        assert summary.comments_updated == [7]
        assert client.comments_deleted == [10]
        assert [c["id"] for c in client.comments_by_issue[7]] == [20]

    def test_remediation_keeps_label_when_comment_update_fails(self, tmp_path):
        input_csv = _write_csv(
            tmp_path / "new.csv",
            ["html_url"],
            [{"html_url": "https://github.com/ror-community/ror-updates/issues/8"}],
        )
        client = FakeGitHubClient(
            labeled_issues={8},
            comments_by_issue={8: [_bot_comment(500, f"{VALIDATION_COMMENT_MARKER}\nstale")]},
            fail_on_comment_update={500},
        )

        summary = reconcile_validation_issues(
            input_csvs=[input_csv],
            report_dirs=[tmp_path / "empty_reports"],
            client=client,
        )

        assert len(summary.errors) == 1
        assert summary.remediated == []
        # Label stays intact so the next run retries both the comment update and label removal.
        assert 8 in client.labeled_issues

    def test_dry_run_makes_no_mutations(self, tmp_path):
        input_csv = _write_csv(
            tmp_path / "new.csv",
            ["html_url"],
            [
                {"html_url": "https://github.com/ror-community/ror-updates/issues/10"},
                {"html_url": "https://github.com/ror-community/ror-updates/issues/20"},
            ],
        )
        report_dir = tmp_path / "reports"
        _write_csv(
            report_dir / "csv_validate_fields.csv",
            ["issue_url", "ror_id", "error_warning"],
            [{
                "issue_url": "https://github.com/ror-community/ror-updates/issues/10",
                "ror_id": "",
                "error_warning": "Error in 'status': Invalid value",
            }],
        )
        client = FakeGitHubClient(
            labeled_issues={20},
            comments_by_issue={20: [_bot_comment(99, f"{VALIDATION_COMMENT_MARKER}\nold")]},
        )

        summary = reconcile_validation_issues(
            input_csvs=[input_csv],
            report_dirs=[report_dir],
            client=client,
            dry_run=True,
        )

        assert summary.labeled == [10]
        assert summary.comments_created == [10]
        assert summary.comments_updated == [20]
        assert summary.remediated == [20]
        assert client.labels_added == []
        assert client.labels_removed == []
        assert client.comments_created == []
        assert client.comments_updated == []
        assert client.comments_deleted == []

    def test_per_issue_api_error_continues_and_records_error(self, tmp_path):
        input_csv = _write_csv(
            tmp_path / "new.csv",
            ["html_url"],
            [
                {"html_url": "https://github.com/ror-community/ror-updates/issues/10"},
                {"html_url": "https://github.com/ror-community/ror-updates/issues/11"},
            ],
        )
        report_dir = tmp_path / "reports"
        _write_csv(
            report_dir / "csv_validate_fields.csv",
            ["issue_url", "ror_id", "error_warning"],
            [
                {
                    "issue_url": "https://github.com/ror-community/ror-updates/issues/10",
                    "ror_id": "",
                    "error_warning": "Error in 'status': bad",
                },
                {
                    "issue_url": "https://github.com/ror-community/ror-updates/issues/11",
                    "ror_id": "",
                    "error_warning": "Error in 'status': bad",
                },
            ],
        )
        client = FakeGitHubClient(fail_on_issue={10})

        summary = reconcile_validation_issues(
            input_csvs=[input_csv],
            report_dirs=[report_dir],
            client=client,
        )

        assert len(summary.errors) == 1
        assert summary.errors[0][0] == 10
        assert summary.labeled == [11]
        assert summary.comments_created == [11]


class TestGitHubIssuesClient:
    def test_init_validation(self):
        with pytest.raises(ConfigurationError):
            GitHubIssuesClient("bad-repo", "tok")
        with pytest.raises(ConfigurationError):
            GitHubIssuesClient("owner/repo", "")
        with pytest.raises(ConfigurationError):
            GitHubIssuesClient("owner/repo", "tok", bot_actor_id=0)

    def test_default_actor_in_github_actions_skips_user_probe(self, monkeypatch):
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        session = MagicMock(spec=requests.Session)
        with GitHubIssuesClient(
            "o/r", "ghs_install_token", session=session, min_write_interval_seconds=0
        ) as client:
            assert client.bot_actor == DEFAULT_GHA_BOT
        assert session.request.call_count == 0

    def test_pat_actor_resolved_via_user_endpoint_outside_actions(self, monkeypatch):
        monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
        session = MagicMock(spec=requests.Session)
        session.request.return_value = _mock_response(
            200, {"login": "ror-curator", "id": 12345, "type": "User"}
        )
        with GitHubIssuesClient(
            "o/r", "ghp_personal_token", session=session, min_write_interval_seconds=0
        ) as client:
            assert client.bot_actor == BotActorIdentity(
                login="ror-curator", user_id=12345, author_type="User"
            )
        assert session.request.call_count == 1
        assert session.request.call_args.args[1] == "https://api.github.com/user"

    def test_list_open_issues_with_label_paginates_and_skips_prs(self):
        session = MagicMock(spec=requests.Session)
        session.request.side_effect = [
            _mock_response(
                200,
                [
                    {"number": 1},
                    {"number": 2, "pull_request": {"url": "..."}},
                ],
                headers={"Link": '<https://api.github.com/repos/o/r/issues?page=2>; rel="next"'},
            ),
            _mock_response(200, [{"number": 3}]),
        ]
        client = GitHubIssuesClient("o/r", "ghs_tok", session=session, min_write_interval_seconds=0)

        result = client.list_open_issues_with_label("repair needed")

        assert result == {1, 3}
        assert session.request.call_count == 2

    def test_rejects_off_origin_and_non_monotonic_pagination_links(self):
        session = MagicMock(spec=requests.Session)
        session.request.return_value = _mock_response(
            200,
            [{"number": 1}],
            headers={"Link": '<https://evil.example/repos/o/r/issues?page=2>; rel="next"'},
        )
        client = GitHubIssuesClient("o/r", "ghs_tok", session=session, min_write_interval_seconds=0)
        with pytest.raises(GitHubAPIError, match="off-origin"):
            client.list_open_issues_with_label("repair needed")

        session.request.return_value = _mock_response(
            200,
            [{"number": 1}],
            headers={"Link": '<https://api.github.com/repos/o/r/issues?page=1>; rel="next"'},
        )
        with pytest.raises(GitHubAPIError, match="Non-monotonic"):
            client.list_open_issues_with_label("repair needed")

    def test_rate_limit_retries_429_and_secondary_403(self):
        session = MagicMock(spec=requests.Session)
        session.request.side_effect = [
            _mock_response(429, {"message": "rate limit"}, headers={"Retry-After": "0"}),
            _mock_response(
                403,
                {"message": "You have exceeded a secondary rate limit"},
                text="You have exceeded a secondary rate limit",
                headers={"Retry-After": "0"},
            ),
            _mock_response(200, {"number": 5, "state": "open", "labels": []}),
        ]
        client = GitHubIssuesClient(
            "o/r", "ghs_tok", session=session, min_write_interval_seconds=0, retry_base_seconds=0
        )

        issue = client.get_issue(5)
        assert issue["number"] == 5
        assert session.request.call_count == 3

    def test_create_marker_comment_safely_avoids_duplicate_post_after_502(self):
        desired = f"{VALIDATION_COMMENT_MARKER}\nExact body"
        session = MagicMock(spec=requests.Session)
        session.request.side_effect = [
            # Initial POST returns 502 even though GitHub created the comment
            _mock_response(502, {"message": "Bad Gateway"}),
            # Re-fetch sees the bot's comment already landed with the desired body
            _mock_response(200, [_bot_comment(777, desired)]),
        ]
        client = GitHubIssuesClient(
            "o/r", "ghs_tok", session=session, min_write_interval_seconds=0, retry_base_seconds=0
        )

        outcome = client.create_marker_comment_safely(42, desired)
        assert outcome == "unchanged"
        assert session.request.call_count == 2
        assert session.request.call_args_list[0].args[0] == "POST"
        assert session.request.call_args_list[1].args[0] == "GET"

    def test_create_marker_comment_safely_patches_stale_landed_comment_after_502(self):
        desired = f"{VALIDATION_COMMENT_MARKER}\nUpdated body"
        session = MagicMock(spec=requests.Session)
        session.request.side_effect = [
            _mock_response(502, {"message": "Bad Gateway"}),
            _mock_response(200, [_bot_comment(777, f"{VALIDATION_COMMENT_MARKER}\nPartial body")]),
            _mock_response(200, _bot_comment(777, desired)),
        ]
        client = GitHubIssuesClient(
            "o/r", "ghs_tok", session=session, min_write_interval_seconds=0, retry_base_seconds=0
        )

        outcome = client.create_marker_comment_safely(42, desired)
        assert outcome == "updated"
        assert session.request.call_args_list[2].args[0] == "PATCH"
        assert session.request.call_args_list[2].args[1].endswith("/issues/comments/777")

    def test_update_and_delete_comment_endpoints_and_404_idempotency(self):
        session = MagicMock(spec=requests.Session)
        session.request.side_effect = [
            _mock_response(200, _bot_comment(88, "new")),
            _mock_response(404, {"message": "Not Found"}),
            _mock_response(404, {"message": "Label does not exist"}),
        ]
        client = GitHubIssuesClient("o/r", "ghs_tok", session=session, min_write_interval_seconds=0)

        client.update_comment(88, "new")
        client.delete_comment(88)
        client.remove_label(12, "repair needed")

        assert session.request.call_args_list[0].args[:2] == (
            "PATCH",
            "https://api.github.com/repos/o/r/issues/comments/88",
        )
        assert session.request.call_args_list[1].args[:2] == (
            "DELETE",
            "https://api.github.com/repos/o/r/issues/comments/88",
        )
        assert session.request.call_args_list[2].args[:2] == (
            "DELETE",
            "https://api.github.com/repos/o/r/issues/12/labels/repair%20needed",
        )

    def test_http_error_raises_and_redacts_token(self):
        secret = "ghs_super_secret_token_value"
        session = MagicMock(spec=requests.Session)
        session.request.return_value = _mock_response(
            403, {"message": f"Forbidden for {secret}"}, text=f"Forbidden for {secret}"
        )
        client = GitHubIssuesClient("o/r", secret, session=session, min_write_interval_seconds=0)

        with pytest.raises(GitHubAPIError) as exc_info:
            client.add_label(12, "repair needed")
        assert exc_info.value.status_code == 403
        assert secret not in str(exc_info.value)


class TestCLI:
    def test_parse_args_and_load_checked_issues(self, tmp_path):
        csv1 = _write_csv(
            tmp_path / "new.csv",
            ["html_url"],
            [{"html_url": "https://github.com/ror-community/ror-updates/issues/100"}],
        )
        csv2 = _write_csv(
            tmp_path / "update.csv",
            ["html_url"],
            [{"html_url": "https://github.com/ror-community/ror-updates/issues/200"}],
        )
        parsed = parse_args([
            "--input-csv", str(csv1),
            "--input-csv", str(csv2),
            "--report-dir", str(tmp_path),
            "--bot-login", "github-actions[bot]",
            "--bot-id", "41898282",
            "--dry-run",
        ])
        assert parsed.repo == DEFAULT_REPO
        assert parsed.label == DEFAULT_LABEL
        assert parsed.bot_login == "github-actions[bot]"
        assert parsed.bot_id == 41898282
        assert parsed.dry_run is True
        assert load_checked_issues(parsed.input_csvs, DEFAULT_REPO) == {100, 200}

    def test_main_missing_token_returns_error(self, tmp_path, monkeypatch, capsys):
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        monkeypatch.delenv("GH_TOKEN", raising=False)
        csv1 = _write_csv(tmp_path / "new.csv", ["html_url"], [])
        rc = main(["--input-csv", str(csv1), "--report-dir", str(tmp_path)])
        assert rc == 1
        assert "GitHub token is required" in capsys.readouterr().err

    def test_main_writes_step_summary(self, tmp_path, monkeypatch):
        csv1 = _write_csv(
            tmp_path / "new.csv",
            ["html_url"],
            [{"html_url": "https://github.com/ror-community/ror-updates/issues/42"}],
        )
        report_dir = tmp_path / "reports"
        _write_csv(
            report_dir / "csv_validate_fields.csv",
            ["issue_url", "ror_id", "error_warning"],
            [{
                "issue_url": "https://github.com/ror-community/ror-updates/issues/42",
                "ror_id": "",
                "error_warning": "Error in 'types': Invalid value",
            }],
        )
        summary_file = tmp_path / "step_summary.md"
        monkeypatch.setenv("GITHUB_TOKEN", "ghs_test_token")
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_file))

        fake = FakeGitHubClient()
        monkeypatch.setattr(
            "curation_validation.report_issues.GitHubIssuesClient",
            lambda **kwargs: MagicMock(__enter__=lambda s: fake, __exit__=lambda *a: None),
        )

        rc = main([
            "--input-csv", str(csv1),
            "--report-dir", str(report_dir),
            "--dry-run",
        ])

        assert rc == 0
        summary_text = summary_file.read_text(encoding="utf-8")
        assert "Nightly metadata QA reconciliation (dry run)" in summary_text
        assert "#42" in summary_text
        assert format_step_summary(
            reconcile_validation_issues(
                input_csvs=[csv1],
                report_dirs=[report_dir],
                client=fake,
                dry_run=True,
            ),
            label=DEFAULT_LABEL,
            dry_run=True,
        )
