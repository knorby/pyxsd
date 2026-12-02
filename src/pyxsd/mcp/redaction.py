"""Fixed diagnostic redaction shared by XSLT messages, reports and diffs.

This is a bounded pattern policy for recognisable host paths and credential
assignments. It is not arbitrary secret detection: text without a known path
or credential shape is preserved.
"""

import re

from pydantic import JsonValue

_FILE_URI = re.compile(r"(?i)file:[^\s\"'<>;,)\]}]+")
_PATH = re.compile(
    r"(?:"
    r"(?<![\w/])"
    r"/(?:Users|home|private|tmp|var|etc|opt|srv|root|mnt|Volumes|Applications|usr)"
    r"/[^\s\"'<>;,)\]}]+"
    r"|(?<!\w)[A-Za-z]:[/\\](?![\\/])[^\s\"'<>;,)\]}]*"
    r"|\\\\[^\s\"'<>;,)\]}]+"
    r")"
)
_AUTHORIZATION = re.compile(r"(?i)\b(authorization)\b(\s*[:=]\s*)[^\n]*")
_CREDENTIAL = re.compile(
    r"(?i)\b("
    r"access[_-]?token|api[_-]?key|client[_-]?secret|refresh[_-]?token|"
    r"password|passwd|secret|credential"
    r")\b(\s*[:=]\s*)"
    r"(?:(?:Bearer|Basic|Digest|Negotiate|Token|Bot)\s+[^\s,;]+|\"[^\"]*\"|'[^']*'|[^\s,;]+)"
)


def redact_xslt_diagnostic(text: str) -> str:
    """Redact recognisable host paths and credential values in one string."""
    redacted = _FILE_URI.sub("[redacted]", text)
    redacted = _PATH.sub("[redacted]", redacted)
    redacted = _AUTHORIZATION.sub(
        lambda match: f"{match.group(1)}{match.group(2)}[redacted]", redacted
    )
    return _CREDENTIAL.sub(lambda match: f"{match.group(1)}{match.group(2)}[redacted]", redacted)


def redact_xslt_json(value: JsonValue) -> JsonValue:
    """Recursively redact string values while preserving report structure."""
    if isinstance(value, str):
        return redact_xslt_diagnostic(value)
    if isinstance(value, list):
        return [redact_xslt_json(item) for item in value]
    if isinstance(value, dict):
        return {key: redact_xslt_json(item) for key, item in value.items()}
    return value
