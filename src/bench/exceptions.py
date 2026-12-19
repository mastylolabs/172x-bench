"""Safe domain errors shared by command and service boundaries."""


class BenchError(Exception):
    """A bounded error whose public message contains no private source text."""

    exit_code = 2

    def __init__(self, code: str, object_id: str = "", remedy: str = "Correct input and retry."):
        self.code = code
        self.object_id = object_id
        self.remedy = remedy
        super().__init__(code)


class ConflictError(BenchError):
    exit_code = 5


class StorageError(BenchError):
    exit_code = 6


class IncompleteError(BenchError):
    exit_code = 4
