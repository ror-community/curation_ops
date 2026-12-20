"""General-purpose client for the OpenAI Decisions API (POST /v1/decisions).

Docs: https://developers.openai.com/api/docs/guides/decisions

Supports all three question types (predicate, choice, score), structured JSON
and image evidence parts, prompt caching controls, automatic chunking above the
400-question per-request limit, refusal handling, and concurrent batching.
"""

from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import os
from typing import Any, Literal, Optional, Union

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from curation_validation.core.exceptions import ConfigurationError, DecisionsAPIError

DEFAULT_BASE_URL = "https://api.openai.com/v1"
DEFAULT_MODEL = "gpt-6-luna"
MAX_QUESTIONS_PER_REQUEST = 400
DEFAULT_TIMEOUT = 60.0
DEFAULT_MAX_WORKERS = 5

_VALID_IMAGE_DETAILS = {"low", "high", "auto", "original"}
_VALID_ROLES = {"user", "developer", "system", "assistant"}


@dataclass(frozen=True)
class TextPart:
    text: str
    prompt_cache_breakpoint: bool = False

    def to_dict(self, *, allow_cache_breakpoint: bool = True) -> dict[str, Any]:
        if self.prompt_cache_breakpoint and not allow_cache_breakpoint:
            raise ValueError("prompt_cache_breakpoint is not supported in question instructions")
        part: dict[str, Any] = {"type": "input_text", "text": self.text}
        if self.prompt_cache_breakpoint:
            part["prompt_cache_breakpoint"] = {"mode": "explicit"}
        return part


@dataclass(frozen=True)
class JsonPart:
    data: Union[dict[str, Any], list[dict[str, Any]]]

    def __post_init__(self) -> None:
        if isinstance(self.data, dict):
            return
        if isinstance(self.data, list) and all(isinstance(item, dict) for item in self.data):
            return
        raise ValueError("JsonPart data must be a dict or a list of dicts")

    def to_dict(self, *, allow_cache_breakpoint: bool = True) -> dict[str, Any]:
        return {"type": "input_json", "data": self.data}


@dataclass(frozen=True)
class ImagePart:
    image_url: str
    detail: Optional[Literal["low", "high", "auto", "original"]] = None
    prompt_cache_breakpoint: bool = False

    def __post_init__(self) -> None:
        if not (
            self.image_url.startswith("data:")
            or self.image_url.startswith("http://")
            or self.image_url.startswith("https://")
        ):
            raise ValueError("ImagePart image_url must be a data: URL or http(s):// URL")
        if self.detail is not None and self.detail not in _VALID_IMAGE_DETAILS:
            raise ValueError(f"ImagePart detail must be one of {sorted(_VALID_IMAGE_DETAILS)}")

    def to_dict(self, *, allow_cache_breakpoint: bool = True) -> dict[str, Any]:
        if self.prompt_cache_breakpoint and not allow_cache_breakpoint:
            raise ValueError("prompt_cache_breakpoint is not supported in question instructions")
        part: dict[str, Any] = {"type": "input_image", "image_url": self.image_url}
        if self.detail is not None:
            part["detail"] = self.detail
        if self.prompt_cache_breakpoint:
            part["prompt_cache_breakpoint"] = {"mode": "explicit"}
        return part


InputPart = Union[TextPart, JsonPart, ImagePart, dict[str, Any]]
QuestionPart = Union[TextPart, JsonPart, ImagePart, dict[str, Any]]
QuestionInstructions = Union[str, Sequence[QuestionPart]]


def _serialize_part(part: InputPart, *, allow_cache_breakpoint: bool = True) -> dict[str, Any]:
    if isinstance(part, dict):
        return part
    return part.to_dict(allow_cache_breakpoint=allow_cache_breakpoint)


def _serialize_instructions(instructions: QuestionInstructions) -> Union[str, list[dict[str, Any]]]:
    if isinstance(instructions, str):
        return instructions
    parts = [_serialize_part(part, allow_cache_breakpoint=False) for part in instructions]
    if not parts:
        raise ValueError("Question instructions must contain at least one content part")
    return parts


