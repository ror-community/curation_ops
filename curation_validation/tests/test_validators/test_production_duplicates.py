import csv
import json
import random
from unittest.mock import MagicMock, patch

import pytest
from thefuzz import fuzz

from curation_validation.core.decisions import (
    DecisionRequest,
    DecisionResponse,
    DecisionUsage,
    PredicateAnswer,
    RefusalAnswer,
)
from curation_validation.core.geonames import MAX_WORKERS
from curation_validation.core.loader import DataSource
from curation_validation.core.normalize import normalize_text, normalize_url
from curation_validation.validators.base import ValidatorContext
from curation_validation.validators.production_duplicates import (
    DECISIONS_PROMPT_CACHE_KEY,
    DEFAULT_DECISION_THRESHOLD,
    FUZZY_THRESHOLD,
    ProductionDuplicatesValidator,
    build_duplicate_decision_request,
    build_geonames_country_index,
    build_geonames_details_index,
    build_url_index,
    clean_name,
    filter_duplicates_with_decisions,
    find_production_duplicates,
    get_all_names_from_result,
    get_country_code_from_result,
    get_ror_display_name,
    get_website_url,
    get_website_urls,
    parse_csv_names,
    parse_csv_website_urls,
    resolve_countries,
    summarize_input_record,
    summarize_ror_record,
)

GEONAMES_CLIENT = "curation_validation.validators.production_duplicates.GeoNamesClient"

# geonames IDs used by the default data source, with their country codes.
NYC, BERLIN, PARIS, TOKYO = 5128581, 2950159, 2988507, 1850147


def _ror_record(
    ror_id,
    display_name,
    country_code="US",
    geonames_id=None,
    aliases=None,
    labels=None,
    acronyms=None,
    status="active",
    website_url=None,
    website_urls=None,
    city=None,
    country_name=None,
    types=None,
    established=None,
    external_ids=None,
    relationships=None,
    domains=None,
):
    names = [{"value": display_name, "types": ["ror_display", "label"]}]
    for alias in aliases or []:
        names.append({"value": alias, "types": ["alias"]})
    for label in labels or []:
        names.append({"value": label, "types": ["label"]})
    for acronym in acronyms or []:
        names.append({"value": acronym, "types": ["acronym"]})
    details = {}
    if country_code is not None:
        details["country_code"] = country_code
    if city is not None:
        details["name"] = city
    if country_name is not None:
        details["country_name"] = country_name
    location = {"geonames_details": details}
    if geonames_id is not None:
        location["geonames_id"] = geonames_id
    links = []
    if website_url:
        links.append({"type": "website", "value": website_url})
    for url in website_urls or []:
        links.append({"type": "website", "value": url})
    record = {
        "id": ror_id,
        "status": status,
        "names": names,
        "locations": [location],
        "links": links,
    }
    if types is not None:
        record["types"] = types
    if established is not None:
        record["established"] = established
    if external_ids is not None:
        record["external_ids"] = external_ids
    if relationships is not None:
        record["relationships"] = relationships
    if domains is not None:
        record["domains"] = domains
    return record


def _data_source(*records):
    anchors = [
        _ror_record(
            "https://ror.org/anchorus", "Anchor US", "US", NYC,
            city="New York", country_name="United States",
        ),
        _ror_record(
            "https://ror.org/anchorde", "Anchor DE", "DE", BERLIN,
            city="Berlin", country_name="Germany",
        ),
        _ror_record(
            "https://ror.org/anchorfr", "Anchor FR", "FR", PARIS,
            city="Paris", country_name="France",
        ),
        _ror_record(
            "https://ror.org/anchorjp", "Anchor JP", "JP", TOKYO,
            city="Tokyo", country_name="Japan",
        ),
    ]
    return DataSource(anchors + list(records))


def _input_json(
    display_name,
    geonames_id=NYC,
    aliases=None,
    labels=None,
    acronyms=None,
    country_code=None,
    ror_id="",
    website_url=None,
    website_urls=None,
    city=None,
    types=None,
):
    record = _ror_record(
        ror_id,
        display_name,
        country_code,
        geonames_id,
        aliases=aliases,
        labels=labels,
        acronyms=acronyms,
        website_url=website_url,
        website_urls=website_urls,
        city=city,
        types=types,
    )
    if country_code is None and city is None:
        del record["locations"][0]["geonames_details"]
    if geonames_id is None and country_code is None:
        record["locations"] = []
    record["id"] = ror_id
    return record


def _make_json_ctx(
    tmp_path,
    records,
    data_source,
    geonames_user="testuser",
    decisions_client=None,
    decision_threshold=None,
):
    json_dir = tmp_path / "json"
    json_dir.mkdir(parents=True, exist_ok=True)
    for i, record in enumerate(records):
        (json_dir / f"rec{i:04d}.json").write_text(json.dumps(record), encoding="utf-8")
    return ValidatorContext(
        csv_file=None,
        json_dir=json_dir,
        output_dir=tmp_path / "output",
        data_source=data_source,
        geonames_user=geonames_user,
        decisions_client=decisions_client,
        decision_threshold=decision_threshold,
    )


