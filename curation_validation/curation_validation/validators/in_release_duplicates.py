from collections import defaultdict
from collections.abc import Callable
from functools import cache
from itertools import combinations
import logging
from typing import Any, Optional

from thefuzz import fuzz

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
from curation_validation.core.fuzzy import ratio_self_matches
from curation_validation.core.io import read_csv, read_json_dir
from curation_validation.core.normalize import normalize_text, normalize_url
from curation_validation.core.record_summary import (
    DUPLICATE_DECISION_SYSTEM_PROMPT,
    build_geonames_details_index,
    summarize_input_record,
)
from curation_validation.validators.base import BaseValidator, ValidatorContext

FUZZY_THRESHOLD = 85
DEFAULT_DECISION_THRESHOLD = 0.5
DECISIONS_PROMPT_CACHE_KEY = "curation-validation:in-release-duplicates"


def clean_name(name: str) -> str:
    return name.split("*")[0].strip()


def parse_csv_record(row: dict, index: int) -> dict:
    names = []
    display_name = row.get("names.types.ror_display", "")
    if display_name:
        names.append(display_name)
    aliases = row.get("names.types.alias", "")
    if aliases:
        for alias in aliases.split("; "):
            alias = alias.strip()
            if alias:
                names.append(alias)
    labels = row.get("names.types.label", "")
    if labels:
        for label in labels.split("; "):
            label = label.strip()
            if label:
                names.append(label)
    url = row.get("links.type.website", "")
    urls = [url] if url else []
    issue_url = row.get("html_url", "")
    return {
        "index": index,
        "display_name": display_name,
        "names": names,
        "url": url,
        "urls": urls,
        "issue_url": issue_url,
        "source_format": "csv",
        "raw_record": row,
    }


def parse_json_record(record: dict, index: int) -> dict:
    names = []
    display_name = ""
    for name_entry in record.get("names", []):
        types = name_entry.get("types", [])
        value = name_entry.get("value", "")
        if not value:
            continue
        if "ror_display" in types:
            if not display_name:
                display_name = value
            names.append(value)
        elif "alias" in types:
            names.append(value)
        elif "label" in types:
            names.append(value)
    url = ""
    urls = []
    for link in record.get("links", []):
        if link.get("type") == "website":
            url = link.get("value", "")
            if url:
                urls.append(url)
            break
    issue_url = record.get("id", "")
    return {
        "index": index,
        "display_name": display_name,
        "names": names,
        "url": url,
        "urls": urls,
        "issue_url": issue_url,
        "source_format": "json",
        "raw_record": record,
    }


def check_url_matches(
    urls1: list[str], urls2: list[str]
) -> tuple[bool, str | None, str | None]:
    return _first_url_match(urls1, urls2, normalize_url)


def _first_url_match(
    urls1: list[str],
    urls2: list[str],
    normalize: Callable[[str], Optional[str]],
) -> tuple[bool, str | None, str | None]:
    for url1 in urls1:
        if not url1:
            continue
        normalized1 = normalize(url1)
        if not normalized1:
            continue
        for url2 in urls2:
            if not url2:
                continue
            normalized2 = normalize(url2)
            if not normalized2:
                continue
            if normalized1 == normalized2:
                return True, url1, url2
    return False, None, None


def check_name_matches(
    names1: list[str], names2: list[str]
) -> list[tuple[str, str, int]]:
    matches = []
    for name1 in names1:
        cleaned1 = clean_name(name1)
        if not cleaned1:
            continue
        for name2 in names2:
            cleaned2 = clean_name(name2)
            if not cleaned2:
                continue
            normalized1 = normalize_text(cleaned1)
            normalized2 = normalize_text(cleaned2)
            similarity = fuzz.ratio(normalized1, normalized2)
            if similarity >= FUZZY_THRESHOLD:
                matches.append((name1, name2, similarity))
    return matches


def _url_match_pairs(
    parsed_records: list[dict],
) -> dict[tuple[int, int], tuple[str, str]]:
    normalize = cache(normalize_url)
    positions_by_url: dict[str, list[int]] = defaultdict(list)
    for position, record in enumerate(parsed_records):
        for normalized in {normalize(url) for url in record["urls"] if url}:
            if normalized:
                positions_by_url[normalized].append(position)

    pairs = {}
    for positions in positions_by_url.values():
        for i, j in combinations(positions, 2):
            if (i, j) not in pairs:
                _, url1, url2 = _first_url_match(
                    parsed_records[i]["urls"], parsed_records[j]["urls"], normalize
                )
                pairs[(i, j)] = (url1, url2)
    return pairs


