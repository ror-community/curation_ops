from unittest.mock import MagicMock

import pytest
import requests

from curation_validation.core.decisions import (
    DEFAULT_BASE_URL,
    DEFAULT_MODEL,
    MAX_QUESTIONS_PER_REQUEST,
    ChoiceAnswer,
    ChoiceOption,
    ChoiceProbability,
    ChoiceQuestion,
    DecisionRequest,
    DecisionResponse,
    DecisionUsage,
    DecisionsClient,
    ImagePart,
    JsonPart,
    Message,
    PredicateAnswer,
    PredicateQuestion,
    RefusalAnswer,
    ScoreAnswer,
    ScoreLevel,
    ScoreProbability,
    ScoreQuestion,
    TextPart,
)
from curation_validation.core.exceptions import ConfigurationError, DecisionsAPIError


def _mock_response(status_code=200, json_body=None, text=""):
    resp = MagicMock(spec=requests.Response)
    resp.status_code = status_code
    resp.text = text
    if json_body is not None:
        resp.json.return_value = json_body
    else:
        resp.json.side_effect = ValueError("not json")
    return resp


class TestPartSerialization:
    def test_text_part_basic(self):
        assert TextPart("hello").to_dict() == {"type": "input_text", "text": "hello"}

    def test_text_part_with_cache_breakpoint(self):
        part = TextPart("prefix", prompt_cache_breakpoint=True)
        assert part.to_dict() == {
            "type": "input_text",
            "text": "prefix",
            "prompt_cache_breakpoint": {"mode": "explicit"},
        }

    def test_text_part_rejects_breakpoint_in_question(self):
        part = TextPart("q", prompt_cache_breakpoint=True)
        with pytest.raises(ValueError, match="prompt_cache_breakpoint"):
            part.to_dict(allow_cache_breakpoint=False)

    def test_json_part_dict(self):
        part = JsonPart({"id": "123", "names": ["A"]})
        assert part.to_dict() == {"type": "input_json", "data": {"id": "123", "names": ["A"]}}

    def test_json_part_list_of_dicts(self):
        part = JsonPart([{"a": 1}, {"b": 2}])
        assert part.to_dict() == {"type": "input_json", "data": [{"a": 1}, {"b": 2}]}

    @pytest.mark.parametrize("bad_data", ["text", 123, ["not-a-dict"], [{"a": 1}, "bad"]])
    def test_json_part_rejects_non_object_data(self, bad_data):
        with pytest.raises(ValueError, match="dict"):
            JsonPart(bad_data)

    def test_image_part_serialization(self):
        part = ImagePart("https://example.com/a.png", detail="high", prompt_cache_breakpoint=True)
        assert part.to_dict() == {
            "type": "input_image",
            "image_url": "https://example.com/a.png",
            "detail": "high",
            "prompt_cache_breakpoint": {"mode": "explicit"},
        }

    def test_image_part_rejects_invalid_url(self):
        with pytest.raises(ValueError, match="image_url"):
            ImagePart("file_abc123")

    def test_image_part_rejects_invalid_detail(self):
        with pytest.raises(ValueError, match="detail"):
            ImagePart("https://example.com/a.png", detail="ultra")

    def test_message_user_with_json_and_text(self):
        msg = Message(
            role="user",
            content=[TextPart("Evaluate"), JsonPart({"k": "v"})],
        )
        assert msg.to_dict() == {
            "role": "user",
            "content": [
                {"type": "input_text", "text": "Evaluate"},
                {"type": "input_json", "data": {"k": "v"}},
            ],
        }

    @pytest.mark.parametrize("role", ["developer", "system"])
    def test_developer_and_system_reject_non_text_parts(self, role):
        with pytest.raises(ValueError, match="text content only"):
            Message(role=role, content=[JsonPart({"a": 1})])

    def test_message_rejects_invalid_role(self):
        with pytest.raises(ValueError, match="role"):
            Message(role="tool", content="hi")


