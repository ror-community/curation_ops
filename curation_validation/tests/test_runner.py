import json
from pathlib import Path

import pytest

from curation_validation.core.exceptions import ConfigurationError
from curation_validation.validators.base import BaseValidator, ValidatorContext
from curation_validation.runner import (
    register_validator,
    run_validators,
    VALIDATORS,
    determine_available_formats,
)


class FakeCsvValidator(BaseValidator):
    name = "fake-csv"
    supported_formats = {"csv"}
    output_filename = "fake_csv.csv"
    output_fields = ["error"]

    def run(self, ctx: ValidatorContext) -> list[dict]:
        return [{"error": "csv issue"}]


class FakeJsonValidator(BaseValidator):
    name = "fake-json"
    supported_formats = {"json"}
    output_filename = "fake_json.csv"
    output_fields = ["error"]

    def run(self, ctx: ValidatorContext) -> list[dict]:
        return [{"error": "json issue"}]


class FakeDualValidator(BaseValidator):
    name = "fake-dual"
    supported_formats = {"csv", "json"}
    output_filename = "fake_dual.csv"
    output_fields = ["error"]

    def __init__(self):
        self.run_count = 0

    def run(self, ctx: ValidatorContext) -> list[dict]:
        self.run_count += 1
        return []


class FakeCsvJsonValidator(BaseValidator):
    name = "fake-integrity"
    supported_formats = {"csv_json"}
    output_filename = "fake_integrity.csv"
    output_fields = ["error"]

    def run(self, ctx: ValidatorContext) -> list[dict]:
        return []


class TestDetermineAvailableFormats:
    def test_csv_only(self, tmp_path):
        csv_file = tmp_path / "test.csv"
        csv_file.write_text("a,b\n1,2\n")
        result = determine_available_formats(csv_file=csv_file, json_dir=None)
        assert result == {"csv"}

    def test_json_only(self, tmp_path):
        json_dir = tmp_path / "json"
        json_dir.mkdir()
        result = determine_available_formats(csv_file=None, json_dir=json_dir)
        assert result == {"json"}

    def test_both(self, tmp_path):
        csv_file = tmp_path / "test.csv"
        csv_file.write_text("a,b\n1,2\n")
        json_dir = tmp_path / "json"
        json_dir.mkdir()
        result = determine_available_formats(csv_file=csv_file, json_dir=json_dir)
        assert result == {"csv", "json", "csv_json"}

    def test_neither(self):
        result = determine_available_formats(csv_file=None, json_dir=None)
        assert result == set()


class TestRegisterValidator:
    def test_registers(self):
        VALIDATORS.clear()
        v = FakeCsvValidator()
        register_validator(v)
        assert "fake-csv" in VALIDATORS
        VALIDATORS.clear()


class TestRunValidators:
    def test_runs_csv_validator_with_csv_input(self, tmp_path):
        csv_file = tmp_path / "test.csv"
        csv_file.write_text("a,b\n1,2\n")
        VALIDATORS.clear()
        register_validator(FakeCsvValidator())
        exit_code = run_validators(
            csv_file=csv_file, json_dir=None,
            output_dir=tmp_path / "out", data_dump_path=None,
            geonames_user=None, tests=["all"],
        )
        assert (tmp_path / "out" / "csv_fake_csv.csv").exists()
        VALIDATORS.clear()

    def test_skips_csv_validator_with_json_input(self, tmp_path):
        json_dir = tmp_path / "json"
        json_dir.mkdir()
        VALIDATORS.clear()
        register_validator(FakeCsvValidator())
        exit_code = run_validators(
            csv_file=None, json_dir=json_dir,
            output_dir=tmp_path / "out", data_dump_path=None,
            geonames_user=None, tests=["all"],
        )
        assert not (tmp_path / "out" / "csv_fake_csv.csv").exists()
        VALIDATORS.clear()

    def test_csv_json_validator_errors_without_both(self, tmp_path):
        json_dir = tmp_path / "json"
        json_dir.mkdir()
        VALIDATORS.clear()
        register_validator(FakeCsvJsonValidator())
        with pytest.raises(ConfigurationError):
            run_validators(
                csv_file=None, json_dir=json_dir,
                output_dir=tmp_path / "out", data_dump_path=None,
                geonames_user=None, tests=["fake-integrity"],
            )
        VALIDATORS.clear()

    def test_dual_format_runs_once_per_format(self, tmp_path):
        csv_file = tmp_path / "test.csv"
        csv_file.write_text("a,b\n1,2\n")
        json_dir = tmp_path / "json"
        json_dir.mkdir()
        dual = FakeDualValidator()
        VALIDATORS.clear()
        register_validator(dual)
        run_validators(
            csv_file=csv_file, json_dir=json_dir,
            output_dir=tmp_path / "out", data_dump_path=None,
            geonames_user=None, tests=["all"],
        )
        assert dual.run_count == 2
        VALIDATORS.clear()

    def test_unknown_validator_warns(self, tmp_path, capsys):
        VALIDATORS.clear()
        run_validators(
            csv_file=None, json_dir=None,
            output_dir=tmp_path / "out", data_dump_path=None,
            geonames_user=None, tests=["nonexistent"],
        )
        captured = capsys.readouterr()
        assert "Unknown" in captured.err or "unknown" in captured.err.lower()
        VALIDATORS.clear()