def _name_match_pairs(
    parsed_records: list[dict],
) -> dict[tuple[int, int], list[tuple[int, int, int]]]:
    """Map each record pair (i, j), i < j, to its (name_index_i, name_index_j, score) matches."""
    owners: dict[str, list[tuple[int, int]]] = defaultdict(list)
    for position, record in enumerate(parsed_records):
        for name_index, name in enumerate(record["names"]):
            cleaned = clean_name(name)
            if cleaned:
                owners[normalize_text(cleaned)].append((position, name_index))

    pairs: dict[tuple[int, int], list[tuple[int, int, int]]] = defaultdict(list)

    def add(entry1: tuple[int, int], entry2: tuple[int, int], score: int) -> None:
        if entry1[0] == entry2[0]:
            return
        (i, a), (j, b) = sorted((entry1, entry2))
        pairs[(i, j)].append((a, b, score))

    # Identical normalized names always score 100, including two empty ones.
    for entries in owners.values():
        for entry1, entry2 in combinations(entries, 2):
            add(entry1, entry2, 100)

    distinct = [name for name in owners if name]
    for u, v, score in ratio_self_matches(distinct, FUZZY_THRESHOLD):
        for entry1 in owners[distinct[u]]:
            for entry2 in owners[distinct[v]]:
                add(entry1, entry2, score)

    return pairs


def _find_duplicate_findings_with_pairs(
    parsed_records: list[dict],
) -> list[tuple[tuple[int, int], dict]]:
    """Return ((i, j), finding) entries for every flagged URL or name match."""
    url_pairs = _url_match_pairs(parsed_records)
    name_pairs = _name_match_pairs(parsed_records)

    paired_findings: list[tuple[tuple[int, int], dict]] = []
    seen_name_pairs = set()

    for i, j in sorted(url_pairs.keys() | name_pairs.keys()):
        record1 = parsed_records[i]
        record2 = parsed_records[j]

        if (i, j) in url_pairs:
            url1, url2 = url_pairs[(i, j)]
            paired_findings.append((
                (i, j),
                {
                    "record1_issue_url": record1.get("issue_url", ""),
                    "record2_issue_url": record2.get("issue_url", ""),
                    "record1_display_name": record1["display_name"],
                    "record1_url": url1 or "",
                    "record2_display_name": record2["display_name"],
                    "record2_url": url2 or "",
                    "match_type": "url",
                    "similarity_score": 100,
                },
            ))

        for a, b, similarity in sorted(name_pairs.get((i, j), ())):
            name1 = record1["names"][a]
            name2 = record2["names"][b]
            name_pair_key = tuple(sorted([name1, name2]))
            if name_pair_key in seen_name_pairs:
                continue
            seen_name_pairs.add(name_pair_key)
            match_type = "name_exact" if similarity == 100 else "name_fuzzy"
            paired_findings.append((
                (i, j),
                {
                    "record1_issue_url": record1.get("issue_url", ""),
                    "record2_issue_url": record2.get("issue_url", ""),
                    "record1_display_name": record1["display_name"],
                    "record1_url": record1["url"],
                    "record2_display_name": record2["display_name"],
                    "record2_url": record2["url"],
                    "match_type": match_type,
                    "similarity_score": similarity,
                },
            ))

    return paired_findings


def find_duplicates(parsed_records: list[dict]) -> list[dict]:
    """Report every record pair (i < j) sharing a website or a name scoring >= FUZZY_THRESHOLD.

    Equivalent to comparing all pairs in order (URL match first, then names in list
    order), with a raw name pair reported only the first time it is seen, but it only
    visits pairs that actually match.
    """
    return [finding for _, finding in _find_duplicate_findings_with_pairs(parsed_records)]


def _describe_pair_signals(pair_findings: list[dict]) -> str:
    parts = []
    url_findings = [f for f in pair_findings if f["match_type"] == "url"]
    if url_findings:
        u1 = url_findings[0].get("record1_url", "")
        u2 = url_findings[0].get("record2_url", "")
        parts.append(f"shared website host ('{u1}' vs '{u2}')")

    name_findings = [f for f in pair_findings if f["match_type"] != "url"]
    if name_findings:
        best_score = max(int(f["similarity_score"]) for f in name_findings)
        match_label = "exact name match" if best_score == 100 else f"fuzzy name match ({best_score}%)"
        parts.append(match_label)

    return " and ".join(parts) if parts else "name/URL similarity"


def build_in_release_decision_request(
    anchor_index: int,
    anchor_summary: dict[str, Any],
    partner_items: list[tuple[int, dict[str, Any], list[dict]]],
) -> DecisionRequest:
    """Build a Decisions API request comparing one release record against its matched partners."""
    questions: list[PredicateQuestion] = []
    for partner_index, partner_summary, pair_findings in partner_items:
        signals = _describe_pair_signals(pair_findings)
        questions.append(
            PredicateQuestion(
                name=f"pair_{anchor_index}_{partner_index}",
                instructions=[
                    TextPart(
                        f"Candidate record from the same release flagged by {signals}. "
                        "Do these two curation records represent the same organization "
                        "(a true duplicate within this release)?"
                    ),
                    JsonPart(partner_summary),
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
                        "Evaluate whether each candidate curation record from the same release "
                        "represents the same organization as this curation record."
                    ),
                    JsonPart(anchor_summary),
                ],
            ),
        ],
        questions=questions,
        prompt_cache_key=DECISIONS_PROMPT_CACHE_KEY,
    )


