"""Dependency-free transport error shared by the runner and FMP client."""


class FMPTransportError(RuntimeError):
    """Sanitized transport failure; never includes a URL, key, or response body."""

    def __init__(self, reason, status=None):
        self.reason, self.status = reason, status
        # A numeric status is safe diagnostic context; never log response bodies
        # or URLs (which can contain the API key).
        status_text = f" (HTTP {status})" if type(status) is int and 100 <= status <= 599 else ""
        super().__init__(reason + status_text)
