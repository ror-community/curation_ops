import csv
import json
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

from curation_validation.core.decisions import (
    DecisionResponse,
    DecisionUsage,
    PredicateAnswer,
    RefusalAnswer,
)
from curation_validation.validators.base import ValidatorContext
from curation_validation.validators.address_validation import (
    AddressValidationValidator,
    DECISIONS_PROMPT_CACHE_KEY,
    DEFAULT_DECISION_THRESHOLD,
    filter_address_discrepancies_with_decisions,
    query_geonames_api,
    GEONAMES_INVALID_ID,
)


def _make_json_ctx(
    tmp_path,
    records,
    geonames_user="testuser",
    decisions_client=None,
    decision_threshold=None,
):
    json_dir = tmp_path / "json"
    json_dir.mkdir(parents=True, exist_ok=True)
    for i, record in enumerate(records):
        ror_id = record.get("id") or f"https://ror.org/0{i:08d}"
        filename = ror_id.rsplit("/", 1)[-1] + ".json"
        (json_dir / filename).write_text(json.dumps(record), encoding="utf-8")
    return ValidatorContext(
        csv_file=None,
        json_dir=json_dir,
        output_dir=tmp_path / "output",
        data_source=None,
        geonames_user=geonames_user,
        decisions_client=decisions_client,
        decision_threshold=decision_threshold,
    )


def _make_csv_ctx(
    tmp_path,
    rows,
    geonames_user="testuser",
    decisions_client=None,
    decision_threshold=None,
):
    csv_file = tmp_path / "input.csv"
    if not rows:
        csv_file.write_text("", encoding="utf-8")
    else:
        fieldnames = list(rows[0].keys())
        with open(csv_file, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)
    return ValidatorContext(
        csv_file=csv_file,
        json_dir=None,
        output_dir=tmp_path / "output",
        data_source=None,
        geonames_user=geonames_user,
        decisions_client=decisions_client,
        decision_threshold=decision_threshold,
    )


def _json_record(ror_id="", display_name="Test Org", geonames_id=12345,
                  city="Springfield", country="United States"):
    return {
        "id": ror_id,
        "names": [{"value": display_name, "types": ["ror_display"]}],
        "locations": [
            {
                "geonames_id": geonames_id,
                "geonames_details": {
                    "name": city,
                    "country_name": country,
                },
            }
        ],
    }


def _csv_row(ror_id="", display_name="Test Org", geonames_id="12345",
             city="Springfield", country="United States"):
    return {
        "id": ror_id,
        "names.types.ror_display": display_name,
        "locations.geonames_id": geonames_id,
        "city": city,
        "country": country,
    }


class TestAddressValidationMetadata:
    def test_name(self):
        v = AddressValidationValidator()
        assert v.name == "address-validation"

    def test_supported_formats(self):
        v = AddressValidationValidator()
        assert v.supported_formats == {"csv", "json"}

    def test_requires_geonames(self):
        v = AddressValidationValidator()
        assert v.requires_geonames is True

    def test_output_filename(self):
        v = AddressValidationValidator()
        assert v.output_filename == "address_discrepancies.csv"

    def test_output_fields(self):
        v = AddressValidationValidator()
        expected = [
            "issue_url", "ror_display_name", "ror_id", "geonames_id",
            "csv_city", "csv_country",
            "geonames_city", "geonames_country", "issue",
            "discrepancy_probability",
        ]
        assert v.output_fields == expected

    def test_can_run_without_geonames_user(self, tmp_path):
        v = AddressValidationValidator()
        ctx = ValidatorContext(
            csv_file=None,
            json_dir=None,
            output_dir=tmp_path,
            data_source=None,
            geonames_user=None,
        )
        can, msg = v.can_run(ctx)
        assert can is False
        assert "geonames" in msg.lower()

    def test_can_run_with_geonames_user(self, tmp_path):
        v = AddressValidationValidator()
        ctx = ValidatorContext(
            csv_file=None,
            json_dir=None,
            output_dir=tmp_path,
            data_source=None,
            geonames_user="testuser",
        )
        can, _ = v.can_run(ctx)
        assert can is True


