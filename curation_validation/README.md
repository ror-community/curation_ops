# curation-validation

Validation utility for [ROR](https://ror.org) curation inputs and outputs. Runs a configurable set of checks against new and updated organization records in CSV and/or JSON format, producing CSV reports of any issues found.

## Installation

Requires Python >= 3.10.

```bash
pip install .
```

For development:

```bash
pip install -e ".[dev]"
```

## Usage

```bash
curation-validation -c <csv_file> [-j <json_dir>] [-o <output_dir>] [options]
```

At least one of `--csv` or `--json-dir` is required.

### Arguments

| Flag | Description | Default |
|------|-------------|---------|
| `-c`, `--csv` | Path to CSV input file | |
| `-j`, `--json-dir` | Path to directory of JSON record files | |
| `-o`, `--output-dir` | Output directory for reports | `.` |
| `-d`, `--data-dump` | Path to ROR data dump (JSON or ZIP) | Fetched from GitHub |
| `-u`, `--geonames-user` | GeoNames API username | |
| `--openai-api-key` | OpenAI API key for Decisions API filtering | `OPENAI_API_KEY` env var |
| `--no-decisions` | Run standalone without calling the OpenAI Decisions API | `false` |
| `--decisions-model` | OpenAI Decisions API model | `gpt-6-luna` |
| `--decision-threshold` | Probability threshold (`0.0`-`1.0`) for keeping Decisions API matches | `0.5` |
| `--test` | Validator(s) to run (repeatable) | All |

### Examples

Validate new records from a CSV:

```bash
curation-validation -c new_records.csv -o reports/
```

Validate with both CSV and JSON (enables integrity checks):

```bash
curation-validation -c records.csv -j json_dir/ -o reports/
```

Run specific validators:

```bash
curation-validation -c records.csv --test validate_fields --test leading_trailing
```

Check for duplicates or address discrepancies using the OpenAI Decisions API to filter out false positives:

```bash
OPENAI_API_KEY=sk-... curation-validation -c records.csv -u my_geonames_user \
  --test production-duplicates --test in-release-duplicates --test address-validation
```

Run standalone without calling the OpenAI API (omit `OPENAI_API_KEY` or pass `--no-decisions`):

```bash
curation-validation -c records.csv -u my_geonames_user --no-decisions \
  --test production-duplicates --test in-release-duplicates --test address-validation
```

Use a local data dump instead of fetching from GitHub:

```bash
curation-validation -c records.csv -d /path/to/ror-data.zip -o reports/
```

## Validators

| Name | Formats | Requires | Description |
|------|---------|----------|-------------|
| `input_file_structure` | csv | | Validates CSV column names, required fields, and update action syntax |
| `validate_fields` | csv, json | | Checks field values against expected formats and patterns |
| `leading_trailing` | csv, json | | Detects leading/trailing whitespace or punctuation |
| `unprintable-chars` | csv, json | | Finds non-printable characters in field values |
| `duplicate_values` | csv, json | | Finds the same value appearing in multiple fields within a record |
| `in-release-duplicates` | csv, json | | Finds duplicate records within the input dataset via URL and fuzzy name matching. When an OpenAI API key is configured, compares candidate pairs via the OpenAI Decisions API to filter out false positives; runs standalone without it |
| `duplicate-external-ids` | csv, json | Data dump | Finds input records sharing external IDs (ISNI, Wikidata, FundRef) with existing ROR records |
| `duplicate-domains` | csv, json | Data dump | Finds input records with domains already present in ROR |
| `address-validation` | csv, json | GeoNames | Validates city/country against the GeoNames API. When an OpenAI API key is configured, filters out benign city/country spelling, diacritic, and naming variants via the OpenAI Decisions API while always keeping invalid GeoNames IDs and API errors; runs standalone without it |
| `production-duplicates` | csv, json | Data dump, GeoNames | Finds potential production duplicates by fuzzy name matching (active records in the same country) and normalized website URL matching, consolidated into one report. When an OpenAI API key is configured, compares candidate pairs via the OpenAI Decisions API to filter out false positives; runs standalone without it |
| `new-record-integrity` | csv + json | | Verifies that CSV field values appear correctly in corresponding JSON files (new records) |
| `update-record-integrity` | csv + json | | Verifies that add/delete/replace changes from CSV are reflected in JSON files (updates) |

Validators requiring the ROR data dump will download the latest release from GitHub automatically unless a local path is provided with `--data-dump`.

## OpenAI Decisions API interface

`curation_validation.core.decisions` provides a reusable client for OpenAI's [Decisions API](https://developers.openai.com/api/docs/guides/decisions) (`POST /v1/decisions`), available both directly and via `ctx.decisions_client` on `ValidatorContext` for any validator.

It supports `PredicateQuestion`, `ChoiceQuestion`, and `ScoreQuestion`, structured `JsonPart` / `TextPart` / `ImagePart` inputs, prompt caching controls, automatic chunking above 400 questions per request, refusal handling, and concurrent batching via `decide_batch`.

```python
from curation_validation.core.decisions import (
    DecisionsClient,
    JsonPart,
    Message,
    PredicateQuestion,
    TextPart,
)

with DecisionsClient.from_env() as client:
    response = client.decide(
        input=[
            Message(
                role="user",
                content=[
                    TextPart("Compare this organization record against candidate records."),
                    JsonPart({"name": "University of Testing", "country": "US"}),
                ],
            )
        ],
        questions=[
            PredicateQuestion(
                name="same_org",
                instructions="Does this record refer to a university in the United States?",
            )
        ],
    )
    print(response.answer_by_name("same_org"))
```

## Output

Each validator produces a CSV report in the output directory. Files are named `{format}_{validator}.csv` (e.g., `csv_validate_fields.csv`) or `{validator}.csv` for validators that operate on both formats together. Reports are only written when issues are found.

## Reporting issues back to GitHub

`curation-validation-report` reconciles CSV validation reports against GitHub issues for automated QA runs using `github-actions[bot]` (`GITHUB_TOKEN: ${{ github.token }}`):

```bash
GITHUB_TOKEN="${{ github.token }}" curation-validation-report \
  --repo ror-community/ror-updates \
  --input-csv new_records_metadata.csv \
  --input-csv update_records_metadata.csv \
  --report-dir reports/new_records_metadata \
  --report-dir reports/update_records_metadata \
  --label "repair needed"
```

- Excludes non-error warnings in `csv_validate_fields.csv` (rows starting with `Warning`), excludes `links.type.website` rows in `csv_leading_trailing.csv`, and skips closed issues.
- Authenticates bot comments by GitHub actor identity (`github-actions[bot]`, user ID `41898282`, or `GET /user` when running locally with a PAT) combined with a fixed first-line marker (`<!-- ror-validation-report:v1 -->`), ignoring spoofed markers and never modifying third-party comments.
- Adds the configured label (default `repair needed`) and maintains a single bot comment per issue: creates it on first failure, updates it in place via `PATCH` when findings change (ignoring volatile row numbers and Decisions API probability drift), cleans up any duplicate bot comments, and makes no writes when findings are unchanged.
- Removes the label automatically when a validated issue passes with zero true findings and updates any existing bot comment in place to note that the issues are resolved.
- Pass `--dry-run` to preview planned label and comment actions without modifying GitHub issues.

## Testing

```bash
pytest
```

## License

MIT
