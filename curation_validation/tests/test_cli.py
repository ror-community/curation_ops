from unittest.mock import patch

import pytest

from curation_validation.cli import main, parse_args
from curation_validation.core.decisions import DEFAULT_MODEL


class TestParseArgs:
    def test_csv_only(self):
        args = parse_args(["-c", "input.csv"])
        assert args.csv == "input.csv"
        assert args.json_dir is None
        assert args.openai_api_key is None
        assert args.no_decisions is False
        assert args.decisions_model == DEFAULT_MODEL
        assert args.decision_threshold is None

    def test_json_only(self):
        args = parse_args(["-j", "json_dir/"])
        assert args.json_dir == "json_dir/"
        assert args.csv is None

    def test_both_inputs(self):
        args = parse_args(["-c", "input.csv", "-j", "json_dir/"])
        assert args.csv == "input.csv"
        assert args.json_dir == "json_dir/"

    def test_all_options(self):
        args = parse_args([
            "-c", "input.csv",
            "-j", "json_dir/",
            "-o", "output/",
            "-d", "dump.json",
            "-u", "testuser",
            "--openai-api-key", "sk-test",
            "--decisions-model", "gpt-6-luna",
            "--decision-threshold", "0.75",
            "--test", "validate-fields",
            "--test", "leading-trailing",
        ])
        assert args.csv == "input.csv"
        assert args.json_dir == "json_dir/"
        assert str(args.output_dir) == "output"
        assert args.data_dump == "dump.json"
        assert args.geonames_user == "testuser"
        assert args.openai_api_key == "sk-test"
        assert args.no_decisions is False
        assert args.decisions_model == "gpt-6-luna"
        assert args.decision_threshold == 0.75
        assert args.test == ["validate-fields", "leading-trailing"]

    def test_no_decisions_flag(self):
        args = parse_args(["-c", "input.csv", "--no-decisions"])
        assert args.no_decisions is True
        assert args.openai_api_key is None

    def test_cannot_combine_openai_api_key_and_no_decisions(self):
        with pytest.raises(SystemExit):
            parse_args(["-c", "input.csv", "--openai-api-key", "sk-test", "--no-decisions"])

    @pytest.mark.parametrize("bad_threshold", ["-0.1", "1.1"])
    def test_invalid_decision_threshold(self, bad_threshold):
        with pytest.raises(SystemExit):
            parse_args(["-c", "input.csv", "--decision-threshold", bad_threshold])

    def test_default_output_dir(self):
        args = parse_args(["-c", "input.csv"])
        assert str(args.output_dir) == "."

    def test_default_test_is_all(self):
        args = parse_args(["-c", "input.csv"])
        assert args.test == ["all"]

    def test_requires_at_least_one_input(self):
        with pytest.raises(SystemExit):
            parse_args([])


class TestMainDecisionsConfig:
    def test_uses_openai_api_key_from_env(self, tmp_path, monkeypatch):
        csv_file = tmp_path / "input.csv"
        csv_file.write_text("a\n1\n")
        monkeypatch.setenv("OPENAI_API_KEY", "sk-from-env")

        with patch("sys.argv", ["curation-validation", "-c", str(csv_file)]), \
             patch("curation_validation.runner.run_validators", return_value=0) as mock_run:
            assert main() == 0

        assert mock_run.call_args.kwargs["openai_api_key"] == "sk-from-env"

    def test_no_decisions_ignores_env_api_key(self, tmp_path, monkeypatch):
        csv_file = tmp_path / "input.csv"
        csv_file.write_text("a\n1\n")
        monkeypatch.setenv("OPENAI_API_KEY", "sk-from-env")

        with patch("sys.argv", ["curation-validation", "-c", str(csv_file), "--no-decisions"]), \
             patch("curation_validation.runner.run_validators", return_value=0) as mock_run:
            assert main() == 0

        assert mock_run.call_args.kwargs["openai_api_key"] is None

    def test_runs_standalone_when_no_key_set(self, tmp_path, monkeypatch):
        csv_file = tmp_path / "input.csv"
        csv_file.write_text("a\n1\n")
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)

        with patch("sys.argv", ["curation-validation", "-c", str(csv_file)]), \
             patch("curation_validation.runner.run_validators", return_value=0) as mock_run:
            assert main() == 0

        assert mock_run.call_args.kwargs["openai_api_key"] is None

    def test_decisions_api_error_returns_nonzero_exit_code(self, tmp_path, capsys):
        from curation_validation.core.exceptions import DecisionsAPIError

        csv_file = tmp_path / "input.csv"
        csv_file.write_text("a\n1\n")

        with patch("sys.argv", ["curation-validation", "-c", str(csv_file)]), \
             patch(
                 "curation_validation.runner.run_validators",
                 side_effect=DecisionsAPIError("Invalid API key", status_code=401),
             ):
            assert main() == 1

        assert "Invalid API key" in capsys.readouterr().err