@dataclass(frozen=True)
class Message:
    role: Literal["user", "developer", "system", "assistant"]
    content: Union[str, Sequence[InputPart]]

    def __post_init__(self) -> None:
        if self.role not in _VALID_ROLES:
            raise ValueError(f"Message role must be one of {sorted(_VALID_ROLES)}")
        if not isinstance(self.content, str) and self.role in ("developer", "system"):
            for part in self.content:
                if isinstance(part, (JsonPart, ImagePart)):
                    raise ValueError(
                        f"Message with role '{self.role}' supports text content only"
                    )

    def to_dict(self) -> dict[str, Any]:
        if isinstance(self.content, str):
            serialized_content: Any = self.content
        else:
            serialized_content = [
                _serialize_part(part, allow_cache_breakpoint=True)
                for part in self.content
            ]
        return {"role": self.role, "content": serialized_content}


DecisionInput = Union[str, Sequence[Union[Message, dict[str, Any]]]]


@dataclass(frozen=True)
class PredicateQuestion:
    instructions: QuestionInstructions
    name: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "type": "predicate",
            "instructions": _serialize_instructions(self.instructions),
        }
        if self.name is not None:
            payload["name"] = self.name
        return payload


@dataclass(frozen=True)
class ChoiceOption:
    value: Union[str, bool]
    description: Optional[str] = None

    def __post_init__(self) -> None:
        if not isinstance(self.value, (str, bool)):
            raise ValueError("ChoiceOption value must be a str or bool")

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"value": self.value}
        if self.description is not None:
            payload["description"] = self.description
        return payload


@dataclass(frozen=True)
class ChoiceQuestion:
    instructions: QuestionInstructions
    choices: Sequence[ChoiceOption]
    name: Optional[str] = None

    def __post_init__(self) -> None:
        if not (2 <= len(self.choices) <= 255):
            raise ValueError("ChoiceQuestion requires between 2 and 255 choices")
        seen = set()
        for option in self.choices:
            key = (type(option.value), option.value)
            if key in seen:
                raise ValueError(f"Duplicate choice value: {option.value!r}")
            seen.add(key)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "type": "choice",
            "instructions": _serialize_instructions(self.instructions),
            "choices": [choice.to_dict() for choice in self.choices],
        }
        if self.name is not None:
            payload["name"] = self.name
        return payload


@dataclass(frozen=True)
class ScoreLevel:
    label: str
    description: Optional[str] = None

    def __post_init__(self) -> None:
        if not self.label:
            raise ValueError("ScoreLevel label must be non-empty")

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"label": self.label}
        if self.description is not None:
            payload["description"] = self.description
        return payload


@dataclass(frozen=True)
class ScoreQuestion:
    instructions: QuestionInstructions
    levels: Sequence[ScoreLevel]
    name: Optional[str] = None

    def __post_init__(self) -> None:
        if not (2 <= len(self.levels) <= 10):
            raise ValueError("ScoreQuestion requires between 2 and 10 levels")

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "type": "score",
            "instructions": _serialize_instructions(self.instructions),
            "levels": [level.to_dict() for level in self.levels],
        }
        if self.name is not None:
            payload["name"] = self.name
        return payload


DecisionQuestion = Union[PredicateQuestion, ChoiceQuestion, ScoreQuestion, dict[str, Any]]


@dataclass(frozen=True)
class DecisionRequest:
    input: DecisionInput
    questions: Sequence[DecisionQuestion]
    model: Optional[str] = None
    prompt_cache_key: Optional[str] = None
    prompt_cache_options: Optional[dict[str, Any]] = None
    safety_identifier: Optional[str] = None


@dataclass(frozen=True)
class PredicateAnswer:
    name: Optional[str]
    probability: float
    type: Literal["predicate"] = "predicate"


@dataclass(frozen=True)
class ChoiceProbability:
    value: Union[str, bool]
    probability: float


@dataclass(frozen=True)
class ChoiceAnswer:
    name: Optional[str]
    choice: Union[str, bool]
    confidence: float
    probabilities: tuple[ChoiceProbability, ...]
    type: Literal["choice"] = "choice"


@dataclass(frozen=True)
class ScoreProbability:
    value: int
    label: str
    probability: float