class TestQuestionValidationAndSerialization:
    def test_predicate_question_string(self):
        q = PredicateQuestion(instructions="Is it damaged?", name="damaged")
        assert q.to_dict() == {
            "type": "predicate",
            "name": "damaged",
            "instructions": "Is it damaged?",
        }

    def test_predicate_question_multimodal_parts(self):
        q = PredicateQuestion(
            name="cand1",
            instructions=[
                TextPart("Compare candidate"),
                JsonPart({"name": "Test Org"}),
            ],
        )
        assert q.to_dict() == {
            "type": "predicate",
            "name": "cand1",
            "instructions": [
                {"type": "input_text", "text": "Compare candidate"},
                {"type": "input_json", "data": {"name": "Test Org"}},
            ],
        }

    def test_predicate_question_rejects_empty_parts(self):
        q = PredicateQuestion(instructions=[])
        with pytest.raises(ValueError, match="at least one"):
            q.to_dict()

    def test_predicate_question_rejects_cache_breakpoint_in_instructions(self):
        q = PredicateQuestion(instructions=[TextPart("hi", prompt_cache_breakpoint=True)])
        with pytest.raises(ValueError, match="prompt_cache_breakpoint"):
            q.to_dict()

    def test_choice_question(self):
        q = ChoiceQuestion(
            name="dept",
            instructions="Route ticket",
            choices=[
                ChoiceOption("billing", "Invoices"),
                ChoiceOption("support"),
                ChoiceOption(True, "Boolean distinct from string"),
                ChoiceOption("true", "String true"),
            ],
        )
        assert q.to_dict() == {
            "type": "choice",
            "name": "dept",
            "instructions": "Route ticket",
            "choices": [
                {"value": "billing", "description": "Invoices"},
                {"value": "support"},
                {"value": True, "description": "Boolean distinct from string"},
                {"value": "true", "description": "String true"},
            ],
        }

    def test_choice_question_validation(self):
        with pytest.raises(ValueError, match="between 2 and 255"):
            ChoiceQuestion("Pick one", [ChoiceOption("only_one")])
        with pytest.raises(ValueError, match="Duplicate choice"):
            ChoiceQuestion("Pick one", [ChoiceOption("a"), ChoiceOption("a")])
        with pytest.raises(ValueError, match="str or bool"):
            ChoiceOption(123)

    def test_score_question(self):
        q = ScoreQuestion(
            name="severity",
            instructions="How severe?",
            levels=[
                ScoreLevel("Low", "Minor"),
                ScoreLevel("High", "Critical"),
            ],
        )
        assert q.to_dict() == {
            "type": "score",
            "name": "severity",
            "instructions": "How severe?",
            "levels": [
                {"label": "Low", "description": "Minor"},
                {"label": "High", "description": "Critical"},
            ],
        }

    def test_score_question_validation(self):
        with pytest.raises(ValueError, match="non-empty"):
            ScoreLevel("")
        with pytest.raises(ValueError, match="between 2 and 10"):
            ScoreQuestion("Rate", [ScoreLevel("Only one")])
        with pytest.raises(ValueError, match="between 2 and 10"):
            ScoreQuestion("Rate", [ScoreLevel(f"L{i}") for i in range(11)])


class TestDecisionsClientInit:
    def test_requires_non_empty_api_key(self):
        with pytest.raises(ConfigurationError):
            DecisionsClient("")
        with pytest.raises(ConfigurationError):
            DecisionsClient("   ")

    def test_from_env_reads_openai_env_vars(self, monkeypatch):
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test-env")
        monkeypatch.setenv("OPENAI_BASE_URL", "https://proxy.example.com/v1/")
        monkeypatch.setenv("OPENAI_ORG_ID", "org-123")
        monkeypatch.setenv("OPENAI_PROJECT_ID", "proj-456")

        client = DecisionsClient.from_env()
        try:
            assert client.api_key == "sk-test-env"
            assert client.base_url == "https://proxy.example.com/v1"
            assert client.organization == "org-123"
            assert client.project == "proj-456"
            assert client.model == DEFAULT_MODEL
        finally:
            client.close()

    def test_from_env_raises_without_key(self, monkeypatch):
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        with pytest.raises(ConfigurationError, match="OPENAI_API_KEY"):
            DecisionsClient.from_env()


