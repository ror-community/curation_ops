import csv
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import requests

from curation_validation.core.exceptions import ConfigurationError, GitHubAPIError
from curation_validation.report_issues import (
    DEFAULT_LABEL,
    DEFAULT_REPO,
    GitHubIssuesClient,
    IssueFinding,
    collect_findings,
    compute_fingerprint,
    extract_latest_report_fingerprint,
    format_issue_comment,
    format_step_summary,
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


class FakeGitHubClient:
    """Stateful in-memory GitHubIssuesClient double for reconciliation tests."""

    def __init__(
        self,
        *,
        labeled_issues: set[int] | None = None,
        comments_by_issue: dict[int, list[dict]] | None = None,
        fail_on_issue: set[int] | None = None,
    ):
        self.labeled_issues: set[int] = set(labeled_issues or ())
        self.comments_by_issue: dict[int, list[dict]] = {
            k: list(v) for k, v in (comments_by_issue or {}).items()
        }
        self.fail_on_issue: set[int] = set(fail_on_issue or ())
        self.comment_fetches: list[int] = []
        self.labels_added: list[tuple[int, str]] = []
        self.labels_removed: list[tuple[int, str]] = []
        self.comments_created: list[tuple[int, str]] = []

    def list_open_issues_with_label(self, label: str) -> set[int]:
        return set(self.labeled_issues)

    def list_issue_comments(self, issue_number: int) -> list[dict]:
        self.comment_fetches.append(issue_number)
        if issue_number in self.fail_on_issue:
            raise GitHubAPIError("boom", status_code=500)
        return list(self.comments_by_issue.get(issue_number, []))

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

    def create_comment(self, issue_number: int, body: str) -> None:
        if issue_number in self.fail_on_issue:
            raise GitHubAPIError("boom", status_code=500)
        self.comments_created.append((issue_number, body))
        self.comments_by_issue.setdefault(issue_number, []).append({"body": body})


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
        assert compute_fingerprint(parsed_a[201]) == compute_fingerprint(parsed_b[201])

    def test_production_duplicates_fingerprint_ignores_probability_drift(self, tmp_path):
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
        assert "Harvard University" in f1[0].message
        assert "https://ror.org/03vek6s52" in f1[0].message

    def test_address_discrepancies_fingerprint_ignores_probability_drift(self, tmp_path):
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
        assert compute_fingerprint(f1) == compute_fingerprint(f2)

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
            [{
                "issue_url": "https://github.com/ror-community/ror-updates/issues/601",
                "record_id": "",
                "field": "links.type.website",
                "value": "https://example.edu/",
                "issue": "trailing",
            }],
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


class TestStateMachineAndReconciliation:
    def _finding(self, msg="Error in 'links': Invalid URL"):
        return IssueFinding(category="Field validation", message=msg, key=("validate_fields", msg))

    def test_plan_issue_action_all_transitions(self):
        f1 = [self._finding("Error A")]
        fp1 = compute_fingerprint(f1)
        c1 = {"body": format_issue_comment(f1, fp1)}

        f2 = [self._finding("Error B")]
        fp2 = compute_fingerprint(f2)
        c2 = {"body": format_issue_comment(f2, fp2)}

        # New failure -> comment and label
        assert plan_issue_action(1, f1, has_label=False, comments=[]).action == "comment_and_label"
        # Same failure, already labeled & commented -> unchanged
        assert plan_issue_action(1, f1, has_label=True, comments=[c1]).action == "unchanged"
        # Same failure, comment exists, label manually stripped -> add_label_only (no dup comment)
        assert plan_issue_action(1, f1, has_label=False, comments=[c1]).action == "add_label_only"
        # Changed failure while labeled -> comment_only
        assert plan_issue_action(1, f2, has_label=True, comments=[c1]).action == "comment_only"
        # Reverted to old failure after a newer comment -> posts fresh comment (checks LATEST marker)
        assert extract_latest_report_fingerprint([c1, c2]) == fp2
        assert plan_issue_action(1, f1, has_label=True, comments=[c1, c2]).action == "comment_only"
        # Clean issue with label -> remove_label
        assert plan_issue_action(1, [], has_label=True, comments=[]).action == "remove_label"
        # Clean issue without label -> unchanged
        assert plan_issue_action(1, [], has_label=False, comments=[]).action == "unchanged"

    def test_idempotent_multi_night_lifecycle(self, tmp_path):
        input_csv = _write_csv(
            tmp_path / "input" / "new_records_metadata.csv",
            ["html_url", "id"],
            [
                {"html_url": "https://github.com/ror-community/ror-updates/issues/1", "id": ""},
                {"html_url": "https://github.com/ror-community/ror-updates/issues/2", "id": ""},
                {"html_url": "https://github.com/ror-community/ror-updates/issues/3", "id": ""},
            ],
        )
        report_dir = tmp_path / "reports"
        # Issue 1 has an error; Issue 2 has only a warning (ignored); Issue 3 is clean.
        # Issue 99 has 'repair needed' but is NOT in input_csv -> must NOT be touched!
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
            ],
        )

        client = FakeGitHubClient(labeled_issues={3, 99})

        # Night 1: #1 labeled + commented; #2 ignored (warning only); #3 remediated; #99 untouched.
        s1 = reconcile_validation_issues(
            input_csvs=[input_csv],
            report_dirs=[report_dir],
            client=client,
        )
        assert s1.checked_count == 3
        assert s1.labeled == [1]
        assert s1.commented == [1]
        assert s1.remediated == [3]
        assert client.labeled_issues == {1, 99}
        # Only issue 1 needed a comments fetch (not #2 or #3).
        assert client.comment_fetches == [1]

        # Night 2 (identical state): zero writes!
        client.labels_added.clear()
        client.labels_removed.clear()
        client.comments_created.clear()
        s2 = reconcile_validation_issues(
            input_csvs=[input_csv],
            report_dirs=[report_dir],
            client=client,
        )
        assert s2.labeled == []
        assert s2.commented == []
        assert s2.remediated == []
        assert s2.unchanged == [1, 2, 3]
        assert client.labels_added == []
        assert client.comments_created == []

        # Night 3: issue #1 fixed -> repair needed removed!
        (report_dir / "csv_validate_fields.csv").unlink()
        s3 = reconcile_validation_issues(
            input_csvs=[input_csv],
            report_dirs=[report_dir],
            client=client,
        )
        assert s3.remediated == [1]
        assert client.labeled_issues == {99}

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
        client = FakeGitHubClient(labeled_issues={20})

        summary = reconcile_validation_issues(
            input_csvs=[input_csv],
            report_dirs=[report_dir],
            client=client,
            dry_run=True,
        )

        assert summary.labeled == [10]
        assert summary.commented == [10]
        assert summary.remediated == [20]
        assert client.labels_added == []
        assert client.labels_removed == []
        assert client.comments_created == []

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
        assert summary.commented == [11]


