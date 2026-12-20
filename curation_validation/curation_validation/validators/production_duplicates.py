from collections import defaultdict
from dataclasses import dataclass
import logging
from typing import Any, Optional

from curation_validation.core.decisions import (
    DecisionRequest,
    DecisionsClient,
    JsonPart,
    Message,
    PredicateAnswer,
    PredicateQuestion,
    RefusalAnswer,
    TextPart,
)
from curation_validation.core.fuzzy import ratio_matches
from curation_validation.core.geonames import GeoNamesClient, fetch_all
from curation_validation.core.io import read_csv, read_json_dir
from curation_validation.core.normalize import normalize_text, normalize_url
from curation_validation.core.record_summary import (
    DUPLICATE_DECISION_SYSTEM_PROMPT,
    build_geonames_details_index,
    summarize_input_record,
    summarize_ror_record,
)
from curation_validation.validators.base import BaseValidator, ValidatorContext

FUZZY_THRESHOLD = 85
DEFAULT_DECISION_THRESHOLD = 0.5
DECISIONS_PROMPT_CACHE_KEY = "curation-validation:production-duplicates"


@dataclass(frozen=True)
class _CandidateMatch:
    record_position: int
    ror_position: int
    match_type: str
    matched_input_name: str
    matched_ror_name: str
    match_ratio: Optional[int]
    input_url: str
    matched_url: str


def get_country_code_from_result(result: dict) -> Optional[str]:
    locations = result.get("locations", [])
    if not locations:
        return None
    geonames_details = locations[0].get("geonames_details") or {}
    return geonames_details.get("country_code")


def get_ror_display_name(record: dict) -> str:
    for name_entry in record.get("names", []):
        if "ror_display" in name_entry.get("types", []):
            return name_entry.get("value", "")
    return ""


def get_all_names_from_result(result: dict) -> list[str]:
    names = []
    name_types = ("ror_display", "alias", "label")
    for name_entry in result.get("names", []):
        entry_types = name_entry.get("types", [])
        if any(t in entry_types for t in name_types):
            value = name_entry.get("value", "")
            if value:
                names.append(value)
    return names


def get_website_urls(record: dict) -> list[str]:
    urls = []
    for link in record.get("links", []):
        if link.get("type") == "website":
            value = (link.get("value") or "").strip()
            if value:
                urls.append(value)
    return urls


def get_website_url(record: dict) -> Optional[str]:
    urls = get_website_urls(record)
    return urls[0] if urls else None


def _split_semicolon(raw: str) -> list[str]:
    if not raw or not raw.strip():
        return []
    return [part.strip() for part in raw.split(";") if part.strip()]


def parse_csv_names(row: dict) -> list[str]:
    names = []
    display_name = (row.get("names.types.ror_display") or "").strip()
    if display_name:
        names.append(display_name)
    for field in ("names.types.alias", "names.types.label"):
        names.extend(_split_semicolon(row.get(field, "")))
    return names


def parse_csv_website_urls(row: dict) -> list[str]:
    return _split_semicolon(row.get("links.type.website", ""))


def clean_name(name: str) -> str:
    return name.split("*")[0].strip()


def build_geonames_country_index(records: list[dict]) -> dict[str, str]:
    """Map every geonames_id that appears in ROR records to its country code."""
    index = {}
    for record in records:
        for location in record.get("locations", []):
            geonames_id = location.get("geonames_id")
            country_code = (location.get("geonames_details") or {}).get("country_code")
            if geonames_id and country_code:
                index.setdefault(str(geonames_id), country_code)
    return index


def build_url_index(records: list[dict]) -> dict[str, list[tuple[int, str]]]:
    """Map each normalized website URL to all (ror_position, original_url) pairs."""
    url_index: dict[str, list[tuple[int, str]]] = defaultdict(list)
    for ror_position, record in enumerate(records):
        seen_for_record: set[str] = set()
        for website_url in get_website_urls(record):
            normalized = normalize_url(website_url)
            if not normalized or normalized in seen_for_record:
                continue
            seen_for_record.add(normalized)
            url_index[normalized].append((ror_position, website_url))
    return dict(url_index)


def resolve_countries(
    record_infos: list[dict],
    records: list[dict],
    geonames_user: Optional[str],
) -> dict[str, Optional[str]]:
    """Resolve each input geonames_id to a country code.

    IDs already used by ROR records come from the data dump, then country codes
    embedded in input JSON records; GeoNames is queried only for the rest.
    """
    countries: dict[str, Optional[str]] = build_geonames_country_index(records)
    for info in record_infos:
        geonames_id = info.get("geonames_id")
        if geonames_id and info.get("country_code"):
            countries.setdefault(geonames_id, info["country_code"])

    missing: dict[str, str] = {}
    for info in record_infos:
        geonames_id = info.get("geonames_id")
        if geonames_id and geonames_id not in countries:
            missing.setdefault(geonames_id, info.get("issue_url", ""))

    if missing:
        if not geonames_user:
            logging.warning(
                "Skipping GeoNames lookup for %d unresolved IDs because no geonames_user was provided",
                len(missing),
            )
            return countries
        client = GeoNamesClient(geonames_user)
        countries.update(fetch_all(
            lambda geonames_id: client.get_country_code(
                geonames_id, record_identifier=missing[geonames_id]
            ),
            missing,
        ))

    return countries