class TestQueryGeonamesApi:
    @patch("curation_validation.validators.address_validation._session.get")
    def test_returns_city_and_country(self, mock_get):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"name": "Springfield", "countryName": "United States"}
        mock_resp.raise_for_status = MagicMock()
        mock_get.return_value = mock_resp

        city, country = query_geonames_api("12345", "testuser")
        assert city == "Springfield"
        assert country == "United States"

    @patch("curation_validation.validators.address_validation._session.get")
    def test_returns_empty_on_request_error(self, mock_get):
        import requests as req
        mock_get.side_effect = req.exceptions.RequestException("timeout")

        city, country = query_geonames_api("12345", "testuser")
        assert city == ""
        assert country == ""

    @patch("curation_validation.validators.address_validation._session.get")
    def test_returns_empty_strings_when_keys_missing(self, mock_get):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {}
        mock_resp.raise_for_status = MagicMock()
        mock_get.return_value = mock_resp

        city, country = query_geonames_api("12345", "testuser")
        assert city == ""
        assert country == ""

    @patch("curation_validation.validators.address_validation._session.get")
    def test_returns_invalid_id_sentinel_on_geonames_error(self, mock_get):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"status": {"message": "no result found", "value": 15}}
        mock_resp.raise_for_status = MagicMock()
        mock_get.return_value = mock_resp

        city, country = query_geonames_api("9999999999", "testuser")
        assert city == GEONAMES_INVALID_ID
        assert country == GEONAMES_INVALID_ID

    @patch("curation_validation.validators.address_validation._session.get")
    def test_passes_correct_params(self, mock_get):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"name": "X", "countryName": "Y"}
        mock_resp.raise_for_status = MagicMock()
        mock_get.return_value = mock_resp

        query_geonames_api("99999", "myuser")
        mock_get.assert_called_once_with(
            "https://secure.geonames.org/getJSON",
            params={"geonameId": "99999", "username": "myuser"},
            timeout=10,
        )


