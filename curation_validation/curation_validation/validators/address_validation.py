import logging
from typing import Any, Optional

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from curation_validation.core.decisions import (
    DecisionsClient,
    JsonPart,
    Message,
    PredicateAnswer,
    PredicateQuestion,
    RefusalAnswer,
    TextPart,
)
from curation_validation.core.geonames import fetch_all
from curation_validation.core.io import read_csv, read_json_dir
from curation_validation.validators.base import BaseValidator, ValidatorContext


GEONAMES_INVALID_ID = "__INVALID_GEONAMES_ID__"
DEFAULT_DECISION_THRESHOLD = 0.5
DECISIONS_PROMPT_CACHE_KEY = "curation-validation:address-validation"

ADDRESS_DISCREPANCY_SYSTEM_PROMPT = """You are a Research Organization Registry (ROR) curation specialist reviewing flagged differences between an input record's city/country fields and the canonical city/country returned by GeoNames for the record's GeoNames ID.

Answer YES (high probability) when there is a real location discrepancy that a curator must fix:
- Different cities (for example, Springfield vs Shelbyville, Boston vs Chicago, London vs Manchester, Cambridge vs Oxford).
- Different countries (for example, United States vs Canada, United Kingdom vs United States, Germany vs Austria), including homonymous cities in the wrong country (for example, Cambridge, United States vs Cambridge, United Kingdom).
- A missing/empty city or country on one side while populated on the other.
- Garbled, unrelated, or non-geographic text in the city or country field.

Answer NO (low probability) for benign string differences where both sides refer to the same city and country:
- Diacritics, accents, punctuation, spacing, or capitalization variants (for example, Zurich vs Zürich, Sao Paulo vs São Paulo, St. Louis vs Saint Louis, Washington, D.C. vs Washington).
- Exonyms, endonyms, translations, or transliterations of the same city or country (for example, Munich vs München, Cologne vs Köln, Florence vs Firenze, Vienna vs Wien, Kyiv vs Kiev, Warsaw vs Warszawa, Tokyo vs Tōkyō).
- Official, common, or abbreviated country names referring to the same country (for example, United States vs United States of America or USA, United Kingdom vs UK, South Korea vs Republic of Korea, Czechia vs Czech Republic, Türkiye vs Turkey, The Netherlands vs Netherlands, Vietnam vs Viet Nam, Russia vs Russian Federation).
- Minor administrative suffixes or matching state/region qualifiers for the same city (for example, New York City vs New York, City of London vs London, Frankfurt am Main vs Frankfurt, San Francisco, CA vs San Francisco when the country matches)."""

_session = requests.Session()
_retry = Retry(total=3, backoff_factor=1, status_forcelist=[429, 500, 502, 503, 504])
_session.mount("https://", HTTPAdapter(max_retries=_retry))


def query_geonames_api(geonames_id: str, username: str) -> tuple[str, str]:
    api_url = "https://secure.geonames.org/getJSON"
    params = {"geonameId": geonames_id, "username": username}
    try:
        response = _session.get(api_url, params=params, timeout=10)
        response.raise_for_status()
        data = response.json()
        if "status" in data:
            logging.warning(f"GeoNames API returned error for ID {geonames_id}: {data['status'].get('message', '')}")
            return GEONAMES_INVALID_ID, GEONAMES_INVALID_ID
        name = data.get("name", "")
        country = data.get("countryName", "")
        return name, country
    except requests.exceptions.RequestException as e:
        logging.warning(f"GeoNames API error for ID {geonames_id}: {e}")
        return "", ""


def _get_ror_display_name(record: dict) -> str:
    for name in record.get("names", []):
        if "ror_display" in name.get("types", []):
            return name.get("value", "")
    return ""


def _is_hard_error(discrepancy: dict) -> bool:
    issue = discrepancy.get("issue", "")
    return issue.startswith("Invalid Geonames ID") or issue.startswith("API error")