def _find_candidate_matches(
    record_infos: list[dict],
    records: list[dict],
    countries: dict[str, Optional[str]],
) -> list[_CandidateMatch]:
    """Find consolidated candidate duplicate pairs by fuzzy name and normalized URL.

    Name matching compares input names against active ROR records in the same
    country scoring >= FUZZY_THRESHOLD. URL matching compares normalized website
    URLs against all ROR records. Matches for the same (input_record, ror_record)
    pair are consolidated into one candidate carrying both signals when present,
    keeping the highest-scoring name match (ties broken by input then ROR name
    order).
    """
    # country -> normalized input name -> [(input record position, name position)]
    queries: dict[str, dict[str, list[tuple[int, int]]]] = defaultdict(lambda: defaultdict(list))
    for record_position, info in enumerate(record_infos):
        geonames_id = info.get("geonames_id")
        country_code = countries.get(geonames_id) if geonames_id else info.get("country_code")
        if not country_code:
            continue
        for name_position, name in enumerate(info.get("names", [])):
            normalized = normalize_text(clean_name(name))
            if normalized:
                queries[country_code][normalized].append((record_position, name_position))

    # country -> normalized ROR name -> [(ROR record position, name position)]
    choices: dict[str, dict[str, list[tuple[int, int]]]] = defaultdict(lambda: defaultdict(list))
    record_names: dict[int, list[str]] = {}
    for ror_position, record in enumerate(records):
        if record.get("status") != "active":
            continue
        country_code = get_country_code_from_result(record)
        if country_code not in queries:
            continue
        names = get_all_names_from_result(record)
        record_names[ror_position] = names
        for name_position, name in enumerate(names):
            normalized = normalize_text(name)
            if normalized:
                choices[country_code][normalized].append((ror_position, name_position))

    # (record_position, ror_position) -> (score, name_position, ror_name_position)
    best_name_matches: dict[tuple[int, int], tuple[int, int, int]] = {}
    for country_code, country_queries in queries.items():
        country_choices = choices.get(country_code)
        if not country_choices:
            continue
        query_names = list(country_queries)
        choice_names = list(country_choices)
        for q, c, score in ratio_matches(query_names, choice_names, FUZZY_THRESHOLD):
            for record_position, name_position in country_queries[query_names[q]]:
                for ror_position, ror_name_position in country_choices[choice_names[c]]:
                    key = (record_position, ror_position)
                    candidate_rank = (-score, name_position, ror_name_position)
                    existing = best_name_matches.get(key)
                    if existing is None or candidate_rank < (-existing[0], existing[1], existing[2]):
                        best_name_matches[key] = (score, name_position, ror_name_position)

    # (record_position, ror_position) -> (input_url, matched_url)
    url_matches: dict[tuple[int, int], tuple[str, str]] = {}
    has_input_urls = any(info.get("urls") for info in record_infos)
    if has_input_urls:
        url_index = build_url_index(records)
        if url_index:
            for record_position, info in enumerate(record_infos):
                for input_url in info.get("urls", []):
                    normalized = normalize_url(input_url)
                    if not normalized:
                        continue
                    for ror_position, ror_url in url_index.get(normalized, ()):
                        url_matches.setdefault(
                            (record_position, ror_position),
                            (input_url, ror_url),
                        )

    candidates: list[_CandidateMatch] = []
    for record_position, ror_position in best_name_matches.keys() | url_matches.keys():
        info = record_infos[record_position]
        ror_record = records[ror_position]
        name_hit = best_name_matches.get((record_position, ror_position))
        url_hit = url_matches.get((record_position, ror_position))

        if name_hit is not None and url_hit is not None:
            match_type = "name+url"
        elif url_hit is not None:
            match_type = "url"
        else:
            match_type = "name"

        if name_hit is not None:
            score, name_position, ror_name_position = name_hit
            matched_input_name = info["names"][name_position]
            matched_ror_name = record_names[ror_position][ror_name_position]
            match_ratio: Optional[int] = score
        else:
            matched_input_name = ""
            matched_ror_name = ""
            match_ratio = None

        if url_hit is not None:
            input_url, matched_url = url_hit
        else:
            input_urls = info.get("urls", [])
            input_url = input_urls[0] if input_urls else ""
            matched_url = get_website_url(ror_record) or ""

        candidates.append(
            _CandidateMatch(
                record_position=record_position,
                ror_position=ror_position,
                match_type=match_type,
                matched_input_name=matched_input_name,
                matched_ror_name=matched_ror_name,
                match_ratio=match_ratio,
                input_url=input_url,
                matched_url=matched_url,
            )
        )

    match_type_order = {"name+url": 0, "url": 1, "name": 2}
    candidates.sort(
        key=lambda c: (
            c.record_position,
            match_type_order[c.match_type],
            -(c.match_ratio or 0),
            c.ror_position,
        )
    )
    return candidates


