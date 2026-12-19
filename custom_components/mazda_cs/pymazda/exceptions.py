class MazdaConfigException(Exception):  # noqa: D100
    """Raised when Mazda API client is configured incorrectly."""

    def __init__(self, status):
        """Initialize exception."""
        super().__init__(status)
        self.status = status


class MazdaTokenExpiredException(Exception):
    """Raised when server reports that the access token has expired."""

    def __init__(self, status):
        """Initialize exception."""
        super().__init__(status)
        self.status = status


class MazdaAPIEncryptionException(Exception):
    """Raised when server reports that the request is not encrypted properly."""

    def __init__(self, status):
        """Initialize exception."""
        super().__init__(status)
        self.status = status


class MazdaException(Exception):
    """Raised when an unknown error occurs during API interaction."""

    def __init__(self, status):
        """Initialize exception."""
        super().__init__(status)
        self.status = status


class MazdaRateLimitException(MazdaException):
    """Raised when the Mazda API responds with HTTP 429 (rate limited)."""


class MazdaConnectionException(MazdaException):
    """Raised when a request to the Mazda API times out or cannot connect.

    Wraps aiohttp's ClientError family and TimeoutError so callers that handle
    MazdaException (entity platforms, coordinator) see one transient error type.
    """


class MazdaRequestInProgressException(MazdaException):
    """Raised when a remote command is rejected because another is still running.

    Mazda answers MSG400101 while it waits for the vehicle to respond to an
    earlier command. A MazdaException so entity platforms surface it as a
    HomeAssistantError.
    """


class MazdaInvalidInputException(MazdaException):
    """Raised when Mazda answers 400C04 ("Please check the input and try again").

    A general input error, but seen live (MNAO, 2026-12-19) on every
    getVehicleStatus once the vehicle's Connected Services trial had ended. The
    coordinator then checks whether the vehicle is still active. A MazdaException
    so every other caller handles it as before.
    """


class MazdaSessionExpiredException(Exception):
    """Raised when server reports a session conflict (600100 — multi-device login).

    The correct response is to clear the stale session ID and re-attach.
    """

    def __init__(self, status):
        """Initialize exception."""
        super().__init__(status)
        self.status = status


class MazdaTermsNotAcceptedException(Exception):
    """Raised when the Mazda terms of service have not been accepted in the app."""

    def __init__(self, status):
        """Initialize exception."""
        super().__init__(status)
        self.status = status
