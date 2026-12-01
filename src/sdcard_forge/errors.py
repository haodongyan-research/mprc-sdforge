class SdForgeError(Exception):
    """An expected, user-facing failure."""


class SafetyError(SdForgeError):
    """A condition that would make destructive device access unsafe."""


class VerificationError(SdForgeError):
    """Data written to a device does not match its expected source."""


class PlatformError(SdForgeError):
    """The current platform cannot perform a requested operation."""

