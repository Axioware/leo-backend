class AuthError(Exception):
    """A refusal with a stable ``code`` (the API maps codes to HTTP statuses)."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message