class FakeGeonamesDataValidator(BaseValidator):
    name = "fake-geonames-data"
    supported_formats = {"csv"}
    output_filename = "fake_geonames_data.csv"
    output_fields = ["error"]
    requires_data_source = True
    requires_geonames = True

    def run(self, ctx: ValidatorContext) -> list[dict]:
        return []


class TestGeonamesCheckedBeforeDataLoad:
    def _csv(self, tmp_path):
        csv_file = tmp_path / "test.csv"
        csv_file.write_text("a,b\n1,2\n")
        return csv_file

    def test_exits_without_loading_data(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            "curation_validation.runner.DataLoader",
            lambda *a, **k: pytest.fail("data dump should not be loaded"),
        )
        VALIDATORS.clear()
        register_validator(FakeGeonamesDataValidator())
        try:
            with pytest.raises(SystemExit):
                run_validators(
                    csv_file=self._csv(tmp_path), json_dir=None,
                    output_dir=tmp_path / "out", data_dump_path=None,
                    geonames_user=None, tests=["fake-geonames-data"],
                )
        finally:
            VALIDATORS.clear()

    def test_skips_without_loading_data_when_running_all(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(
            "curation_validation.runner.DataLoader",
            lambda *a, **k: pytest.fail("data dump should not be loaded"),
        )
        VALIDATORS.clear()
        register_validator(FakeGeonamesDataValidator())
        try:
            assert run_validators(
                csv_file=self._csv(tmp_path), json_dir=None,
                output_dir=tmp_path / "out", data_dump_path=None,
                geonames_user=None, tests=["all"],
            ) == 0
        finally:
            VALIDATORS.clear()
        assert "Skipping fake-geonames-data" in capsys.readouterr().err


class CapturingDecisionsValidator(BaseValidator):
    name = "capturing-decisions"
    supported_formats = {"csv"}
    output_filename = "capturing_decisions.csv"
    output_fields = ["error"]

    def __init__(self):
        self.seen_client = None
        self.seen_threshold = None

    def run(self, ctx: ValidatorContext) -> list[dict]:
        self.seen_client = ctx.decisions_client
        self.seen_threshold = ctx.decision_threshold
        return []


class TestDecisionsClientWiring:
    def _csv(self, tmp_path):
        csv_file = tmp_path / "test.csv"
        csv_file.write_text("a,b\n1,2\n")
        return csv_file

    def test_standalone_by_default_even_with_env_key(self, tmp_path, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", "sk-env-should-not-auto-bind")
        validator = CapturingDecisionsValidator()
        VALIDATORS.clear()
        register_validator(validator)
        try:
            run_validators(
                csv_file=self._csv(tmp_path), json_dir=None,
                output_dir=tmp_path / "out", data_dump_path=None,
                geonames_user=None, tests=["capturing-decisions"],
            )
            assert validator.seen_client is None
            assert validator.seen_threshold is None
        finally:
            VALIDATORS.clear()

    def test_creates_and_closes_decisions_client_from_api_key(self, tmp_path):
        validator = CapturingDecisionsValidator()
        VALIDATORS.clear()
        register_validator(validator)
        try:
            run_validators(
                csv_file=self._csv(tmp_path), json_dir=None,
                output_dir=tmp_path / "out", data_dump_path=None,
                geonames_user=None, tests=["capturing-decisions"],
                openai_api_key="sk-test-key",
                decisions_model="gpt-6-luna",
                decision_threshold=0.7,
            )
            assert validator.seen_client is not None
            assert validator.seen_client.api_key == "sk-test-key"
            assert validator.seen_client.model == "gpt-6-luna"
            assert validator.seen_threshold == 0.7
        finally:
            VALIDATORS.clear()

    def test_uses_injected_decisions_client(self, tmp_path):
        validator = CapturingDecisionsValidator()
        injected = object()
        VALIDATORS.clear()
        register_validator(validator)
        try:
            run_validators(
                csv_file=self._csv(tmp_path), json_dir=None,
                output_dir=tmp_path / "out", data_dump_path=None,
                geonames_user=None, tests=["capturing-decisions"],
                decisions_client=injected,
            )
            assert validator.seen_client is injected
        finally:
            VALIDATORS.clear()

    def test_invalid_threshold_raises_configuration_error(self, tmp_path):
        with pytest.raises(ConfigurationError, match="decision_threshold"):
            run_validators(
                csv_file=self._csv(tmp_path), json_dir=None,
                output_dir=tmp_path / "out", data_dump_path=None,
                geonames_user=None, tests=["all"],
                decision_threshold=1.5,
            )