class TestAddressValidationJSON:
    @patch("curation_validation.validators.address_validation.query_geonames_api")
    def test_matching_address(self, mock_api, tmp_path):
        mock_api.return_value = ("Springfield", "United States")
        record = _json_record(city="Springfield", country="United States")
        ctx = _make_json_ctx(tmp_path, [record])
        v = AddressValidationValidator()
        results = v.run(ctx)
        assert results == []

    @patch("curation_validation.validators.address_validation.query_geonames_api")
    def test_city_mismatch(self, mock_api, tmp_path):
        mock_api.return_value = ("Shelbyville", "United States")
        record = _json_record(city="Springfield", country="United States")
        ctx = _make_json_ctx(tmp_path, [record])
        v = AddressValidationValidator()
        results = v.run(ctx)
        assert len(results) == 1
        assert "city mismatch" in results[0]["issue"]
        assert results[0]["csv_city"] == "Springfield"
        assert results[0]["geonames_city"] == "Shelbyville"

    @patch("curation_validation.validators.address_validation.query_geonames_api")
    def test_country_mismatch(self, mock_api, tmp_path):
        mock_api.return_value = ("Springfield", "Canada")
        record = _json_record(city="Springfield", country="United States")
        ctx = _make_json_ctx(tmp_path, [record])
        v = AddressValidationValidator()
        results = v.run(ctx)
        assert len(results) == 1
        assert "country mismatch" in results[0]["issue"]
        assert results[0]["csv_country"] == "United States"
        assert results[0]["geonames_country"] == "Canada"

    @patch("curation_validation.validators.address_validation.query_geonames_api")
    def test_both_city_and_country_mismatch(self, mock_api, tmp_path):
        mock_api.return_value = ("Shelbyville", "Canada")
        record = _json_record(city="Springfield", country="United States")
        ctx = _make_json_ctx(tmp_path, [record])
        v = AddressValidationValidator()
        results = v.run(ctx)
        assert len(results) == 1
        assert "city mismatch" in results[0]["issue"]
        assert "country mismatch" in results[0]["issue"]

    @patch("curation_validation.validators.address_validation.query_geonames_api")
    def test_api_error(self, mock_api, tmp_path):
        mock_api.return_value = ("", "")
        record = _json_record(city="Springfield", country="United States")
        ctx = _make_json_ctx(tmp_path, [record])
        v = AddressValidationValidator()
        results = v.run(ctx)
        assert len(results) == 1
        assert "api error" in results[0]["issue"].lower()

    @patch("curation_validation.validators.address_validation.query_geonames_api")
    def test_invalid_geonames_id(self, mock_api, tmp_path):
        mock_api.return_value = (GEONAMES_INVALID_ID, GEONAMES_INVALID_ID)
        record = _json_record(geonames_id=9999999999, city="Springfield", country="United States")
        ctx = _make_json_ctx(tmp_path, [record])
        v = AddressValidationValidator()
        results = v.run(ctx)
        assert len(results) == 1
        assert "Invalid Geonames ID" in results[0]["issue"]

    @patch("curation_validation.validators.address_validation.query_geonames_api")
    def test_no_locations(self, mock_api, tmp_path):
        record = {
            "id": "",
            "names": [{"value": "No Location Org", "types": ["ror_display"]}],
            "locations": [],
        }
        ctx = _make_json_ctx(tmp_path, [record])
        v = AddressValidationValidator()
        results = v.run(ctx)
        assert results == []
        mock_api.assert_not_called()

    @patch("curation_validation.validators.address_validation.query_geonames_api")
    def test_missing_geonames_id(self, mock_api, tmp_path):
        record = {
            "id": "",
            "names": [{"value": "No GeoID Org", "types": ["ror_display"]}],
            "locations": [
                {
                    "geonames_details": {
                        "name": "Springfield",
                        "country_name": "United States",
                    },
                }
            ],
        }
        ctx = _make_json_ctx(tmp_path, [record])
        v = AddressValidationValidator()
        results = v.run(ctx)
        assert results == []
        mock_api.assert_not_called()

    @patch("curation_validation.validators.address_validation.query_geonames_api")
    def test_multiple_records(self, mock_api, tmp_path):
        def api_side_effect(geonames_id, username):
            if geonames_id == "12345":
                return ("Springfield", "United States")
            else:
                return ("Shelbyville", "United States")

        mock_api.side_effect = api_side_effect
        records = [
            _json_record(ror_id="https://ror.org/001", display_name="Match Org",
                         geonames_id=12345, city="Springfield", country="United States"),
            _json_record(ror_id="https://ror.org/002", display_name="Mismatch Org",
                         geonames_id=67890, city="Springfield", country="United States"),
        ]
        ctx = _make_json_ctx(tmp_path, records)
        v = AddressValidationValidator()
        results = v.run(ctx)
        assert len(results) == 1
        assert results[0]["ror_display_name"] == "Mismatch Org"
        assert "city mismatch" in results[0]["issue"]

    @patch("curation_validation.validators.address_validation.query_geonames_api")
    def test_output_fields_present(self, mock_api, tmp_path):
        mock_api.return_value = ("Shelbyville", "Canada")
        record = _json_record(ror_id="https://ror.org/001", display_name="Test Org",
                              geonames_id=12345, city="Springfield", country="United States")
        ctx = _make_json_ctx(tmp_path, [record])
        v = AddressValidationValidator()
        results = v.run(ctx)
        assert len(results) == 1
        result = results[0]
        assert result["ror_display_name"] == "Test Org"
        assert result["ror_id"] == "https://ror.org/001"
        assert result["geonames_id"] == "12345"
        assert result["csv_city"] == "Springfield"
        assert result["csv_country"] == "United States"
        assert result["geonames_city"] == "Shelbyville"
        assert result["geonames_country"] == "Canada"

    @patch("curation_validation.validators.address_validation.query_geonames_api")
    def test_empty_json_dir(self, mock_api, tmp_path):
        json_dir = tmp_path / "json"
        json_dir.mkdir(parents=True, exist_ok=True)
        ctx = ValidatorContext(
            csv_file=None,
            json_dir=json_dir,
            output_dir=tmp_path / "output",
            data_source=None,
            geonames_user="testuser",
        )
        v = AddressValidationValidator()
        results = v.run(ctx)
        assert results == []
        mock_api.assert_not_called()