def _candidate_to_finding(
    candidate: _CandidateMatch,
    record_infos: list[dict],
    records: list[dict],
    duplicate_probability: Any = "",
) -> dict[str, Any]:
    info = record_infos[candidate.record_position]
    ror_record = records[candidate.ror_position]
    return {
        "issue_url": info.get("issue_url", ""),
        "input_id": info.get("input_id", ""),
        "input_display_name": info.get("display_name", ""),
        "matched_ror_id": ror_record.get("id", ""),
        "matched_display_name": get_ror_display_name(ror_record),
        "match_type": candidate.match_type,
        "matched_input_name": candidate.matched_input_name,
        "matched_ror_name": candidate.matched_ror_name,
        "match_ratio": candidate.match_ratio if candidate.match_ratio is not None else "",
        "input_url": candidate.input_url,
        "matched_url": candidate.matched_url,
        "duplicate_probability": duplicate_probability,
    }


def find_production_duplicates(
    record_infos: list[dict],
    records: list[dict],
    countries: dict[str, Optional[str]],
) -> list[dict]:
    """Find candidate production duplicates by fuzzy name and normalized website URL."""
    candidates = _find_candidate_matches(record_infos, records, countries)
    return [_candidate_to_finding(c, record_infos, records) for c in candidates]


def _describe_match_signals(candidate: _CandidateMatch) -> str:
    parts = []
    if candidate.match_type in ("name", "name+url"):
        parts.append(
            f"name fuzzy match ({candidate.match_ratio}%: "
            f"'{candidate.matched_input_name}' vs '{candidate.matched_ror_name}')"
        )
    if candidate.match_type in ("url", "name+url"):
        parts.append(
            f"shared website host ('{candidate.input_url}' vs '{candidate.matched_url}')"
        )
    return " and ".join(parts)


def build_duplicate_decision_request(
    input_summary: dict[str, Any],
    candidates: list[_CandidateMatch],
    records: list[dict],
) -> DecisionRequest:
    """Build a Decisions API request comparing one input record to its candidates."""
    questions: list[PredicateQuestion] = []
    for idx, candidate in enumerate(candidates):
        ror_record = records[candidate.ror_position]
        candidate_summary = summarize_ror_record(ror_record)
        signals = _describe_match_signals(candidate)
        questions.append(
            PredicateQuestion(
                name=f"candidate_{idx}",
                instructions=[
                    TextPart(
                        f"Candidate ROR record flagged by {signals}. "
                        "Do the input curation record and this candidate ROR record "
                        "represent the same organization (a true duplicate in ROR)?"
                    ),
                    JsonPart(candidate_summary),
                ],
            )
        )

    return DecisionRequest(
        input=[
            Message(role="developer", content=DUPLICATE_DECISION_SYSTEM_PROMPT),
            Message(
                role="user",
                content=[
                    TextPart(
                        "Evaluate whether each candidate ROR production record represents "
                        "the same organization as this input curation record."
                    ),
                    JsonPart(input_summary),
                ],
            ),
        ],
        questions=questions,
        prompt_cache_key=DECISIONS_PROMPT_CACHE_KEY,
    )