def filter_in_release_duplicates_with_decisions(
    paired_findings: list[tuple[tuple[int, int], dict]],
    parsed_records: list[dict],
    decisions_client: DecisionsClient,
    threshold: float = DEFAULT_DECISION_THRESHOLD,
    geonames_index: Optional[dict[str, dict[str, str]]] = None,
) -> list[dict]:
    """Filter candidate in-release duplicate pairs via the OpenAI Decisions API.

    Each distinct (i, j) pair is evaluated once, batched per anchor record i.
    Refusals are kept fail-open for manual review.
    """
    if not (0.0 <= threshold <= 1.0):
        raise ValueError("threshold must be between 0.0 and 1.0")
    if not paired_findings:
        return []

    geo_idx = geonames_index or {}
    findings_by_pair: dict[tuple[int, int], list[dict]] = defaultdict(list)
    partners_by_anchor: dict[int, list[int]] = defaultdict(list)

    for pair, finding in paired_findings:
        if pair not in findings_by_pair:
            partners_by_anchor[pair[0]].append(pair[1])
        findings_by_pair[pair].append(finding)

    summary_cache: dict[int, dict[str, Any]] = {}

    def _summary_for(idx: int) -> dict[str, Any]:
        if idx not in summary_cache:
            summary_cache[idx] = summarize_input_record(parsed_records[idx], geo_idx)
        return summary_cache[idx]

    ordered_anchors = list(partners_by_anchor.keys())
    requests_list = [
        build_in_release_decision_request(
            anchor_index,
            _summary_for(anchor_index),
            [
                (partner_index, _summary_for(partner_index), findings_by_pair[(anchor_index, partner_index)])
                for partner_index in partners_by_anchor[anchor_index]
            ],
        )
        for anchor_index in ordered_anchors
    ]

    print(
        f"  Evaluating {len(findings_by_pair)} candidate in-release pairs across "
        f"{len(ordered_anchors)} records with OpenAI Decisions API..."
    )
    responses = decisions_client.decide_batch(requests_list)

    answers_by_pair: dict[tuple[int, int], Any] = {}
    for anchor_index, response in zip(ordered_anchors, responses, strict=True):
        for partner_index, answer in zip(
            partners_by_anchor[anchor_index], response.answers, strict=True
        ):
            answers_by_pair[(anchor_index, partner_index)] = answer

    warned_pairs: set[tuple[int, int]] = set()
    kept: list[dict] = []
    for pair, finding in paired_findings:
        answer = answers_by_pair[pair]
        if isinstance(answer, PredicateAnswer):
            if answer.probability >= threshold:
                kept.append({
                    **finding,
                    "duplicate_probability": round(answer.probability, 4),
                })
        elif isinstance(answer, RefusalAnswer):
            if pair not in warned_pairs:
                warned_pairs.add(pair)
                logging.warning(
                    "Decisions API refused in-release comparison for '%s' vs '%s'; "
                    "keeping for manual review",
                    finding.get("record1_display_name", ""),
                    finding.get("record2_display_name", ""),
                )
            kept.append({**finding, "duplicate_probability": "refusal"})
        else:
            if pair not in warned_pairs:
                warned_pairs.add(pair)
                logging.warning(
                    "Unexpected answer type %s for in-release comparison; keeping for manual review",
                    type(answer).__name__,
                )
            kept.append({**finding, "duplicate_probability": ""})

    return kept


class InReleaseDuplicatesValidator(BaseValidator):
    name = "in-release-duplicates"
    supported_formats = {"csv", "json"}
    output_filename = "in_release_duplicates.csv"
    output_fields = [
        "record1_issue_url",
        "record2_issue_url",
        "record1_display_name",
        "record1_url",
        "record2_display_name",
        "record2_url",
        "match_type",
        "similarity_score",
        "duplicate_probability",
    ]
    requires_data_source = False

    def run(self, ctx: ValidatorContext) -> list[dict]:
        if ctx.json_dir is not None:
            parsed = self._parse_json(ctx)
        elif ctx.csv_file is not None:
            parsed = self._parse_csv(ctx)
        else:
            return []

        paired_findings = _find_duplicate_findings_with_pairs(parsed)
        if ctx.decisions_client is None:
            return [{**finding, "duplicate_probability": ""} for _, finding in paired_findings]

        threshold = (
            ctx.decision_threshold
            if ctx.decision_threshold is not None
            else DEFAULT_DECISION_THRESHOLD
        )
        geonames_index = (
            build_geonames_details_index(ctx.data_source.get_all_records())
            if ctx.data_source is not None
            else {}
        )
        return filter_in_release_duplicates_with_decisions(
            paired_findings,
            parsed,
            ctx.decisions_client,
            threshold=threshold,
            geonames_index=geonames_index,
        )

    def _parse_json(self, ctx: ValidatorContext) -> list[dict]:
        records = read_json_dir(ctx.json_dir)
        return [parse_json_record(rec, i) for i, rec in enumerate(records)]

    def _parse_csv(self, ctx: ValidatorContext) -> list[dict]:
        rows = read_csv(ctx.csv_file)
        return [parse_csv_record(row, i) for i, row in enumerate(rows)]