def _mismatch_key(discrepancy: dict) -> tuple[str, str, str, str, str, str]:
    return (
        str(discrepancy.get("geonames_id", "")),
        str(discrepancy.get("csv_city", "")),
        str(discrepancy.get("csv_country", "")),
        str(discrepancy.get("geonames_city", "")),
        str(discrepancy.get("geonames_country", "")),
        str(discrepancy.get("issue", "")),
    )


def build_address_decision_questions(
    unique_keys: list[tuple[str, str, str, str, str, str]],
) -> list[PredicateQuestion]:
    """Build one PredicateQuestion per unique flagged city/country mismatch."""
    questions: list[PredicateQuestion] = []
    for idx, (
        geonames_id,
        csv_city,
        csv_country,
        geonames_city,
        geonames_country,
        issue,
    ) in enumerate(unique_keys):
        questions.append(
            PredicateQuestion(
                name=f"mismatch_{idx}",
                instructions=[
                    TextPart(
                        "Is this a genuine address discrepancy where the input city/country "
                        "does not match the GeoNames city/country (rather than an equivalent "
                        "spelling, diacritic, translation, abbreviation, or formatting variant "
                        "of the same place)?"
                    ),
                    JsonPart({
                        "geonames_id": geonames_id,
                        "input_city": csv_city,
                        "input_country": csv_country,
                        "geonames_city": geonames_city,
                        "geonames_country": geonames_country,
                        "flagged_issue": issue,
                    }),
                ],
            )
        )
    return questions


def filter_address_discrepancies_with_decisions(
    discrepancies: list[dict],
    decisions_client: DecisionsClient,
    threshold: float = DEFAULT_DECISION_THRESHOLD,
) -> list[dict]:
    """Filter city/country string mismatches via the OpenAI Decisions API.

    Hard errors (invalid GeoNames IDs and GeoNames API failures) are always
    kept without calling the Decisions API. Identical mismatch tuples are
    deduplicated before calling the API. Refusals are kept fail-open so
    curators can inspect them manually.
    """
    if not (0.0 <= threshold <= 1.0):
        raise ValueError("threshold must be between 0.0 and 1.0")
    if not discrepancies:
        return []

    unique_keys = list(
        dict.fromkeys(
            _mismatch_key(d) for d in discrepancies if not _is_hard_error(d)
        )
    )
    if not unique_keys:
        return [{**d, "discrepancy_probability": ""} for d in discrepancies]

    questions = build_address_decision_questions(unique_keys)
    print(
        f"  Evaluating {len(unique_keys)} unique address mismatches "
        "with OpenAI Decisions API..."
    )
    response = decisions_client.decide(
        input=[
            Message(role="developer", content=ADDRESS_DISCREPANCY_SYSTEM_PROMPT),
            Message(
                role="user",
                content=(
                    "Evaluate each flagged address mismatch and decide whether the "
                    "input location and GeoNames location refer to genuinely different places."
                ),
            ),
        ],
        questions=questions,
        prompt_cache_key=DECISIONS_PROMPT_CACHE_KEY,
    )

    answers_by_key = dict(zip(unique_keys, response.answers, strict=True))
    warned_keys: set[tuple[str, str, str, str, str, str]] = set()

    filtered: list[dict[str, Any]] = []
    for discrepancy in discrepancies:
        if _is_hard_error(discrepancy):
            filtered.append({**discrepancy, "discrepancy_probability": ""})
            continue

        key = _mismatch_key(discrepancy)
        answer = answers_by_key[key]
        if isinstance(answer, PredicateAnswer):
            if answer.probability >= threshold:
                filtered.append({
                    **discrepancy,
                    "discrepancy_probability": round(answer.probability, 4),
                })
        elif isinstance(answer, RefusalAnswer):
            if key not in warned_keys:
                warned_keys.add(key)
                logging.warning(
                    "Decisions API refused address check for GeoNames ID %s (%s, %s vs %s, %s); "
                    "keeping for manual review",
                    discrepancy.get("geonames_id", ""),
                    discrepancy.get("csv_city", ""),
                    discrepancy.get("csv_country", ""),
                    discrepancy.get("geonames_city", ""),
                    discrepancy.get("geonames_country", ""),
                )
            filtered.append({**discrepancy, "discrepancy_probability": "refusal"})
        else:
            if key not in warned_keys:
                warned_keys.add(key)
                logging.warning(
                    "Unexpected answer type %s for address check on GeoNames ID %s; "
                    "keeping for manual review",
                    type(answer).__name__,
                    discrepancy.get("geonames_id", ""),
                )
            filtered.append({**discrepancy, "discrepancy_probability": ""})

    return filtered


