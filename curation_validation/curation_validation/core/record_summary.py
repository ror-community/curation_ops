"""Compact, uniform JSON record summaries for OpenAI Decisions API comparisons."""

from typing import Any, Optional

DUPLICATE_DECISION_SYSTEM_PROMPT = """You are a Research Organization Registry (ROR) curation specialist evaluating whether two organization records represent the same real-world organization.

Answer YES (high probability) only when both records refer to the same real-world organization:
- Spelling variants, diacritics, punctuation, word order differences, abbreviations, translations, or transliterations of the same organization name.
- Alternate, former, or native-language names that match the other record's display name, aliases, or labels.
- Same organization in the same city or metropolitan area (minor differences in suburb/metro GeoNames granularity are expected) with consistent website, domain, types, established year, or external IDs.
- Shared external identifiers (ISNI, Wikidata, FundRef, GRID) or Wikipedia URL pointing to the same entity.
- Missing optional metadata (such as website, established year, or external IDs) on one record does not rule out a duplicate when name and location match.

Answer NO (low probability) for false positives where the records represent distinct entities in ROR:
- Parent/child or sub-unit relationships (for example, a university vs one of its schools, colleges, faculties, departments, labs, or teaching hospitals; a parent agency like NIH or CNRS vs a specific constituent institute). These frequently share a parent domain or root website URL.
- Distinct campuses, regional branches, or sibling institutes within the same system or network (for example, different UC campuses, different Max Planck institutes, or regional hospitals with similar names in different cities).
- Distinct organizations with similar names that differ by a key subject, qualifier, legal/organization type, or geographic location (for example, Institute of Physics vs Institute of Biophysics, Northwestern University vs Northeastern University, Hospital vs Medical College, Foundation vs University).
- Distinct organizations sharing a government portal, hospital trust website, or umbrella domain, especially when URL paths or names indicate different entities.
- Organizations with similar generic names located in clearly different cities or regions with no evidence of relocation or shared identifiers."""


def _clean_name(name: str) -> str:
    return name.split("*")[0].strip()


def _split_semicolon(raw: str) -> list[str]:
    if not raw or not raw.strip():
        return []
    return [part.strip() for part in raw.split(";") if part.strip()]


def build_geonames_details_index(records: list[dict]) -> dict[str, dict[str, str]]:
    """Map every geonames_id in ROR records to its location details."""
    index: dict[str, dict[str, str]] = {}
    for record in records:
        for location in record.get("locations", []):
            geonames_id = location.get("geonames_id")
            details = location.get("geonames_details") or {}
            if not geonames_id or not details:
                continue
            key = str(geonames_id)
            if key in index:
                continue
            entry: dict[str, str] = {}
            if details.get("name"):
                entry["city"] = str(details["name"])
            if details.get("country_subdivision_name"):
                entry["subdivision"] = str(details["country_subdivision_name"])
            if details.get("country_name"):
                entry["country"] = str(details["country_name"])
            if details.get("country_code"):
                entry["country_code"] = str(details["country_code"])
            if entry:
                index[key] = entry
    return index


def _enrich_location(
    loc_obj: dict[str, str],
    geonames_index: dict[str, dict[str, str]],
    countries: dict[str, Optional[str]],
) -> dict[str, str]:
    geonames_id = loc_obj.get("geonames_id")
    if not geonames_id:
        return loc_obj
    enriched = dict(loc_obj)
    indexed = geonames_index.get(geonames_id, {})
    for field in ("city", "subdivision", "country", "country_code"):
        if not enriched.get(field) and indexed.get(field):
            enriched[field] = indexed[field]
    if not enriched.get("country_code") and countries.get(geonames_id):
        enriched["country_code"] = str(countries[geonames_id])
    return enriched


