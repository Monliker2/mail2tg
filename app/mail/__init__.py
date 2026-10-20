"""Mail package: message formatting, attachment handling, .eml export."""
from app.mail.format import (
    FormattedMessage,
    format_email,
    split_into_chunks,
)

__all__ = ["FormattedMessage", "format_email", "split_into_chunks"]