class TestAddressValidationCSV:
    @patch("curation_validation.validators.address_validation.query_geonames_api")
    def test_matching_address_csv(self, mock_api, tmp_path):
        mock_api.return_value = ("Springfield", "United States")
        row = _csv_row(city="Springfield", country="United States")
        ctx = _make_csv_ctx(tmp_path, [row])
        v = AddressValidationValidator()
        results = v.run(ctx)
        assert results == []

    @patch("curation_validation.validators.address_validation.query_geonames_api")
    def test_city_mismatch_csv(self, mock_api, tmp_path):
        mock_api.return_value = ("Shelbyville", "United States")
        row = _csv_row(city="Springfield", country="United States")
        ctx = _make_csv_ctx(tmp_path, [row])
        v = AddressValidationValidator()
        results = v.run(ctx)
        assert len(results) == 1
        assert "city mismatch" in results[0]["issue"]
        assert results[0]["csv_city"] == "Springfield"
        assert results[0]["geonames_city"] == "Shelbyville"

    @patch("curation_validation.validators.address_validation.query_geonames_api")
    def test_country_mismatch_csv(self, mock_api, tmp_path):
        mock_api.return_value = ("Springfield", "Canada")
        row = _csv_row(city="Springfield", country="United States")
        ctx = _make_csv_ctx(tmp_path, [row])
        v = AddressValidationValidator()
        results = v.run(ctx)
        assert len(results) == 1
        assert "country mismatch" in results[0]["issue"]
        assert results[0]["csv_country"] == "United States"
        assert results[0]["geonames_country"] == "Canada"

    @patch("curation_validation.validators.address_validation.query_geonames_api")
    def test_both_mismatch_csv(self, mock_api, tmp_path):
        mock_api.return_value = ("Shelbyville", "Canada")
        row = _csv_row(city="Springfield", country="United States")
        ctx = _make_csv_ctx(tmp_path, [row])
        v = AddressValidationValidator()
        results = v.run(ctx)
        assert len(results) == 1
        assert "city mismatch" in results[0]["issue"]
        assert "country mismatch" in results[0]["issue"]

    @patch("curation_validation.validators.address_validation.query_geonames_api")
    def test_api_error_csv(self, mock_api, tmp_path):
        mock_api.return_value = ("", "")
        row = _csv_row()
        ctx = _make_csv_ctx(tmp_path, [row])
        v = AddressValidationValidator()
        results = v.run(ctx)
        assert len(results) == 1
        assert "api error" in results[0]["issue"].lower()

    @patch("curation_validation.validators.address_validation.query_geonames_api")
    def test_invalid_geonames_id_csv(self, mock_api, tmp_path):
        mock_api.return_value = (GEONAMES_INVALID_ID, GEONAMES_INVALID_ID)
        row = _csv_row(geonames_id="9999999999")
        ctx = _make_csv_ctx(tmp_path, [row])
        v = AddressValidationValidator()
        results = v.run(ctx)
        assert len(results) == 1
        assert "Invalid Geonames ID" in results[0]["issue"]

    @patch("curation_validation.validators.address_validation.query_geonames_api")
    def test_empty_geonames_id_csv(self, mock_api, tmp_path):
        row = _csv_row(geonames_id="")
        ctx = _make_csv_ctx(tmp_path, [row])
        v = AddressValidationValidator()
        results = v.run(ctx)
        assert results == []
        mock_api.assert_not_called()

    @patch("curation_validation.validators.address_validation.query_geonames_api")
    def test_multiple_rows_csv(self, mock_api, tmp_path):
        def api_side_effect(geonames_id, username):
            if geonames_id == "12345":
                return ("Springfield", "United States")
            else:
                return ("Shelbyville", "United States")

        mock_api.side_effect = api_side_effect
        rows = [
            _csv_row(ror_id="https://ror.org/001", display_name="Match Org",
                      geonames_id="12345", city="Springfield", country="United States"),
            _csv_row(ror_id="https://ror.org/002", display_name="Mismatch Org",
                      geonames_id="67890", city="Springfield", country="United States"),
        ]
        ctx = _make_csv_ctx(tmp_path, rows)
        v = AddressValidationValidator()
        results = v.run(ctx)
        assert len(results) == 1
        assert results[0]["ror_display_name"] == "Mismatch Org"
        assert "city mismatch" in results[0]["issue"]

    @patch("curation_validation.validators.address_validation.query_geonames_api")
    def test_csv_output_fields(self, mock_api, tmp_path):
        mock_api.return_value = ("Shelbyville", "Canada")
        row = _csv_row(ror_id="https://ror.org/001", display_name="Test Org",
                        geonames_id="12345", city="Springfield", country="United States")
        ctx = _make_csv_ctx(tmp_path, [row])
        v = AddressValidationValidator()
        results = v.run(ctx)
        assert len(results) == 1
        result = results[0]
        assert result["ror_display_name"] == "Test Org"
        assert result["ror_id"] == "https://ror.org/001"
        assert result["geonames_id"] == "12345"
        assert result["csv_city"] == "Springfield"
        assert result["csv_country"] == "United States"
        assert result["geonames_city"] == "Shelbyville"
        assert result["geonames_country"] == "Canada"

    @patch("curation_validation.validators.address_validation.query_geonames_api")
    def test_csv_whitespace_handling(self, mock_api, tmp_path):
        mock_api.return_value = ("Springfield", "United States")
        row = _csv_row(geonames_id="  12345  ", city="  Springfield  ", country="  United States  ")
        ctx = _make_csv_ctx(tmp_path, [row])
        v = AddressValidationValidator()
        results = v.run(ctx)
        assert results == []
        mock_api.assert_called_once_with("12345", "testuser")