class AddressValidationValidator(BaseValidator):
    name = "address-validation"
    supported_formats = {"csv", "json"}
    output_filename = "address_discrepancies.csv"
    output_fields = [
        "issue_url", "ror_display_name", "ror_id", "geonames_id",
        "csv_city", "csv_country",
        "geonames_city", "geonames_country", "issue",
        "discrepancy_probability",
    ]
    requires_geonames = True

    def run(self, ctx: ValidatorContext) -> list[dict]:
        if ctx.json_dir is not None:
            entries = self._parse_json(ctx)
        elif ctx.csv_file is not None:
            entries = self._parse_csv(ctx)
        else:
            return []

        results = fetch_all(
            lambda geonames_id: query_geonames_api(geonames_id, ctx.geonames_user),
            (entry["geonames_id"] for entry in entries),
        )
        discrepancies = []
        for entry in entries:
            discrepancy = _compare(entry, *results[entry["geonames_id"]])
            if discrepancy:
                discrepancies.append(discrepancy)

        if ctx.decisions_client is None:
            return [{**d, "discrepancy_probability": ""} for d in discrepancies]

        threshold = (
            ctx.decision_threshold
            if ctx.decision_threshold is not None
            else DEFAULT_DECISION_THRESHOLD
        )
        return filter_address_discrepancies_with_decisions(
            discrepancies,
            ctx.decisions_client,
            threshold=threshold,
        )

    def _parse_json(self, ctx: ValidatorContext) -> list[dict]:
        entries = []
        for record in read_json_dir(ctx.json_dir):
            locations = record.get("locations", [])
            if not locations:
                continue
            location = locations[0]
            geonames_id = location.get("geonames_id")
            if geonames_id is None:
                continue
            geonames_details = location.get("geonames_details", {})
            ror_id = record.get("id", "")
            entries.append({
                "issue_url": ror_id,
                "ror_display_name": _get_ror_display_name(record),
                "ror_id": ror_id,
                "geonames_id": str(geonames_id),
                "csv_city": geonames_details.get("name", ""),
                "csv_country": geonames_details.get("country_name", ""),
            })
        return entries

    def _parse_csv(self, ctx: ValidatorContext) -> list[dict]:
        entries = []
        for row in read_csv(ctx.csv_file):
            geonames_id = row.get("locations.geonames_id", "").strip()
            if not geonames_id:
                continue
            entries.append({
                "issue_url": row.get("html_url", ""),
                "ror_display_name": row.get("names.types.ror_display", ""),
                "ror_id": row.get("id", ""),
                "geonames_id": geonames_id,
                "csv_city": row.get("city", "").strip(),
                "csv_country": row.get("country", "").strip(),
            })
        return entries


def _compare(entry: dict, api_city: str, api_country: str) -> Optional[dict]:
    if api_city == GEONAMES_INVALID_ID:
        return {
            **entry,
            "geonames_city": "",
            "geonames_country": "",
            "issue": f"Invalid Geonames ID - {entry['geonames_id']} does not exist in GeoNames",
        }

    if not api_city and not api_country:
        return {
            **entry,
            "geonames_city": "",
            "geonames_country": "",
            "issue": "API error - could not retrieve data",
        }

    issues = []
    if entry["csv_city"] != api_city:
        issues.append("city mismatch")
    if entry["csv_country"] != api_country:
        issues.append("country mismatch")
    if not issues:
        return None
    return {
        **entry,
        "geonames_city": api_city,
        "geonames_country": api_country,
        "issue": ", ".join(issues),
    }
