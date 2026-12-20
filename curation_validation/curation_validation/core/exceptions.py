from typing import Optional


class RecordValidationError(Exception):
    pass


class DataLoadError(RecordValidationError):
    pass


class ConfigurationError(RecordValidationError):
    pass


class DecisionsAPIError(RecordValidationError):
    def __init__(
        self,
        message: str,
        status_code: Optional[int] = None,
        error_type: Optional[str] = None,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.error_type = error_type


class GitHubAPIError(RecordValidationError):
    def __init__(self, message: str, status_code: Optional[int] = None):
        super().__init__(message)
        self.status_code = status_code