def filter_duplicates_with_decisions(
    candidates: list[_CandidateMatch],
    record_infos: list[dict],
    records: list[dict],
    countries: dict[str, Optional[str]],
    decisions_client: DecisionsClient,
    threshold: float = DEFAULT_DECISION_THRESHOLD,
) -> list[dict]:
    """Filter candidate duplicate pairs down to true duplicates via the Decisions API.

    Candidates for the same input record are batched into one Decisions request
    with the input record as shared evidence. Refusals are kept fail-open so
    curators can review them rather than silently dropping potential duplicates.
    """
    if not (0.0 <= threshold <= 1.0):
        raise ValueError("threshold must be between 0.0 and 1.0")
    if not candidates:
        return []

    geonames_index = build_geonames_details_index(records)

    groups: dict[int, list[_CandidateMatch]] = defaultdict(list)
    for candidate in candidates:
        groups[candidate.record_position].append(candidate)

    ordered_positions = list(groups.keys())
    requests_list = [
        build_duplicate_decision_request(
            summarize_input_record(record_infos[pos], geonames_index, countries),
            groups[pos],
            records,
        )
        for pos in ordered_positions
    ]

    print(
        f"  Evaluating {len(candidates)} candidate matches across "
        f"{len(ordered_positions)} records with OpenAI Decisions API..."
    )
    responses = decisions_client.decide_batch(requests_list)

    findings: list[dict] = []
    for pos, response in zip(ordered_positions, responses, strict=True):
        group_candidates = groups[pos]
        kept: list[tuple[float, int, dict]] = []
        for idx, (candidate, answer) in enumerate(
            zip(group_candidates, response.answers, strict=True)
        ):
            if isinstance(answer, PredicateAnswer):
                if answer.probability >= threshold:
                    finding = _candidate_to_finding(
                        candidate,
                        record_infos,
                        records,
                        duplicate_probability=round(answer.probability, 4),
                    )
                    kept.append((-answer.probability, idx, finding))
            elif isinstance(answer, RefusalAnswer):
                logging.warning(
                    "Decisions API refused comparison for %s vs %s; keeping for manual review",
                    record_infos[pos].get("issue_url", ""),
                    records[candidate.ror_position].get("id", ""),
                )
                finding = _candidate_to_finding(
                    candidate,
                    record_infos,
                    records,
                    duplicate_probability="refusal",
                )
                kept.append((1.0, idx, finding))
            else:
                logging.warning(
                    "Unexpected answer type %s for %s vs %s; keeping for manual review",
                    type(answer).__name__,
                    record_infos[pos].get("issue_url", ""),
                    records[candidate.ror_position].get("id", ""),
                )
                finding = _candidate_to_finding(
                    candidate,
                    record_infos,
                    records,
                    duplicate_probability="",
                )
                kept.append((2.0, idx, finding))

        kept.sort(key=lambda item: (item[0], item[1]))
        findings.extend(item[2] for item in kept)

    return findings


class ProductionDuplicatesValidator(BaseValidator):
    name = "production-duplicates"
    supported_formats = {"csv", "json"}
    output_filename = "production_duplicates.csv"
    output_fields = [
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
    requires_data_source = True
    requires_geonames = True

    def run(self, ctx: ValidatorContext) -> list[dict]:
        if ctx.json_dir is not None:
            record_infos = self._parse_json(ctx)
        elif ctx.csv_file is not None:
            record_infos = self._parse_csv(ctx)
        else:
            return []
        if not record_infos:
            return []

        records = ctx.data_source.get_all_records()
        countries = resolve_countries(record_infos, records, ctx.geonames_user)
        candidates = _find_candidate_matches(record_infos, records, countries)

        if ctx.decisions_client is None:
            return [_candidate_to_finding(c, record_infos, records) for c in candidates]

        threshold = (
            ctx.decision_threshold
            if ctx.decision_threshold is not None
            else DEFAULT_DECISION_THRESHOLD
        )
        return filter_duplicates_with_decisions(
            candidates,
            record_infos,
            records,
            countries,
            ctx.decisions_client,
            threshold=threshold,
        )

    def _parse_json(self, ctx: ValidatorContext) -> list[dict]:
        record_infos = []
        for record in read_json_dir(ctx.json_dir):
            names = get_all_names_from_result(record)
            urls = get_website_urls(record)
            locations = record.get("locations", [])
            geonames_id = locations[0].get("geonames_id") if locations else None
            geonames_id_str = str(geonames_id) if geonames_id else ""
            country_code = get_country_code_from_result(record)

            has_name_check = bool(names and (geonames_id_str or country_code))
            if not has_name_check and not urls:
                continue

            display_name = get_ror_display_name(record)
            record_id = record.get("id", "")
            record_infos.append({
                "issue_url": display_name or record_id,
                "input_id": record_id,
                "display_name": display_name,
                "names": names,
                "urls": urls,
                "geonames_id": geonames_id_str,
                "country_code": country_code,
                "source_format": "json",
                "raw_record": record,
            })
        return record_infos

    def _parse_csv(self, ctx: ValidatorContext) -> list[dict]:
        record_infos = []
        for row in read_csv(ctx.csv_file):
            names = parse_csv_names(row)
            urls = parse_csv_website_urls(row)
            geonames_id = (row.get("locations.geonames_id") or "").strip()

            has_name_check = bool(names and geonames_id)
            if not has_name_check and not urls:
                continue

            display_name = (row.get("names.types.ror_display") or "").strip()
            record_infos.append({
                "issue_url": row.get("html_url", ""),
                "input_id": (row.get("id") or "").strip(),
                "display_name": display_name,
                "names": names,
                "urls": urls,
                "geonames_id": geonames_id,
                "country_code": None,
                "source_format": "csv",
                "raw_record": row,
            })
        return record_infos
