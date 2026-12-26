"""Hides secrets in text that came from n8n, Coolify or an app, and limits its length."""

import re

HIDDEN = "[hidden]"

# Log text is untrusted, so a crafted line must not make these slow: no unlimited [\w-]* around a name.
_SECRETS = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S), HIDDEN),
    (re.compile(r"((?:set-)?cookie[\"']?\s*:\s*)[^\r\n]+", re.I), rf"\1{HIDDEN}"),
    (re.compile(r"(authorization[\"']?\s*[:=]\s*[\"']?)(?:(?:bearer|basic|token)\s+)?[^\s\"',;}]+", re.I),
     rf"\1{HIDDEN}"),
    (re.compile(r"\b(bearer\s+)[^\s\"',;}]+", re.I), rf"\1{HIDDEN}"),
    (re.compile(r"((?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key)[\w-]{0,40}"
                r"[\"']?\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;&}]+)", re.I), rf"\1{HIDDEN}"),
    (re.compile(r"(://)[^\s/?#]+@"), rf"\1{HIDDEN}@"),
    # Keys with a known shape: JWT (n8n), "12|..." (Coolify), GitHub and "sk-" keys.
    (re.compile(r"(?<![\w-])eyJ[\w-]+\.[\w-]+\.[\w-]+|\b\d+\|[A-Za-z0-9]{40,}|\bgh[opsu]_\w{30,}|\bsk-[\w-]{20,}"), HIDDEN),
]


def clean(text: str, limit: int = 2000) -> str:
    text = text[: limit * 10]
    for pattern, replacement in _SECRETS:
        text = pattern.sub(replacement, text)
    return text if len(text) <= limit else text[: limit - 1] + "…"