def summarize_ror_record(record: dict) -> dict[str, Any]:
    """Extract identity-relevant fields from a ROR v2 JSON record for comparison."""
    summary: dict[str, Any] = {}
    if record.get("id"):
        summary["id"] = record["id"]
    if record.get("status"):
        summary["status"] = record["status"]

    names_obj: dict[str, Any] = {}
    aliases: list[str] = []
    labels: list[str] = []
    acronyms: list[str] = []
    for entry in record.get("names", []):
        value = (entry.get("value") or "").strip()
        if not value:
            continue
        types = entry.get("types", [])
        if "ror_display" in types and "ror_display" not in names_obj:
            names_obj["ror_display"] = value
        if "alias" in types and value not in aliases:
            aliases.append(value)
        if "label" in types and value not in labels:
            labels.append(value)
        if "acronym" in types and value not in acronyms:
            acronyms.append(value)
    labels = [v for v in labels if v != names_obj.get("ror_display")]
    if aliases:
        names_obj["aliases"] = aliases
    if labels:
        names_obj["labels"] = labels
    if acronyms:
        names_obj["acronyms"] = acronyms
    if names_obj:
        summary["names"] = names_obj

    types_list = [str(t) for t in record.get("types", []) if t]
    if types_list:
        summary["types"] = types_list

    websites: list[str] = []
    wikipedia: list[str] = []
    for link in record.get("links", []):
        val = (link.get("value") or "").strip()
        if not val:
            continue
        if link.get("type") == "website":
            websites.append(val)
        elif link.get("type") == "wikipedia":
            wikipedia.append(val)
    links_obj: dict[str, Any] = {}
    if websites:
        links_obj["website"] = websites[0] if len(websites) == 1 else websites
    if wikipedia:
        links_obj["wikipedia"] = wikipedia[0] if len(wikipedia) == 1 else wikipedia
    if links_obj:
        summary["links"] = links_obj

    domains = [str(d) for d in record.get("domains", []) if d]
    if domains:
        summary["domains"] = domains

    if record.get("established") is not None and record.get("established") != "":
        summary["established"] = record["established"]

    locations: list[dict[str, str]] = []
    for loc in record.get("locations", []):
        loc_obj: dict[str, str] = {}
        if loc.get("geonames_id") is not None:
            loc_obj["geonames_id"] = str(loc["geonames_id"])
        details = loc.get("geonames_details") or {}
        if details.get("name"):
            loc_obj["city"] = str(details["name"])
        if details.get("country_subdivision_name"):
            loc_obj["subdivision"] = str(details["country_subdivision_name"])
        if details.get("country_name"):
            loc_obj["country"] = str(details["country_name"])
        if details.get("country_code"):
            loc_obj["country_code"] = str(details["country_code"])
        if loc_obj:
            locations.append(loc_obj)
    if locations:
        summary["locations"] = locations

    external_ids: dict[str, list[str]] = {}
    for ext in record.get("external_ids", []):
        ext_type = ext.get("type")
        if not ext_type:
            continue
        vals = [str(v) for v in ext.get("all", []) if v]
        pref = ext.get("preferred")
        if pref and str(pref) not in vals:
            vals.insert(0, str(pref))
        if vals:
            external_ids[str(ext_type)] = vals
    if external_ids:
        summary["external_ids"] = external_ids

    relationships: list[dict[str, str]] = []
    for rel in record.get("relationships", []):
        rel_obj: dict[str, str] = {}
        if rel.get("type"):
            rel_obj["type"] = str(rel["type"])
        if rel.get("label"):
            rel_obj["label"] = str(rel["label"])
        if rel.get("id"):
            rel_obj["id"] = str(rel["id"])
        if rel_obj:
            relationships.append(rel_obj)
    if relationships:
        summary["relationships"] = relationships

    return summary