class TestAddressValidationEdgeCases:
    def test_returns_empty_when_no_input(self, tmp_path):
        ctx = ValidatorContext(
            csv_file=None,
            json_dir=None,
            output_dir=tmp_path,
            data_source=None,
            geonames_user="testuser",
        )
        v = AddressValidationValidator()
        results = v.run(ctx)
        assert results == []

    @patch("curation_validation.validators.address_validation.query_geonames_api")
    def test_prefers_json_over_csv(self, mock_api, tmp_path):
        mock_api.return_value = ("Shelbyville", "United States")

        json_dir = tmp_path / "json"
        json_dir.mkdir(parents=True, exist_ok=True)
        json_record = _json_record(display_name="JSON Org", city="Springfield",
                                    country="United States")
        (json_dir / "rec.json").write_text(json.dumps(json_record), encoding="utf-8")

        csv_file = tmp_path / "input.csv"
        fieldnames = ["id", "names.types.ror_display", "locations.geonames_id", "city", "country"]
        with open(csv_file, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerow(_csv_row(display_name="CSV Org"))

        ctx = ValidatorContext(
            csv_file=csv_file,
            json_dir=json_dir,
            output_dir=tmp_path / "output",
            data_source=None,
            geonames_user="testuser",
        )
        v = AddressValidationValidator()
        results = v.run(ctx)
        assert len(results) == 1
        assert results[0]["ror_display_name"] == "JSON Org"

    @patch("curation_validation.validators.address_validation.query_geonames_api")
    def test_geonames_id_converted_to_string(self, mock_api, tmp_path):
        mock_api.return_value = ("Springfield", "United States")
        record = _json_record(geonames_id=12345, city="Springfield", country="United States")
        ctx = _make_json_ctx(tmp_path, [record])
        v = AddressValidationValidator()
        v.run(ctx)
        mock_api.assert_called_once_with("12345", "testuser")


class TestGeonamesLookupBatching:
    @patch("curation_validation.validators.address_validation.query_geonames_api")
    def test_each_geonames_id_is_queried_once(self, mock_api, tmp_path):
        mock_api.side_effect = lambda geonames_id, username: {
            "1": ("Springfield", "United States"),
            "2": ("Paris", "France"),
        }[geonames_id]
        locations = [(1, "Wrong", "United States"), (2, "Paris", "France"),
                     (1, "Springfield", "United States"), (1, "Other", "United States")]
        records = [
            _json_record(ror_id=f"https://ror.org/0000000{i}", geonames_id=gid, city=city, country=country)
            for i, (gid, city, country) in enumerate(locations)
        ]
        results = AddressValidationValidator().run(_make_json_ctx(tmp_path, records))

        assert sorted(call.args for call in mock_api.call_args_list) == [("1", "testuser"), ("2", "testuser")]
        assert [(r["ror_id"], r["csv_city"], r["issue"]) for r in results] == [
            ("https://ror.org/00000000", "Wrong", "city mismatch"),
            ("https://ror.org/00000003", "Other", "city mismatch"),
        ]

    @patch("curation_validation.validators.address_validation.query_geonames_api")
    def test_shared_invalid_id_reported_for_every_row(self, mock_api, tmp_path):
        mock_api.return_value = (GEONAMES_INVALID_ID, GEONAMES_INVALID_ID)
        rows = [_csv_row(ror_id=f"r{i}", geonames_id="999") for i in range(3)]
        results = AddressValidationValidator().run(_make_csv_ctx(tmp_path, rows))

        mock_api.assert_called_once_with("999", "testuser")
        assert [r["ror_id"] for r in results] == ["r0", "r1", "r2"]
        assert all(r["issue"] == "Invalid Geonames ID - 999 does not exist in GeoNames" for r in results)


class FakeAddressDecisionsClient:
    """In-memory DecisionsClient double keyed by (input_city, geonames_city, input_country, geonames_country)."""

    def __init__(self, outcomes: dict[tuple[str, str, str, str], float | str]):
        self.outcomes = outcomes
        self.calls: list[dict] = []

    def decide(self, input, questions, **kwargs):
        self.calls.append({"input": input, "questions": list(questions), "kwargs": kwargs})
        answers = []
        for q in questions:
            data = q.instructions[1].data
            key = (
                data["input_city"],
                data["geonames_city"],
                data["input_country"],
                data["geonames_country"],
            )
            outcome = self.outcomes.get(key, 1.0)
            if outcome == "refusal":
                answers.append(RefusalAnswer(name=q.name))
            else:
                answers.append(PredicateAnswer(name=q.name, probability=float(outcome)))
        return DecisionResponse(
            model="gpt-6-luna",
            answers=tuple(answers),
            usage=DecisionUsage(input_tokens=40, total_tokens=40),
        )


class TestAddressValidationDecisionsAPI:
    @patch("curation_validation.validators.address_validation.query_geonames_api")
    def test_filters_benign_variants_keeps_real_mismatches_and_deduplicates_questions(
        self, mock_api, tmp_path
    ):
        mock_api.side_effect = lambda gid, user: {
            "1": ("München", "Germany"),
            "2": ("Chicago", "United States"),
        }[gid]
        rows = [
            _csv_row(ror_id="r1", geonames_id="1", city="Munich", country="Germany"),
            _csv_row(ror_id="r2", geonames_id="1", city="Munich", country="Germany"),
            _csv_row(ror_id="r3", geonames_id="2", city="Boston", country="United States"),
        ]
        client = FakeAddressDecisionsClient({
            ("Munich", "München", "Germany", "Germany"): 0.03,
            ("Boston", "Chicago", "United States", "United States"): 0.97,
        })
        ctx = _make_csv_ctx(tmp_path, rows, decisions_client=client)

        results = AddressValidationValidator().run(ctx)

        assert len(client.calls) == 1
        assert client.calls[0]["kwargs"]["prompt_cache_key"] == DECISIONS_PROMPT_CACHE_KEY
        # Two identical Munich->München rows deduplicated into one question + Boston->Chicago.
        assert len(client.calls[0]["questions"]) == 2
        assert len(results) == 1
        assert results[0]["ror_id"] == "r3"
        assert results[0]["discrepancy_probability"] == 0.97

    @patch("curation_validation.validators.address_validation.query_geonames_api")
    def test_keeps_hard_errors_without_sending_them_to_decisions_api(self, mock_api, tmp_path):
        mock_api.side_effect = lambda gid, user: {
            "bad": (GEONAMES_INVALID_ID, GEONAMES_INVALID_ID),
            "err": ("", ""),
            "ok_variant": ("Zürich", "Switzerland"),
        }[gid]
        rows = [
            _csv_row(ror_id="r_invalid", geonames_id="bad", city="X", country="Y"),
            _csv_row(ror_id="r_variant", geonames_id="ok_variant", city="Zurich", country="Switzerland"),
            _csv_row(ror_id="r_api_err", geonames_id="err", city="X", country="Y"),
        ]
        client = FakeAddressDecisionsClient({
            ("Zurich", "Zürich", "Switzerland", "Switzerland"): 0.02,
        })
        ctx = _make_csv_ctx(tmp_path, rows, decisions_client=client)

        results = AddressValidationValidator().run(ctx)

        assert len(client.calls) == 1
        assert len(client.calls[0]["questions"]) == 1
        assert [(r["ror_id"], r["discrepancy_probability"]) for r in results] == [
            ("r_invalid", ""),
            ("r_api_err", ""),
        ]

    @patch("curation_validation.validators.address_validation.query_geonames_api")
    def test_only_hard_errors_makes_no_decisions_api_calls(self, mock_api, tmp_path):
        mock_api.return_value = (GEONAMES_INVALID_ID, GEONAMES_INVALID_ID)
        rows = [_csv_row(ror_id="r1", geonames_id="999")]
        client = FakeAddressDecisionsClient({})
        ctx = _make_csv_ctx(tmp_path, rows, decisions_client=client)

        results = AddressValidationValidator().run(ctx)

        assert len(results) == 1
        assert results[0]["discrepancy_probability"] == ""
        assert client.calls == []

    @patch("curation_validation.validators.address_validation.query_geonames_api")
    def test_refusal_kept_fail_open_and_logged(self, mock_api, tmp_path, caplog):
        mock_api.return_value = ("Shelbyville", "United States")
        records = [
            _json_record(ror_id="https://ror.org/001", geonames_id=12345,
                         city="Springfield", country="United States"),
        ]
        client = FakeAddressDecisionsClient({
            ("Springfield", "Shelbyville", "United States", "United States"): "refusal",
        })
        ctx = _make_json_ctx(tmp_path, records, decisions_client=client)

        results = AddressValidationValidator().run(ctx)

        assert len(results) == 1
        assert results[0]["discrepancy_probability"] == "refusal"
        assert "refused" in caplog.text.lower()

    @patch("curation_validation.validators.address_validation.query_geonames_api")
    def test_decision_threshold_override(self, mock_api, tmp_path):
        mock_api.return_value = ("Shelbyville", "United States")
        rows = [_csv_row(ror_id="r1", geonames_id="1", city="Springfield", country="United States")]
        client = FakeAddressDecisionsClient({
            ("Springfield", "Shelbyville", "United States", "United States"): 0.65,
        })

        ctx_keep = _make_csv_ctx(tmp_path, rows, decisions_client=client, decision_threshold=0.5)
        assert len(AddressValidationValidator().run(ctx_keep)) == 1

        ctx_drop = _make_csv_ctx(tmp_path, rows, decisions_client=client, decision_threshold=0.8)
        assert AddressValidationValidator().run(ctx_drop) == []

    @patch("curation_validation.validators.address_validation.query_geonames_api")
    def test_standalone_populates_empty_probability(self, mock_api, tmp_path):
        mock_api.return_value = ("München", "Germany")
        rows = [_csv_row(ror_id="r1", geonames_id="1", city="Munich", country="Germany")]
        ctx = _make_csv_ctx(tmp_path, rows, decisions_client=None)

        results = AddressValidationValidator().run(ctx)

        assert len(results) == 1
        assert results[0]["discrepancy_probability"] == ""

    def test_invalid_threshold_raises(self):
        client = FakeAddressDecisionsClient({})
        with pytest.raises(ValueError, match="between 0.0 and 1.0"):
            filter_address_discrepancies_with_decisions([], client, threshold=-0.1)
        assert DEFAULT_DECISION_THRESHOLD == 0.5