@dataclass(frozen=True)
class ScoreAnswer:
    name: Optional[str]
    score: float
    confidence: float
    probabilities: tuple[ScoreProbability, ...]
    type: Literal["score"] = "score"


@dataclass(frozen=True)
class RefusalAnswer:
    name: Optional[str]
    type: Literal["refusal"] = "refusal"


DecisionAnswer = Union[PredicateAnswer, ChoiceAnswer, ScoreAnswer, RefusalAnswer]


@dataclass(frozen=True)
class DecisionUsage:
    input_tokens: int = 0
    cached_tokens: int = 0
    cache_write_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    total_tokens: int = 0

    @classmethod
    def from_dict(cls, data: Optional[dict[str, Any]]) -> "DecisionUsage":
        if not data:
            return cls()
        input_details = data.get("input_tokens_details") or {}
        output_details = data.get("output_tokens_details") or {}
        return cls(
            input_tokens=int(data.get("input_tokens", 0)),
            cached_tokens=int(input_details.get("cached_tokens", 0)),
            cache_write_tokens=int(input_details.get("cache_write_tokens", 0)),
            output_tokens=int(data.get("output_tokens", 0)),
            reasoning_tokens=int(output_details.get("reasoning_tokens", 0)),
            total_tokens=int(data.get("total_tokens", 0)),
        )

    def __add__(self, other: "DecisionUsage") -> "DecisionUsage":
        return DecisionUsage(
            input_tokens=self.input_tokens + other.input_tokens,
            cached_tokens=self.cached_tokens + other.cached_tokens,
            cache_write_tokens=self.cache_write_tokens + other.cache_write_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            reasoning_tokens=self.reasoning_tokens + other.reasoning_tokens,
            total_tokens=self.total_tokens + other.total_tokens,
        )


@dataclass(frozen=True)
class DecisionResponse:
    model: str
    answers: tuple[DecisionAnswer, ...]
    usage: DecisionUsage

    def answer_by_name(self, name: str) -> DecisionAnswer:
        for answer in self.answers:
            if answer.name == name:
                return answer
        raise KeyError(f"No decision answer named {name!r}")

    def answers_by_name(self) -> dict[str, DecisionAnswer]:
        return {
            answer.name: answer
            for answer in self.answers
            if answer.name is not None
        }


def _parse_answer(raw: dict[str, Any]) -> DecisionAnswer:
    answer_type = raw.get("type")
    name = raw.get("name")

    if answer_type == "predicate":
        return PredicateAnswer(name=name, probability=float(raw["probability"]))

    if answer_type == "choice":
        probs = tuple(
            ChoiceProbability(value=item["value"], probability=float(item["probability"]))
            for item in raw.get("probabilities", [])
        )
        return ChoiceAnswer(
            name=name,
            choice=raw["choice"],
            confidence=float(raw["confidence"]),
            probabilities=probs,
        )

    if answer_type == "score":
        probs = tuple(
            ScoreProbability(
                value=int(item["value"]),
                label=str(item["label"]),
                probability=float(item["probability"]),
            )
            for item in raw.get("probabilities", [])
        )
        return ScoreAnswer(
            name=name,
            score=float(raw["score"]),
            confidence=float(raw["confidence"]),
            probabilities=probs,
        )

    if answer_type == "refusal":
        return RefusalAnswer(name=name)

    raise DecisionsAPIError(f"Unexpected decision answer type: {answer_type!r}")


def _serialize_input(input_data: DecisionInput) -> Union[str, list[dict[str, Any]]]:
    if isinstance(input_data, str):
        return input_data
    serialized = []
    for item in input_data:
        if isinstance(item, Message):
            serialized.append(item.to_dict())
        elif isinstance(item, dict):
            serialized.append(item)
        else:
            raise ValueError(f"Unsupported decision input item: {type(item).__name__}")
    return serialized


def _serialize_question(question: DecisionQuestion) -> dict[str, Any]:
    if isinstance(question, dict):
        return question
    return question.to_dict()


