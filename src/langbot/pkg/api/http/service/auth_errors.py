from sqlalchemy.exc import InterfaceError, OperationalError, TimeoutError


def is_transient_database_error(error: Exception) -> bool:
    """Identify database failures treated as retryable during authentication."""
    return isinstance(error, (OperationalError, InterfaceError, TimeoutError))
