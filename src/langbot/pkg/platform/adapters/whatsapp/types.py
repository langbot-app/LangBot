"""Constants and documented limits for the WhatsApp Business Cloud API adapter."""

from __future__ import annotations

import typing

ADAPTER_NAME = 'whatsapp-omni'

# Meta deprecates Graph API versions over time, so the version stays configurable.
DEFAULT_GRAPH_API_VERSION = 'v27.0'
GRAPH_API_BASE_URL = 'https://graph.facebook.com'

# Meta sends webhook payloads of up to 3 MB; anything larger is not a real delivery.
MAX_WEBHOOK_BODY_BYTES = 4 * 1024 * 1024

# Inbound work runs in background tasks so the webhook answers inside Meta's 5-second budget.
MAX_INBOUND_TASKS = 100

# Meta retries any non-200 answer with decreasing frequency for up to 7 days, so an
# idempotency key has to outlive the first few minutes of that schedule.
DEDUPE_TTL_SECONDS = 24 * 60 * 60
DEDUPE_MAX_ENTRIES = 8192

# Text and caption limits.
MAX_TEXT_LENGTH = 4096
MAX_CAPTION_LENGTH = 1024
# Meta documents no filename limit; keep a defensive cap so a hostile name cannot grow a payload.
MAX_FILENAME_LENGTH = 240

# Interactive reply buttons.
MAX_REPLY_BUTTONS = 3
MAX_REPLY_BUTTON_ID_LENGTH = 256
MAX_REPLY_BUTTON_TITLE_LENGTH = 20

# Interactive lists.
MAX_LIST_SECTIONS = 10
MAX_LIST_ROWS = 10
MAX_LIST_ROW_ID_LENGTH = 200
MAX_LIST_ROW_TITLE_LENGTH = 24
MAX_LIST_ROW_DESCRIPTION_LENGTH = 72
MAX_LIST_SECTION_TITLE_LENGTH = 24
MAX_LIST_BUTTON_LABEL_LENGTH = 20

# Interactive message chrome.
MAX_INTERACTIVE_HEADER_LENGTH = 60
MAX_INTERACTIVE_BODY_LENGTH = 1024
MAX_INTERACTIVE_FOOTER_LENGTH = 60

# Per-type media ceilings documented by Meta, in bytes.
MEDIA_SIZE_LIMITS: dict[str, int] = {
    'image': 5 * 1024 * 1024,
    'audio': 16 * 1024 * 1024,
    'video': 16 * 1024 * 1024,
    'document': 100 * 1024 * 1024,
    'sticker': 500 * 1024,
}

# How much inbound media is inlined as base64 before it is deferred to ``open_file_stream``.
# 10 MiB keeps the encoded event inside the 16 MiB plugin-runtime transport budget and matches
# the 10 MiB attachment cap the Runner reads back.
DEFAULT_MAX_MEDIA_BYTES = 10 * 1024 * 1024

# The customer service window opens with every user message and lasts 24 hours.
CUSTOMER_SERVICE_WINDOW_SECONDS = 24 * 60 * 60

# Graph API error code for a non-template message sent outside the customer service window.
REENGAGEMENT_ERROR_CODE = 131047

# Graph API error codes for a template whose body parameters do not match its definition.
TEMPLATE_PARAMETER_ERROR_CODES = frozenset({132000, 131009})

# Delivery status progression. A late webhook must never move a message backwards,
# and a terminal failure must not be overwritten by a late success.
STATUS_ORDER: dict[str, int] = {
    'sent': 1,
    'delivered': 2,
    'read': 3,
    'played': 3,
    'failed': 4,
}


# Business-scoped user IDs (BSUID) replace the phone number for users who adopted a username.
def is_bsuid(value: typing.Any) -> bool:
    """Whether a target id is a Meta business-scoped user id.

    Meta formats a BSUID as ``<ISO 3166 alpha-2 country code>.<up to 128 alphanumerics>``,
    and a parent BSUID inserts ``ENT`` after the country code. A phone number is all
    digits, so the two-letter prefix is what tells them apart.
    """
    text = str(value or '')
    return len(text) > 3 and text[:2].isalpha() and text[:2].isupper() and text[2] == '.'