def summarize_csv_row(
    row: dict,
    geonames_index: Optional[dict[str, dict[str, str]]] = None,
    countries: Optional[dict[str, Optional[str]]] = None,
) -> dict[str, Any]:
    """Extract identity-relevant fields from a curation CSV row for comparison."""
    geo_idx = geonames_index or {}
    country_map = countries or {}
    summary: dict[str, Any] = {}

    record_id = (row.get("id") or "").strip()
    if record_id:
        summary["id"] = record_id
    status = (row.get("status") or "").strip()
    if status:
        summary["status"] = status

    names_obj: dict[str, Any] = {}
    display_name = _clean_name((row.get("names.types.ror_display") or "").strip())
    if display_name:
        names_obj["ror_display"] = display_name
    aliases = [_clean_name(v) for v in _split_semicolon(row.get("names.types.alias", ""))]
    aliases = [v for v in aliases if v]
    if aliases:
        names_obj["aliases"] = aliases
    labels = [_clean_name(v) for v in _split_semicolon(row.get("names.types.label", ""))]
    labels = [v for v in labels if v]
    if labels:
        names_obj["labels"] = labels
    acronyms = [_clean_name(v) for v in _split_semicolon(row.get("names.types.acronym", ""))]
    acronyms = [v for v in acronyms if v]
    if acronyms:
        names_obj["acronyms"] = acronyms
    if names_obj:
        summary["names"] = names_obj

    types_list = _split_semicolon(row.get("types", ""))
    if types_list:
        summary["types"] = types_list

    links_obj: dict[str, Any] = {}
    websites = _split_semicolon(row.get("links.type.website", ""))
    if websites:
        links_obj["website"] = websites[0] if len(websites) == 1 else websites
    wikipedia = _split_semicolon(row.get("links.type.wikipedia", ""))
    if wikipedia:
        links_obj["wikipedia"] = wikipedia[0] if len(wikipedia) == 1 else wikipedia
    if links_obj:
        summary["links"] = links_obj

    domains = _split_semicolon(row.get("domains", ""))
    if domains:
        summary["domains"] = domains

    established = (row.get("established") or "").strip()
    if established:
        summary["established"] = established

    loc_obj: dict[str, str] = {}
    geonames_id = (row.get("locations.geonames_id") or "").strip()
    if geonames_id:
        loc_obj["geonames_id"] = geonames_id
    city = (row.get("city") or "").strip()
    if city:
        loc_obj["city"] = city
    country = (row.get("country") or "").strip()
    if country:
        loc_obj["country"] = country
    loc_obj = _enrich_location(loc_obj, geo_idx, country_map)
    if loc_obj:
        summary["locations"] = [loc_obj]

    external_ids: dict[str, list[str]] = {}
    for id_type in ("isni", "wikidata", "fundref", "grid"):
        all_vals = _split_semicolon(row.get(f"external_ids.type.{id_type}.all", ""))
        pref = (row.get(f"external_ids.type.{id_type}.preferred") or "").strip()
        if pref and pref not in all_vals:
            all_vals.insert(0, pref)
        if all_vals:
            external_ids[id_type] = all_vals
    if external_ids:
        summary["external_ids"] = external_ids

    return summary


def summarize_input_record(
    info: dict,
    geonames_index: Optional[dict[str, dict[str, str]]] = None,
    countries: Optional[dict[str, Optional[str]]] = None,
) -> dict[str, Any]:
    """Build a compact JSON summary of a parsed CSV or JSON input record."""
    geo_idx = geonames_index or {}
    country_map = countries or {}
    raw_record = info.get("raw_record")
    source_format = info.get("source_format")

    if source_format == "json" and isinstance(raw_record, dict):
        summary = summarize_ror_record(raw_record)
        if summary.get("locations"):
            summary["locations"] = [
                _enrich_location(loc, geo_idx, country_map)
                for loc in summary["locations"]
            ]
        return summary

    if source_format == "csv" and isinstance(raw_record, dict):
        return summarize_csv_row(raw_record, geo_idx, country_map)

    summary = {}
    if info.get("input_id"):
        summary["id"] = info["input_id"]
    names = [_clean_name(n) for n in info.get("names", []) if _clean_name(n)]
    display_name = _clean_name(info.get("display_name", ""))
    if display_name or names:
        names_obj: dict[str, Any] = {}
        if display_name:
            names_obj["ror_display"] = display_name
        other_names = [n for n in names if n != display_name]
        if other_names:
            names_obj["other_names"] = other_names
        summary["names"] = names_obj
    urls = info.get("urls", [])
    if urls:
        summary["links"] = {"website": urls[0] if len(urls) == 1 else urls}
    loc_obj: dict[str, str] = {}
    if info.get("geonames_id"):
        loc_obj["geonames_id"] = str(info["geonames_id"])
    if info.get("country_code"):
        loc_obj["country_code"] = str(info["country_code"])
    loc_obj = _enrich_location(loc_obj, geo_idx, country_map)
    if loc_obj:
        summary["locations"] = [loc_obj]
    return summary