class TestGitHubIssuesClient:
    def test_init_validation(self):
        with pytest.raises(ConfigurationError):
            GitHubIssuesClient("bad-repo", "tok")
        with pytest.raises(ConfigurationError):
            GitHubIssuesClient("owner/repo", "")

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
        client = GitHubIssuesClient("o/r", "tok", session=session)

        result = client.list_open_issues_with_label("repair needed")

        assert result == {1, 3}
        assert session.request.call_count == 2

    def test_remove_label_treats_404_as_idempotent(self):
        session = MagicMock(spec=requests.Session)
        session.request.return_value = _mock_response(404, {"message": "Label does not exist"})
        client = GitHubIssuesClient("o/r", "tok", session=session)

        client.remove_label(12, "repair needed")

        url = session.request.call_args.args[1]
        assert url.endswith("/repos/o/r/issues/12/labels/repair%20needed")

    def test_http_error_raises_github_api_error(self):
        session = MagicMock(spec=requests.Session)
        session.request.return_value = _mock_response(403, {"message": "Forbidden"})
        client = GitHubIssuesClient("o/r", "tok", session=session)

        with pytest.raises(GitHubAPIError) as exc_info:
            client.add_label(12, "repair needed")
        assert exc_info.value.status_code == 403


class TestCLIAndSummary:
    def test_parse_args(self):
        args = parse_args([
            "--repo", "ror-community/ror-updates",
            "--input-csv", "a.csv",
            "--input-csv", "b.csv",
            "--report-dir", "reports/a",
            "--report-dir", "reports/b",
            "--label", "repair needed",
            "--dry-run",
        ])
        assert args.repo == "ror-community/ror-updates"
        assert args.input_csvs == [Path("a.csv"), Path("b.csv")]
        assert args.report_dirs == [Path("reports/a"), Path("reports/b")]
        assert args.label == DEFAULT_LABEL
        assert args.dry_run is True

    def test_main_requires_token(self, tmp_path, monkeypatch, capsys):
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        ret = main([
            "--input-csv", str(tmp_path / "a.csv"),
            "--report-dir", str(tmp_path / "r"),
        ])
        assert ret == 1
        assert "GitHub token" in capsys.readouterr().err

    def test_format_step_summary_contains_counts(self):
        from curation_validation.report_issues import ReconciliationSummary

        md = format_step_summary(
            ReconciliationSummary(
                checked_count=10,
                issues_with_findings=2,
                labeled=[1],
                commented=[1, 2],
                remediated=[3],
                unchanged=[4],
            ),
            label="repair needed",
            dry_run=True,
        )
        assert "(dry run)" in md
        assert "| Issues validated | 10 |" in md
        assert "#1, #2" in md
        assert "#3" in md