def _csv_row(
    display_name,
    geonames_id="",
    aliases="",
    labels="",
    html_url="",
    website="",
    record_id="",
    city="",
    country="",
    types="",
):
    return {
        "id": record_id,
        "html_url": html_url,
        "names.types.ror_display": display_name,
        "names.types.alias": aliases,
        "names.types.label": labels,
        "links.type.website": website,
        "locations.geonames_id": str(geonames_id),
        "city": city,
        "country": country,
        "types": types,
    }


def _make_csv_ctx(
    tmp_path,
    rows,
    data_source,
    geonames_user="testuser",
    decisions_client=None,
    decision_threshold=None,
):
    csv_file = tmp_path / "input.csv"
    if not rows:
        csv_file.write_text("", encoding="utf-8")
    else:
        with open(csv_file, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            writer.writeheader()
            writer.writerows(rows)
    return ValidatorContext(
        csv_file=csv_file,
        json_dir=None,
        output_dir=tmp_path / "output",
        data_source=data_source,
        geonames_user=geonames_user,
        decisions_client=decisions_client,
        decision_threshold=decision_threshold,
    )


class FakeDecisionsClient:
    """In-memory DecisionsClient double mapping candidate ROR ID -> answer."""

    def __init__(self, scores_by_ror_id: dict[str, float | str]):
        self.scores_by_ror_id = scores_by_ror_id
        self.received_requests: list[DecisionRequest] = []

    def decide_batch(self, requests_list):
        self.received_requests.extend(requests_list)
        responses = []
        for req in requests_list:
            answers = []
            for q in req.questions:
                cand_json = q.instructions[1].data
                ror_id = cand_json.get("id", "")
                outcome = self.scores_by_ror_id.get(ror_id, 0.0)
                if outcome == "refusal":
                    answers.append(RefusalAnswer(name=q.name))
                else:
                    answers.append(PredicateAnswer(name=q.name, probability=float(outcome)))
            responses.append(
                DecisionResponse(
                    model="gpt-6-luna",
                    answers=tuple(answers),
                    usage=DecisionUsage(input_tokens=50, total_tokens=50),
                )
            )
        return responses


class TestProductionDuplicatesMetadata:
    def test_name(self):
        assert ProductionDuplicatesValidator().name == "production-duplicates"

    def test_supported_formats(self):
        assert ProductionDuplicatesValidator().supported_formats == {"csv", "json"}

    def test_requires_geonames(self):
        assert ProductionDuplicatesValidator().requires_geonames is True

    def test_requires_data_source(self):
        assert ProductionDuplicatesValidator().requires_data_source is True

    def test_output_filename(self):
        assert ProductionDuplicatesValidator().output_filename == "production_duplicates.csv"

    def test_output_fields(self):
        assert ProductionDuplicatesValidator().output_fields == [
            "issue_url",
            "input_id",
            "input_display_name",
            "matched_ror_id",
            "matched_display_name",
            "match_type",
            "matched_input_name",
            "matched_ror_name",
            "match_ratio",
            "input_url",
            "matched_url",
            "duplicate_probability",
        ]

    def test_can_run_without_geonames(self, tmp_path):
        ctx = ValidatorContext(None, None, tmp_path, _data_source(), None)
        can, msg = ProductionDuplicatesValidator().can_run(ctx)
        assert can is False
        assert "geonames" in msg.lower()

    def test_can_run_without_data_source(self, tmp_path):
        ctx = ValidatorContext(None, None, tmp_path, None, "testuser")
        can, msg = ProductionDuplicatesValidator().can_run(ctx)
        assert can is False
        assert "data-dump" in msg

    def test_can_run_with_geonames_and_data_source_standalone(self, tmp_path):
        ctx = ValidatorContext(None, None, tmp_path, _data_source(), "testuser")
        can, _ = ProductionDuplicatesValidator().can_run(ctx)
        assert can is True


class TestHelpers:
    def test_get_country_code_from_result(self):
        assert get_country_code_from_result(_ror_record("x", "Org", "US")) == "US"
        assert get_country_code_from_result({"locations": []}) is None
        assert get_country_code_from_result({}) is None
        assert get_country_code_from_result({"locations": [{}]}) is None
        assert get_country_code_from_result({"locations": [{"geonames_details": {}}]}) is None

    def test_get_ror_display_name(self):
        record = {
            "names": [
                {"value": "Alias", "types": ["alias"]},
                {"value": "Display Org", "types": ["ror_display"]},
            ]
        }
        assert get_ror_display_name(record) == "Display Org"
        assert get_ror_display_name({}) == ""

    def test_get_all_names_from_result(self):
        record = _ror_record(
            "x", "Main Org", "US",
            aliases=["Alias One"], labels=["Label One"], acronyms=["MO"],
        )
        assert get_all_names_from_result(record) == ["Main Org", "Alias One", "Label One"]
        assert get_all_names_from_result({"names": []}) == []
        assert get_all_names_from_result({}) == []

    def test_get_website_urls(self):
        record = {
            "links": [
                {"type": "wikipedia", "value": "https://en.wikipedia.org/wiki/Foo"},
                {"type": "website", "value": "https://example.com"},
                {"type": "website", "value": "https://alt.example.com"},
            ]
        }
        assert get_website_urls(record) == ["https://example.com", "https://alt.example.com"]
        assert get_website_url(record) == "https://example.com"
        assert get_website_url({}) is None

    def test_parse_csv_names_and_urls(self):
        row = {
            "names.types.ror_display": "University of Test",
            "names.types.alias": "UTest; Test University",
            "names.types.label": "Universite de Test;Test Uni",
            "links.type.website": "https://test.edu; https://alt.test.edu",
        }
        assert parse_csv_names(row) == [
            "University of Test", "UTest", "Test University", "Universite de Test", "Test Uni",
        ]
        assert parse_csv_website_urls(row) == ["https://test.edu", "https://alt.test.edu"]
        assert parse_csv_names({}) == []
        assert parse_csv_website_urls({}) == []

    def test_clean_name(self):
        assert clean_name("Some Name*en") == "Some Name"
        assert clean_name("Some Name") == "Some Name"
        assert clean_name("Name * extra") == "Name"
        assert clean_name("") == ""

    def test_constants(self):
        assert FUZZY_THRESHOLD == 85
        assert DEFAULT_DECISION_THRESHOLD == 0.5
        assert MAX_WORKERS == 5

    def test_build_geonames_indexes(self):
        records = [
            _ror_record("a", "A", "US", NYC, city="New York", country_name="United States"),
            _ror_record("b", "B", "DE", BERLIN, status="inactive"),
            {"id": "c", "locations": [
                {"geonames_id": PARIS, "geonames_details": {"country_code": "FR", "name": "Paris"}},
                {"geonames_id": TOKYO, "geonames_details": {"country_code": "JP"}},
            ]},
        ]
        assert build_geonames_country_index(records) == {
            str(NYC): "US", str(BERLIN): "DE", str(PARIS): "FR", str(TOKYO): "JP",
        }
        details = build_geonames_details_index(records)
        assert details[str(NYC)] == {
            "city": "New York",
            "country": "United States",
            "country_code": "US",
        }
        assert details[str(PARIS)] == {"city": "Paris", "country_code": "FR"}

    def test_build_url_index_keeps_multiple_records_per_url(self):
        records = [
            _ror_record("https://ror.org/001", "Org A", "US", website_url="https://shared.edu"),
            _ror_record("https://ror.org/002", "Org B", "US", website_url="https://www.shared.edu/dept"),
            _ror_record("https://ror.org/003", "No Site", "US"),
        ]
        index = build_url_index(records)
        assert index["//shared.edu"] == [
            (0, "https://shared.edu"),
            (1, "https://www.shared.edu/dept"),
        ]


class TestResolveCountries:
    def _info(self, geonames_id, country_code=None, issue_url="issue"):
        return {
            "issue_url": issue_url,
            "names": ["X"],
            "geonames_id": str(geonames_id) if geonames_id else "",
            "country_code": country_code,
        }

    @patch(GEONAMES_CLIENT)
    def test_ids_in_data_dump_need_no_api_call(self, mock_cls):
        records = _data_source().get_all_records()
        countries = resolve_countries([self._info(NYC), self._info(BERLIN)], records, "user")
        assert countries[str(NYC)] == "US"
        assert countries[str(BERLIN)] == "DE"
        mock_cls.assert_not_called()

    @patch(GEONAMES_CLIENT)
    def test_embedded_country_code_needs_no_api_call(self, mock_cls):
        countries = resolve_countries([self._info(424242, "NZ")], [], "user")
        assert countries["424242"] == "NZ"
        mock_cls.assert_not_called()

    @patch(GEONAMES_CLIENT)
    def test_empty_geonames_id_does_not_call_api(self, mock_cls):
        countries = resolve_countries([self._info("")], [], "user")
        assert countries == {}
        mock_cls.assert_not_called()

    @patch(GEONAMES_CLIENT)
    def test_unknown_ids_fall_back_to_geonames_once_each(self, mock_cls):
        client = MagicMock()
        client.get_country_code.side_effect = lambda gid, record_identifier="": {"111": "BR", "222": None}[gid]
        mock_cls.return_value = client
        infos = [
            self._info(111, issue_url="i1"),
            self._info(111, issue_url="i2"),
            self._info(222, issue_url="i3"),
        ]

        countries = resolve_countries(infos, [], "user")

        mock_cls.assert_called_once_with("user")
        assert countries["111"] == "BR"
        assert countries["222"] is None
        calls = sorted(call.args[0] for call in client.get_country_code.call_args_list)
        assert calls == ["111", "222"]
        client.get_country_code.assert_any_call("111", record_identifier="i1")


class TestProductionDuplicatesJSONStandalone:
    @patch(GEONAMES_CLIENT)
    def test_finds_name_duplicate_matching_country(self, mock_cls, tmp_path):
        ds = _data_source(
            _ror_record(
                "https://ror.org/existing001",
                "University of Testing",
                "US",
                website_url="https://existing.edu",
            )
        )
        ctx = _make_json_ctx(tmp_path, [_input_json("University of Testing", NYC)], ds)

        results = ProductionDuplicatesValidator().run(ctx)

        assert results == [{
            "issue_url": "University of Testing",
            "input_id": "",
            "input_display_name": "University of Testing",
            "matched_ror_id": "https://ror.org/existing001",
            "matched_display_name": "University of Testing",
            "match_type": "name",
            "matched_input_name": "University of Testing",
            "matched_ror_name": "University of Testing",
            "match_ratio": 100,
            "input_url": "",
            "matched_url": "https://existing.edu",
            "duplicate_probability": "",
        }]
        mock_cls.assert_not_called()

    def test_filters_name_match_by_country_mismatch(self, tmp_path):
        ds = _data_source(_ror_record("https://ror.org/existing001", "University of Testing", "GB"))
        ctx = _make_json_ctx(tmp_path, [_input_json("University of Testing", NYC)], ds)
        assert ProductionDuplicatesValidator().run(ctx) == []

    def test_finds_url_only_duplicate_even_across_countries_or_without_location(self, tmp_path):
        ds = _data_source(
            _ror_record(
                "https://ror.org/dump001",
                "Dump Org",
                "GB",
                website_url="https://www.Example.COM/about",
            )
        )
        record = _input_json(
            "Completely Different Name",
            geonames_id=None,
            website_url="http://example.com",
            ror_id="https://ror.org/input001",
        )
        ctx = _make_json_ctx(tmp_path, [record], ds)

        results = ProductionDuplicatesValidator().run(ctx)

        assert results == [{
            "issue_url": "Completely Different Name",
            "input_id": "https://ror.org/input001",
            "input_display_name": "Completely Different Name",
            "matched_ror_id": "https://ror.org/dump001",
            "matched_display_name": "Dump Org",
            "match_type": "url",
            "matched_input_name": "",
            "matched_ror_name": "",
            "match_ratio": "",
            "input_url": "http://example.com",
            "matched_url": "https://www.Example.COM/about",
            "duplicate_probability": "",
        }]

    def test_consolidates_name_and_url_match_into_single_row(self, tmp_path):
        ds = _data_source(
            _ror_record(
                "https://ror.org/existing001",
                "University of Testing",
                "US",
                aliases=["University of Testin"],
                website_url="https://www.testing.edu",
            )
        )
        record = _input_json(
            "University of Testing",
            NYC,
            aliases=["University of Testin"],
            website_url="http://testing.edu/home",
        )
        ctx = _make_json_ctx(tmp_path, [record], ds)

        results = ProductionDuplicatesValidator().run(ctx)

        assert len(results) == 1
        assert results[0]["match_type"] == "name+url"
        assert results[0]["matched_ror_id"] == "https://ror.org/existing001"
        assert results[0]["match_ratio"] == 100
        assert results[0]["input_url"] == "http://testing.edu/home"
        assert results[0]["matched_url"] == "https://www.testing.edu"

    def test_reports_all_ror_records_sharing_a_website_url(self, tmp_path):
        ds = _data_source(
            _ror_record("https://ror.org/a", "Shared Host Org A", "US", website_url="https://shared.edu"),
            _ror_record("https://ror.org/b", "Shared Host Org B", "US", website_url="https://shared.edu/lab"),
        )
        record = _input_json("New Institute", NYC, website_url="https://www.shared.edu/center")
        ctx = _make_json_ctx(tmp_path, [record], ds)

        results = ProductionDuplicatesValidator().run(ctx)

        assert [r["matched_ror_id"] for r in results] == [
            "https://ror.org/a",
            "https://ror.org/b",
        ]
        assert all(r["match_type"] == "url" for r in results)

    def test_url_match_includes_inactive_records_while_name_match_only_active(self, tmp_path):
        ds = _data_source(
            _ror_record("https://ror.org/inact_name", "University of Testing", "US", status="inactive"),
            _ror_record(
                "https://ror.org/inact_url",
                "Old Org Name",
                "US",
                status="inactive",
                website_url="https://testing.edu",
            ),
        )
        record = _input_json("University of Testing", NYC, website_url="https://testing.edu")
        ctx = _make_json_ctx(tmp_path, [record], ds)

        results = ProductionDuplicatesValidator().run(ctx)

        assert [(r["matched_ror_id"], r["match_type"]) for r in results] == [
            ("https://ror.org/inact_url", "url"),
        ]

    def test_picks_highest_scoring_name_match_for_record_pair(self, tmp_path):
        ds = _data_source(
            _ror_record(
                "https://ror.org/x",
                "University of Testin",
                "US",
                aliases=["University of Testing"],
            )
        )
        ctx = _make_json_ctx(tmp_path, [_input_json("University of Testing", NYC)], ds)
        results = ProductionDuplicatesValidator().run(ctx)
        assert len(results) == 1
        assert results[0]["matched_ror_name"] == "University of Testing"
        assert results[0]["match_ratio"] == 100

    def test_two_input_records_matching_same_ror_id_are_both_reported(self, tmp_path):
        ds = _data_source(_ror_record("https://ror.org/x", "Shared Name Institute", "US"))
        records = [
            _input_json("Shared Name Institute", NYC),
            _input_json("Shared Name Institute", NYC),
        ]
        ctx = _make_json_ctx(tmp_path, records, ds)
        results = ProductionDuplicatesValidator().run(ctx)
        assert len(results) == 2

    def test_matches_aliases_labels_and_excludes_acronyms(self, tmp_path):
        ds = _data_source(
            _ror_record("https://ror.org/a", "Technische Universitat Berlin", "DE"),
            _ror_record("https://ror.org/b", "TU Berlin", "DE"),
            _ror_record("https://ror.org/c", "Technical University of Berlin", "DE"),
            _ror_record("https://ror.org/d", "TUB", "DE"),
            _ror_record("https://ror.org/e", "Unrelated", "DE", acronyms=["Technische Universitat Berlin"]),
        )
        record = _input_json(
            "Technische Universitat Berlin",
            BERLIN,
            aliases=["TU Berlin"],
            labels=["Technical University of Berlin"],
            acronyms=["TUB"],
        )
        ctx = _make_json_ctx(tmp_path, [record], ds)
        results = ProductionDuplicatesValidator().run(ctx)
        assert [r["matched_ror_id"] for r in results] == [
            "https://ror.org/a",
            "https://ror.org/b",
            "https://ror.org/c",
        ]

    def test_fuzzy_match_reports_thefuzz_score(self, tmp_path):
        ds = _data_source(_ror_record("https://ror.org/x", "University of Testin", "US"))
        ctx = _make_json_ctx(tmp_path, [_input_json("University of Testing", NYC)], ds)
        results = ProductionDuplicatesValidator().run(ctx)
        expected = fuzz.ratio(normalize_text("University of Testing"), normalize_text("University of Testin"))
        assert [r["match_ratio"] for r in results] == [expected]

    def test_ordering_prefers_name_and_url_then_url_then_name(self, tmp_path):
        ds = _data_source(
            _ror_record("https://ror.org/name_only", "University of Testing", "US"),
            _ror_record("https://ror.org/url_only", "Different Org", "US", website_url="https://testing.edu"),
            _ror_record("https://ror.org/both", "University of Testing", "US", website_url="https://testing.edu"),
        )
        record = _input_json("University of Testing", NYC, website_url="https://testing.edu")
        ctx = _make_json_ctx(tmp_path, [record], ds)

        results = ProductionDuplicatesValidator().run(ctx)

        assert [(r["matched_ror_id"], r["match_type"]) for r in results] == [
            ("https://ror.org/both", "name+url"),
            ("https://ror.org/url_only", "url"),
            ("https://ror.org/name_only", "name"),
        ]

    @patch(GEONAMES_CLIENT)
    def test_geonames_fallback_for_ids_not_found_locally(self, mock_cls, tmp_path):
        client = MagicMock()
        client.get_country_code.return_value = "NZ"
        mock_cls.return_value = client
        ds = _data_source(_ror_record("https://ror.org/x", "Auckland Testing Trust", "NZ"))
        ctx = _make_json_ctx(tmp_path, [_input_json("Auckland Testing Trust", 2193733)], ds)

        results = ProductionDuplicatesValidator().run(ctx)

        client.get_country_code.assert_called_once_with("2193733", record_identifier="Auckland Testing Trust")
        assert [r["matched_ror_id"] for r in results] == ["https://ror.org/x"]

    def test_update_record_matches_itself_in_production(self, tmp_path):
        existing = _ror_record("https://ror.org/x", "Test University", "US", NYC)
        ctx = _make_json_ctx(tmp_path, [existing], _data_source(existing))
        results = ProductionDuplicatesValidator().run(ctx)
        assert [r["matched_ror_id"] for r in results] == ["https://ror.org/x"]


class TestProductionDuplicatesCSVStandalone:
    def test_finds_name_and_url_duplicates_in_csv(self, tmp_path):
        ds = _data_source(
            _ror_record(
                "https://ror.org/existing001",
                "University of Testing",
                "US",
                website_url="https://testing.edu",
            ),
            _ror_record(
                "https://ror.org/existing002",
                "Other Institute",
                "GB",
                website_url="https://shared.org",
            ),
        )
        rows = [
            _csv_row(
                "University of Testing*en",
                NYC,
                html_url="https://github.com/x/1",
                website="https://www.testing.edu",
            ),
            _csv_row(
                "Brand New Org*en",
                "",
                html_url="https://github.com/x/2",
                website="http://shared.org/path",
            ),
        ]
        results = ProductionDuplicatesValidator().run(_make_csv_ctx(tmp_path, rows, ds))

        assert len(results) == 2
        assert results[0] == {
            "issue_url": "https://github.com/x/1",
            "input_id": "",
            "input_display_name": "University of Testing*en",
            "matched_ror_id": "https://ror.org/existing001",
            "matched_display_name": "University of Testing",
            "match_type": "name+url",
            "matched_input_name": "University of Testing*en",
            "matched_ror_name": "University of Testing",
            "match_ratio": 100,
            "input_url": "https://www.testing.edu",
            "matched_url": "https://testing.edu",
            "duplicate_probability": "",
        }
        assert results[1]["issue_url"] == "https://github.com/x/2"
        assert results[1]["matched_ror_id"] == "https://ror.org/existing002"
        assert results[1]["match_type"] == "url"
        assert results[1]["match_ratio"] == ""
        assert results[1]["input_url"] == "http://shared.org/path"
        assert results[1]["matched_url"] == "https://shared.org"

    def test_csv_strips_language_marker_but_reports_raw_input_name(self, tmp_path):
        ds = _data_source(_ror_record("https://ror.org/x", "University of Paris", "FR"))
        rows = [_csv_row("Universite de Paris", PARIS, labels="University of Paris*en")]
        results = ProductionDuplicatesValidator().run(_make_csv_ctx(tmp_path, rows, ds))
        assert [(r["matched_input_name"], r["match_ratio"]) for r in results] == [
            ("University of Paris*en", 100),
        ]

    def test_csv_multiple_rows_in_input_order(self, tmp_path):
        ds = _data_source(
            _ror_record("https://ror.org/a", "University of Testing", "US"),
            _ror_record("https://ror.org/b", "Berlin Testing Institute", "DE"),
        )
        rows = [
            _csv_row("Berlin Testing Institute", BERLIN),
            _csv_row("Completely Novel Organization", NYC),
            _csv_row("University of Testing", NYC),
        ]
        results = ProductionDuplicatesValidator().run(_make_csv_ctx(tmp_path, rows, ds))
        assert [r["matched_ror_id"] for r in results] == ["https://ror.org/b", "https://ror.org/a"]


class TestRecordSummarization:
    def test_summarize_ror_record_includes_identity_fields_and_drops_admin(self):
        record = {
            "id": "https://ror.org/00test123",
            "status": "active",
            "types": ["education"],
            "names": [
                {"value": "Test University", "types": ["label"]},
                {"value": "Test University", "types": ["ror_display"]},
                {"value": "Testing Uni", "types": ["alias"]},
                {"value": "Université de Test", "types": ["label"]},
                {"value": "TU", "types": ["acronym"]},
            ],
            "links": [
                {"type": "website", "value": "https://test.edu"},
                {"type": "wikipedia", "value": "https://en.wikipedia.org/wiki/Test_University"},
            ],
            "domains": ["test.edu"],
            "established": 1995,
            "locations": [
                {
                    "geonames_id": 5128581,
                    "geonames_details": {
                        "name": "New York",
                        "country_subdivision_name": "New York",
                        "country_name": "United States",
                        "country_code": "US",
                    },
                }
            ],
            "external_ids": [
                {"type": "wikidata", "all": ["Q123"], "preferred": "Q123"},
            ],
            "relationships": [
                {"type": "parent", "label": "State System", "id": "https://ror.org/parent1"},
            ],
            "admin": {"created": {"date": "2020-01-01"}},
        }

        summary = summarize_ror_record(record)

        assert "admin" not in summary
        assert summary["id"] == "https://ror.org/00test123"
        assert summary["names"] == {
            "ror_display": "Test University",
            "aliases": ["Testing Uni"],
            "labels": ["Université de Test"],
            "acronyms": ["TU"],
        }
        assert summary["links"] == {
            "website": "https://test.edu",
            "wikipedia": "https://en.wikipedia.org/wiki/Test_University",
        }
        assert summary["locations"] == [{
            "geonames_id": "5128581",
            "city": "New York",
            "subdivision": "New York",
            "country": "United States",
            "country_code": "US",
        }]
        assert summary["external_ids"] == {"wikidata": ["Q123"]}
        assert summary["relationships"] == [
            {"type": "parent", "label": "State System", "id": "https://ror.org/parent1"}
        ]

    def test_summarize_input_record_csv_enriches_location_from_dump_index(self):
        row = _csv_row(
            "Test University*en",
            NYC,
            aliases="Test Uni*en",
            website="https://test.edu",
            types="education",
        )
        info = {
            "issue_url": "https://github.com/org/issues/1",
            "input_id": "",
            "display_name": "Test University*en",
            "names": ["Test University*en", "Test Uni*en"],
            "urls": ["https://test.edu"],
            "geonames_id": str(NYC),
            "country_code": None,
            "source_format": "csv",
            "raw_record": row,
        }
        records = _data_source().get_all_records()
        details_index = build_geonames_details_index(records)
        countries = build_geonames_country_index(records)

        summary = summarize_input_record(info, details_index, countries)

        assert summary["names"] == {
            "ror_display": "Test University",
            "aliases": ["Test Uni"],
        }
        assert summary["types"] == ["education"]
        assert summary["links"] == {"website": "https://test.edu"}
        assert summary["locations"] == [{
            "geonames_id": str(NYC),
            "city": "New York",
            "country": "United States",
            "country_code": "US",
        }]


class TestDecisionsAPIFiltering:
    def test_filters_false_positives_and_batches_candidates_per_input_record(self, tmp_path):
        ds = _data_source(
            _ror_record(
                "https://ror.org/parent",
                "Harvard University",
                "US",
                NYC,
                website_url="https://harvard.edu",
                types=["education"],
            ),
            _ror_record(
                "https://ror.org/true_dup",
                "Harvard Medical School",
                "US",
                NYC,
                website_url="https://harvard.edu/med",
                types=["education"],
            ),
            _ror_record(
                "https://ror.org/sibling",
                "Harvard Law School",
                "US",
                NYC,
                website_url="https://harvard.edu/law",
                types=["education"],
            ),
        )
        record = _input_json(
            "Harvard Medical School",
            NYC,
            website_url="https://harvard.edu/hms",
            types=["education"],
        )
        fake_client = FakeDecisionsClient({
            "https://ror.org/parent": 0.08,
            "https://ror.org/true_dup": 0.96,
            "https://ror.org/sibling": 0.03,
        })
        ctx = _make_json_ctx(tmp_path, [record], ds, decisions_client=fake_client)

        results = ProductionDuplicatesValidator().run(ctx)

        assert len(fake_client.received_requests) == 1
        req = fake_client.received_requests[0]
        assert req.prompt_cache_key == DECISIONS_PROMPT_CACHE_KEY
        assert len(req.questions) == 3
        assert req.input[0].role == "developer"
        assert req.input[1].role == "user"
        assert req.input[1].content[1].data["names"]["ror_display"] == "Harvard Medical School"

        assert len(results) == 1
        assert results[0]["matched_ror_id"] == "https://ror.org/true_dup"
        assert results[0]["match_type"] == "name+url"
        assert results[0]["duplicate_probability"] == 0.96

    def test_threshold_controls_filtering_and_orders_descending_by_probability(self, tmp_path):
        ds = _data_source(
            _ror_record("https://ror.org/low", "Test Institute Alpha", "US", website_url="https://test.org"),
            _ror_record("https://ror.org/mid", "Test Institute Beta", "US", website_url="https://test.org"),
            _ror_record("https://ror.org/high", "Test Institute Gamma", "US", website_url="https://test.org"),
        )
        record = _input_json("Test Institute", NYC, website_url="https://test.org")
        fake_client = FakeDecisionsClient({
            "https://ror.org/low": 0.40,
            "https://ror.org/mid": 0.65,
            "https://ror.org/high": 0.91,
        })

        ctx_default = _make_json_ctx(tmp_path, [record], ds, decisions_client=fake_client)
        results_default = ProductionDuplicatesValidator().run(ctx_default)
        assert [(r["matched_ror_id"], r["duplicate_probability"]) for r in results_default] == [
            ("https://ror.org/high", 0.91),
            ("https://ror.org/mid", 0.65),
        ]

        ctx_strict = _make_json_ctx(
            tmp_path, [record], ds, decisions_client=fake_client, decision_threshold=0.8
        )
        results_strict = ProductionDuplicatesValidator().run(ctx_strict)
        assert [(r["matched_ror_id"], r["duplicate_probability"]) for r in results_strict] == [
            ("https://ror.org/high", 0.91),
        ]

    def test_refusal_is_kept_fail_open(self, tmp_path, caplog):
        ds = _data_source(
            _ror_record("https://ror.org/refused", "Org One", "US", website_url="https://example.org"),
            _ror_record("https://ror.org/confirmed", "Org Two", "US", website_url="https://example.org"),
            _ror_record("https://ror.org/rejected", "Org Three", "US", website_url="https://example.org"),
        )
        record = _input_json("Candidate Org", NYC, website_url="https://example.org")
        fake_client = FakeDecisionsClient({
            "https://ror.org/refused": "refusal",
            "https://ror.org/confirmed": 0.88,
            "https://ror.org/rejected": 0.05,
        })
        ctx = _make_json_ctx(tmp_path, [record], ds, decisions_client=fake_client)

        results = ProductionDuplicatesValidator().run(ctx)

        assert [(r["matched_ror_id"], r["duplicate_probability"]) for r in results] == [
            ("https://ror.org/confirmed", 0.88),
            ("https://ror.org/refused", "refusal"),
        ]
        assert "refused" in caplog.text.lower()

    def test_no_candidates_makes_no_decisions_api_calls(self, tmp_path):
        ds = _data_source(_ror_record("https://ror.org/x", "Completely Unrelated", "US"))
        record = _input_json("Brand New Unique Organization", NYC, website_url="https://unique.org")
        fake_client = FakeDecisionsClient({})
        ctx = _make_json_ctx(tmp_path, [record], ds, decisions_client=fake_client)

        results = ProductionDuplicatesValidator().run(ctx)

        assert results == []
        assert fake_client.received_requests == []

    def test_invalid_threshold_raises(self):
        fake_client = FakeDecisionsClient({})
        with pytest.raises(ValueError, match="between 0.0 and 1.0"):
            filter_duplicates_with_decisions([], [], [], {}, fake_client, threshold=1.5)

    def test_csv_input_uses_decisions_api_with_full_row_context(self, tmp_path):
        ds = _data_source(
            _ror_record(
                "https://ror.org/same",
                "University of Testing",
                "US",
                NYC,
                city="New York",
                website_url="https://testing.edu",
            ),
            _ror_record(
                "https://ror.org/diff_city",
                "University of Testing",
                "US",
                999,
                city="Chicago",
                website_url="https://testing-chicago.edu",
            ),
        )
        rows = [
            _csv_row(
                "University of Testing*en",
                NYC,
                html_url="https://github.com/org/issues/42",
                website="https://testing.edu",
                city="New York",
                country="United States",
            )
        ]
        fake_client = FakeDecisionsClient({
            "https://ror.org/same": 0.97,
            "https://ror.org/diff_city": 0.12,
        })
        ctx = _make_csv_ctx(tmp_path, rows, ds, decisions_client=fake_client)

        results = ProductionDuplicatesValidator().run(ctx)

        assert len(results) == 1
        assert results[0]["matched_ror_id"] == "https://ror.org/same"
        assert results[0]["duplicate_probability"] == 0.97
        sent_input = fake_client.received_requests[0].input[1].content[1].data
        assert sent_input["locations"][0]["city"] == "New York"
        assert sent_input["links"]["website"] == "https://testing.edu"


class TestProductionDuplicatesEdgeCases:
    def test_returns_empty_when_no_input(self, tmp_path):
        ctx = ValidatorContext(None, None, tmp_path, None, "testuser")
        assert ProductionDuplicatesValidator().run(ctx) == []

    def test_prefers_json_over_csv(self, tmp_path):
        ds = _data_source(
            _ror_record("https://ror.org/j", "JSON Org Name", "US"),
            _ror_record("https://ror.org/c", "CSV Org Name", "US"),
        )
        ctx = _make_json_ctx(tmp_path, [_input_json("JSON Org Name", NYC)], ds)
        csv_ctx = _make_csv_ctx(tmp_path, [_csv_row("CSV Org Name", NYC)], ds)
        ctx.csv_file = csv_ctx.csv_file
        results = ProductionDuplicatesValidator().run(ctx)
        assert [r["matched_input_name"] for r in results] == ["JSON Org Name"]

    def test_record_with_no_locations_and_no_url_is_skipped(self, tmp_path):
        record = _input_json("No Location Org", geonames_id=None)
        ctx = _make_json_ctx(tmp_path, [record], _data_source())
        assert ProductionDuplicatesValidator().run(ctx) == []

    def test_record_with_only_acronym_and_no_url_is_skipped(self, tmp_path):
        record = _input_json("ignored", NYC)
        record["names"] = [{"value": "ACR", "types": ["acronym"]}]
        ctx = _make_json_ctx(tmp_path, [record], _data_source(_ror_record("x", "ACR", "US")))
        assert ProductionDuplicatesValidator().run(ctx) == []

    def test_name_that_normalizes_to_empty_is_skipped(self, tmp_path):
        ds = _data_source(_ror_record("https://ror.org/x", "!!!", "US"))
        ctx = _make_json_ctx(tmp_path, [_input_json("???", NYC)], ds)
        assert ProductionDuplicatesValidator().run(ctx) == []


def _brute_force(record_infos, records, countries):
    """Brute-force reference for consolidated name + URL matching."""
    found = {}
    for rec_pos, info in enumerate(record_infos):
        country = countries.get(info["geonames_id"]) if info.get("geonames_id") else None
        for ror_pos, record in enumerate(records):
            best_name = None
            if country and record.get("status") == "active" and get_country_code_from_result(record) == country:
                for name_pos, input_name in enumerate(info.get("names", [])):
                    norm_in = normalize_text(clean_name(input_name))
                    if not norm_in:
                        continue
                    for ror_name_pos, ror_name in enumerate(get_all_names_from_result(record)):
                        norm_ror = normalize_text(ror_name)
                        if not norm_ror:
                            continue
                        score = fuzz.ratio(norm_in, norm_ror)
                        if score >= FUZZY_THRESHOLD:
                            cand = (-score, name_pos, ror_name_pos, input_name, ror_name, score)
                            if best_name is None or cand[:3] < best_name[:3]:
                                best_name = cand

            url_match = None
            for in_url in info.get("urls", []):
                norm_in_url = normalize_url(in_url)
                if not norm_in_url:
                    continue
                for ror_url in get_website_urls(record):
                    if normalize_url(ror_url) == norm_in_url:
                        url_match = (in_url, ror_url)
                        break
                if url_match:
                    break

            if best_name is not None or url_match is not None:
                if best_name and url_match:
                    match_type = "name+url"
                elif url_match:
                    match_type = "url"
                else:
                    match_type = "name"
                found[(info["issue_url"], record["id"])] = (
                    match_type,
                    best_name[3] if best_name else "",
                    best_name[4] if best_name else "",
                    best_name[5] if best_name else "",
                )
    return found


@pytest.mark.parametrize("seed", range(5))
def test_matches_brute_force_search(seed):
    rng = random.Random(seed)
    words = [
        "University", "Institute", "of", "Testing", "Research", "National", "Centre",
        "Center", "Hospital", "Berlin", "Paris", "Société", "大学", "College",
    ]
    countries_pool = ["US", "DE", "FR"]
    domains_pool = [f"https://org{i}.edu" for i in range(40)]

    def name():
        return " ".join(rng.choice(words) for _ in range(rng.randint(2, 4)))

    records = []
    for k in range(250):
        records.append(_ror_record(
            f"https://ror.org/r{k}",
            name(),
            rng.choice(countries_pool),
            aliases=[name() for _ in range(rng.randint(0, 2))],
            status=rng.choice(["active", "active", "active", "inactive"]),
            website_url=rng.choice(domains_pool) if rng.random() < 0.35 else None,
        ))
    geonames_ids = {"1": "US", "2": "DE", "3": "FR", "4": None, "": None}
    infos = []
    for k in range(50):
        names = [name() + rng.choice(["", "*en"]) for _ in range(rng.randint(1, 3))]
        urls = [rng.choice(domains_pool)] if rng.random() < 0.35 else []
        infos.append({
            "issue_url": f"i{k}",
            "input_id": "",
            "display_name": names[0],
            "names": names,
            "urls": urls,
            "geonames_id": rng.choice(list(geonames_ids)),
            "country_code": None,
        })

    results = find_production_duplicates(infos, records, geonames_ids)

    got = {
        (r["issue_url"], r["matched_ror_id"]): (
            r["match_type"],
            r["matched_input_name"],
            r["matched_ror_name"],
            r["match_ratio"],
        )
        for r in results
    }
    assert got == _brute_force(infos, records, geonames_ids)
    assert len(results) == len(got)