def _create_session(max_retries: int) -> requests.Session:
    session = requests.Session()
    retry = Retry(
        total=max_retries,
        backoff_factor=1.0,
        status_forcelist=[408, 409, 429, 500, 502, 503, 504],
        allowed_methods=frozenset(["POST"]),
        respect_retry_after_header=True,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=16, pool_maxsize=16)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def _extract_error_details(response: requests.Response) -> tuple[str, Optional[str]]:
    try:
        body = response.json()
    except ValueError:
        text = response.text.strip()
        return text or f"HTTP {response.status_code}", None

    error_obj = body.get("error") if isinstance(body, dict) else None
    if isinstance(error_obj, dict):
        message = str(error_obj.get("message") or body)
        error_type = error_obj.get("type")
        return message, str(error_type) if error_type is not None else None
    return str(body), None


class DecisionsClient:
    """HTTP client for OpenAI's Decisions API (POST /v1/decisions)."""

    def __init__(
        self,
        api_key: str,
        *,
        model: str = DEFAULT_MODEL,
        base_url: Optional[str] = None,
        organization: Optional[str] = None,
        project: Optional[str] = None,
        timeout: float = DEFAULT_TIMEOUT,
        max_retries: int = 3,
        session: Optional[requests.Session] = None,
    ):
        if not api_key or not api_key.strip():
            raise ConfigurationError("OpenAI API key is required for DecisionsClient")

        self.api_key = api_key.strip()
        self.model = model
        self.base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self.organization = organization
        self.project = project
        self.timeout = timeout
        self._owns_session = session is None
        self._session = session or _create_session(max_retries)

    @classmethod
    def from_env(
        cls,
        api_key: Optional[str] = None,
        *,
        model: Optional[str] = None,
        base_url: Optional[str] = None,
        organization: Optional[str] = None,
        project: Optional[str] = None,
        timeout: float = DEFAULT_TIMEOUT,
        max_retries: int = 3,
    ) -> "DecisionsClient":
        resolved_key = api_key or os.environ.get("OPENAI_API_KEY")
        if not resolved_key or not resolved_key.strip():
            raise ConfigurationError(
                "OpenAI API key not provided; pass --openai-api-key or set OPENAI_API_KEY"
            )
        return cls(
            api_key=resolved_key,
            model=model or DEFAULT_MODEL,
            base_url=base_url or os.environ.get("OPENAI_BASE_URL") or DEFAULT_BASE_URL,
            organization=organization or os.environ.get("OPENAI_ORG_ID") or None,
            project=project or os.environ.get("OPENAI_PROJECT_ID") or None,
            timeout=timeout,
            max_retries=max_retries,
        )

    def close(self) -> None:
        if self._owns_session:
            self._session.close()

    def __enter__(self) -> "DecisionsClient":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _headers(self) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        if self.organization:
            headers["OpenAI-Organization"] = self.organization
        if self.project:
            headers["OpenAI-Project"] = self.project
        return headers

    def _post_chunk(
        self,
        serialized_input: Union[str, list[dict[str, Any]]],
        serialized_questions: list[dict[str, Any]],
        *,
        model: str,
        prompt_cache_key: Optional[str],
        prompt_cache_options: Optional[dict[str, Any]],
        safety_identifier: Optional[str],
    ) -> DecisionResponse:
        payload: dict[str, Any] = {
            "model": model,
            "input": serialized_input,
            "questions": serialized_questions,
        }
        if prompt_cache_key is not None:
            payload["prompt_cache_key"] = prompt_cache_key
        if prompt_cache_options is not None:
            payload["prompt_cache_options"] = prompt_cache_options
        if safety_identifier is not None:
            payload["safety_identifier"] = safety_identifier

        url = f"{self.base_url}/decisions"
        try:
            response = self._session.post(
                url,
                headers=self._headers(),
                json=payload,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise DecisionsAPIError(f"OpenAI Decisions API request failed: {exc}") from exc

        if response.status_code >= 400:
            message, error_type = _extract_error_details(response)
            raise DecisionsAPIError(
                f"OpenAI Decisions API returned HTTP {response.status_code}: {message}",
                status_code=response.status_code,
                error_type=error_type,
            )

        try:
            data = response.json()
        except ValueError as exc:
            raise DecisionsAPIError("OpenAI Decisions API returned invalid JSON") from exc

        if not isinstance(data, dict) or not isinstance(data.get("answers"), list):
            raise DecisionsAPIError("OpenAI Decisions API response missing 'answers' list")

        try:
            answers = tuple(_parse_answer(item) for item in data["answers"])
        except (KeyError, TypeError, ValueError) as exc:
            raise DecisionsAPIError(f"Malformed answer in Decisions API response: {exc}") from exc

        if len(answers) != len(serialized_questions):
            raise DecisionsAPIError(
                f"Decisions API returned {len(answers)} answers for "
                f"{len(serialized_questions)} questions"
            )

        return DecisionResponse(
            model=str(data.get("model", model)),
            answers=answers,
            usage=DecisionUsage.from_dict(data.get("usage")),
        )

    def decide(
        self,
        input: DecisionInput,
        questions: Sequence[DecisionQuestion],
        *,
        model: Optional[str] = None,
        prompt_cache_key: Optional[str] = None,
        prompt_cache_options: Optional[dict[str, Any]] = None,
        safety_identifier: Optional[str] = None,
    ) -> DecisionResponse:
        """Evaluate one or more questions against shared input evidence.

        Automatically chunks requests with more than 400 questions while reusing
        the shared input across chunks.
        """
        if not questions:
            raise ValueError("questions must contain at least one question")
        if prompt_cache_key is not None and len(prompt_cache_key) > 64:
            raise ValueError("prompt_cache_key must be at most 64 characters")
        if safety_identifier is not None and len(safety_identifier) > 128:
            raise ValueError("safety_identifier must be at most 128 characters")

        resolved_model = model or self.model
        serialized_input = _serialize_input(input)
        serialized_questions = [_serialize_question(q) for q in questions]

        all_answers: list[DecisionAnswer] = []
        total_usage = DecisionUsage()
        response_model = resolved_model

        for start in range(0, len(serialized_questions), MAX_QUESTIONS_PER_REQUEST):
            chunk = serialized_questions[start : start + MAX_QUESTIONS_PER_REQUEST]
            chunk_response = self._post_chunk(
                serialized_input,
                chunk,
                model=resolved_model,
                prompt_cache_key=prompt_cache_key,
                prompt_cache_options=prompt_cache_options,
                safety_identifier=safety_identifier,
            )
            response_model = chunk_response.model
            all_answers.extend(chunk_response.answers)
            total_usage = total_usage + chunk_response.usage

        return DecisionResponse(
            model=response_model,
            answers=tuple(all_answers),
            usage=total_usage,
        )

    def decide_batch(
        self,
        requests_list: Sequence[DecisionRequest],
        *,
        max_workers: int = DEFAULT_MAX_WORKERS,
    ) -> list[DecisionResponse]:
        """Evaluate multiple independent DecisionRequests concurrently in order."""
        if not requests_list:
            return []

        def _run_one(req: DecisionRequest) -> DecisionResponse:
            return self.decide(
                input=req.input,
                questions=req.questions,
                model=req.model,
                prompt_cache_key=req.prompt_cache_key,
                prompt_cache_options=req.prompt_cache_options,
                safety_identifier=req.safety_identifier,
            )

        workers = max(1, min(max_workers, len(requests_list)))
        if workers == 1:
            return [_run_one(req) for req in requests_list]

        with ThreadPoolExecutor(max_workers=workers) as executor:
            return list(executor.map(_run_one, requests_list))


__all__ = [
    "DEFAULT_BASE_URL",
    "DEFAULT_MAX_WORKERS",
    "DEFAULT_MODEL",
    "DEFAULT_TIMEOUT",
    "MAX_QUESTIONS_PER_REQUEST",
    "ChoiceAnswer",
    "ChoiceOption",
    "ChoiceProbability",
    "ChoiceQuestion",
    "DecisionAnswer",
    "DecisionInput",
    "DecisionQuestion",
    "DecisionRequest",
    "DecisionResponse",
    "DecisionUsage",
    "DecisionsClient",
    "ImagePart",
    "InputPart",
    "JsonPart",
    "Message",
    "PredicateAnswer",
    "PredicateQuestion",
    "QuestionInstructions",
    "QuestionPart",
    "RefusalAnswer",
    "ScoreAnswer",
    "ScoreLevel",
    "ScoreProbability",
    "ScoreQuestion",
    "TextPart",
]
