class PlanError(Exception):
    def __init__(self, code, message, status, *, retry_after=None):
        super().__init__(message)
        self.code = code
        self.status = status
        self.retry_after = retry_after


class CoverageError(PlanError):
    def __init__(self, message="No sequence of matched stations covers every leg within 500 miles."):
        super().__init__("insufficient_coverage", message, 422)