class TestDecisionsClientRequests:
    def test_decide_parses_all_answer_types_and_usage(self):
        session = MagicMock(spec=requests.Session)
        session.post.return_value = _mock_response(
            200,
            {
                "model": "gpt-6-luna",
                "answers": [
                    {"type": "predicate", "name": "is_dup", "probability": 0.92},
                    {
                        "type": "choice",
                        "name": "category",
                        "choice": "same",
                        "confidence": 0.88,
                        "probabilities": [
                            {"value": "same", "probability": 0.91},
                            {"value": "different", "probability": 0.09},
                        ],
                    },
                    {
                        "type": "score",
                        "name": "severity",
                        "score": 1.25,
                        "confidence": 0.7,
                        "probabilities": [
                            {"value": 0, "label": "Low", "probability": 0.1},
                            {"value": 1, "label": "Med", "probability": 0.55},
                            {"value": 2, "label": "High", "probability": 0.35},
                        ],
                    },
                    {"type": "refusal", "name": "blocked"},
                ],
                "usage": {
                    "input_tokens": 120,
                    "input_tokens_details": {"cached_tokens": 40, "cache_write_tokens": 20},
                    "output_tokens": 0,
                    "output_tokens_details": {"reasoning_tokens": 0},
                    "total_tokens": 120,
                },
            },
        )

        client = DecisionsClient(
            api_key="sk-test",
            organization="org-1",
            project="proj-2",
            session=session,
        )
        result = client.decide(
            input=[
                Message(role="developer", content="System rules"),
                Message(role="user", content=[TextPart("Record"), JsonPart({"name": "Org"})]),
            ],
            questions=[
                PredicateQuestion("Same org?", name="is_dup"),
                ChoiceQuestion(
                    "Classify",
                    [ChoiceOption("same"), ChoiceOption("different")],
                    name="category",
                ),
                ScoreQuestion(
                    "Severity",
                    [ScoreLevel("Low"), ScoreLevel("Med"), ScoreLevel("High")],
                    name="severity",
                ),
                PredicateQuestion("Blocked?", name="blocked"),
            ],
            prompt_cache_key="ror-dups",
            prompt_cache_options={"mode": "implicit", "ttl": "30m"},
            safety_identifier="user-1",
        )

        session.post.assert_called_once()
        call_kwargs = session.post.call_args.kwargs
        assert session.post.call_args.args[0] == f"{DEFAULT_BASE_URL}/decisions"
        assert call_kwargs["headers"]["Authorization"] == "Bearer sk-test"
        assert call_kwargs["headers"]["OpenAI-Organization"] == "org-1"
        assert call_kwargs["headers"]["OpenAI-Project"] == "proj-2"
        body = call_kwargs["json"]
        assert body["model"] == DEFAULT_MODEL
        assert body["prompt_cache_key"] == "ror-dups"
        assert body["prompt_cache_options"] == {"mode": "implicit", "ttl": "30m"}
        assert body["safety_identifier"] == "user-1"
        assert len(body["questions"]) == 4

        assert isinstance(result, DecisionResponse)
        assert result.model == "gpt-6-luna"
        assert result.answer_by_name("is_dup") == PredicateAnswer(name="is_dup", probability=0.92)
        assert result.answer_by_name("category") == ChoiceAnswer(
            name="category",
            choice="same",
            confidence=0.88,
            probabilities=(
                ChoiceProbability(value="same", probability=0.91),
                ChoiceProbability(value="different", probability=0.09),
            ),
        )
        assert result.answer_by_name("severity") == ScoreAnswer(
            name="severity",
            score=1.25,
            confidence=0.7,
            probabilities=(
                ScoreProbability(value=0, label="Low", probability=0.1),
                ScoreProbability(value=1, label="Med", probability=0.55),
                ScoreProbability(value=2, label="High", probability=0.35),
            ),
        )
        assert result.answer_by_name("blocked") == RefusalAnswer(name="blocked")
        assert set(result.answers_by_name()) == {"is_dup", "category", "severity", "blocked"}
        assert result.usage == DecisionUsage(
            input_tokens=120,
            cached_tokens=40,
            cache_write_tokens=20,
            output_tokens=0,
            reasoning_tokens=0,
            total_tokens=120,
        )

    def test_answer_by_name_missing_raises_key_error(self):
        resp = DecisionResponse(model="gpt-6-luna", answers=(), usage=DecisionUsage())
        with pytest.raises(KeyError):
            resp.answer_by_name("nope")

    def test_chunks_requests_above_400_questions(self):
        session = MagicMock(spec=requests.Session)
        total_questions = MAX_QUESTIONS_PER_REQUEST + 5

        def fake_post(url, headers, json, timeout):
            qs = json["questions"]
            return _mock_response(
                200,
                {
                    "model": "gpt-6-luna",
                    "answers": [
                        {"type": "predicate", "name": q["name"], "probability": 0.5}
                        for q in qs
                    ],
                    "usage": {
                        "input_tokens": 100,
                        "input_tokens_details": {"cached_tokens": 50, "cache_write_tokens": 0},
                        "output_tokens": 0,
                        "total_tokens": 100,
                    },
                },
            )

        session.post.side_effect = fake_post
        client = DecisionsClient(api_key="sk-test", session=session)
        questions = [
            PredicateQuestion(f"Check {i}", name=f"q{i}")
            for i in range(total_questions)
        ]

        result = client.decide(input="shared evidence", questions=questions)

        assert session.post.call_count == 2
        first_chunk_len = len(session.post.call_args_list[0].kwargs["json"]["questions"])
        second_chunk_len = len(session.post.call_args_list[1].kwargs["json"]["questions"])
        assert first_chunk_len == MAX_QUESTIONS_PER_REQUEST
        assert second_chunk_len == 5
        assert [a.name for a in result.answers] == [f"q{i}" for i in range(total_questions)]
        assert result.usage.input_tokens == 200
        assert result.usage.cached_tokens == 100
        assert result.usage.total_tokens == 200

    def test_decide_batch_preserves_order(self):
        session = MagicMock(spec=requests.Session)

        def fake_post(url, headers, json, timeout):
            q_name = json["questions"][0]["name"]
            idx = int(q_name.removeprefix("item_"))
            return _mock_response(
                200,
                {
                    "model": "gpt-6-luna",
                    "answers": [{"type": "predicate", "name": q_name, "probability": idx / 10.0}],
                    "usage": {"input_tokens": 10, "total_tokens": 10},
                },
            )

        session.post.side_effect = fake_post
        client = DecisionsClient(api_key="sk-test", session=session)
        batch = [
            DecisionRequest(
                input=f"input {i}",
                questions=[PredicateQuestion("check", name=f"item_{i}")],
            )
            for i in range(6)
        ]

        responses = client.decide_batch(batch, max_workers=3)

        assert [r.answers[0].name for r in responses] == [f"item_{i}" for i in range(6)]
        assert [r.answers[0].probability for r in responses] == [i / 10.0 for i in range(6)]

    def test_decide_batch_empty(self):
        session = MagicMock(spec=requests.Session)
        client = DecisionsClient(api_key="sk-test", session=session)
        assert client.decide_batch([]) == []
        session.post.assert_not_called()

    def test_input_validation_errors(self):
        client = DecisionsClient(api_key="sk-test", session=MagicMock(spec=requests.Session))
        with pytest.raises(ValueError, match="at least one question"):
            client.decide("hi", [])
        with pytest.raises(ValueError, match="64 characters"):
            client.decide("hi", [PredicateQuestion("q")], prompt_cache_key="x" * 65)
        with pytest.raises(ValueError, match="128 characters"):
            client.decide("hi", [PredicateQuestion("q")], safety_identifier="x" * 129)

    def test_http_error_extracts_openai_error_message(self):
        session = MagicMock(spec=requests.Session)
        session.post.return_value = _mock_response(
            401,
            {"error": {"message": "Invalid API key", "type": "invalid_request_error"}},
        )
        client = DecisionsClient(api_key="sk-bad", session=session)

        with pytest.raises(DecisionsAPIError) as exc_info:
            client.decide("hi", [PredicateQuestion("q")])

        assert exc_info.value.status_code == 401
        assert exc_info.value.error_type == "invalid_request_error"
        assert "Invalid API key" in str(exc_info.value)

    def test_http_error_non_json_body(self):
        session = MagicMock(spec=requests.Session)
        session.post.return_value = _mock_response(502, text="Bad Gateway")
        client = DecisionsClient(api_key="sk-test", session=session)

        with pytest.raises(DecisionsAPIError) as exc_info:
            client.decide("hi", [PredicateQuestion("q")])

        assert exc_info.value.status_code == 502
        assert "Bad Gateway" in str(exc_info.value)

    def test_request_exception_wrapped(self):
        session = MagicMock(spec=requests.Session)
        session.post.side_effect = requests.Timeout("timed out")
        client = DecisionsClient(api_key="sk-test", session=session)

        with pytest.raises(DecisionsAPIError, match="timed out"):
            client.decide("hi", [PredicateQuestion("q")])

    def test_answer_count_mismatch_raises(self):
        session = MagicMock(spec=requests.Session)
        session.post.return_value = _mock_response(
            200,
            {"model": "gpt-6-luna", "answers": []},
        )
        client = DecisionsClient(api_key="sk-test", session=session)

        with pytest.raises(DecisionsAPIError, match="returned 0 answers for 1 questions"):
            client.decide("hi", [PredicateQuestion("q")])

    def test_unknown_answer_type_raises(self):
        session = MagicMock(spec=requests.Session)
        session.post.return_value = _mock_response(
            200,
            {"model": "gpt-6-luna", "answers": [{"type": "mystery", "name": "q"}]},
        )
        client = DecisionsClient(api_key="sk-test", session=session)

        with pytest.raises(DecisionsAPIError, match="Unexpected decision answer type"):
            client.decide("hi", [PredicateQuestion("q")])
