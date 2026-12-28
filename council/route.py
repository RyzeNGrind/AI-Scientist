"""Lane selection for council requests: pattern matching, not a guarantee."""

import ipaddress
import re
from dataclasses import dataclass, field

LANES = ("private", "public")
REQUESTS = (None, "auto", "private", "public")

# Secret detectors always force the private lane, even when "public" is requested.
SECRET_DETECTORS = {
    "private_key": re.compile(
        r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----|AGE-SECRET-KEY-1[0-9A-Z]+"
    ),
    "op_reference": re.compile(r"\bop://\S+"),
    "api_token": re.compile(
        r"\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
        r"|xox[abprs]-[A-Za-z0-9-]{10,}|glpat-[A-Za-z0-9_-]{20,})"
    ),
    "aws_access_key": re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    "bearer_token": re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{20,}"),
    "url_credentials": re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://[^\s/:@]+:[^\s/@]+@"),
    "secret_assignment": re.compile(
        r"(?i)(?:password|passwd|api[_-]?key|access[_-]?key|token|secret)"
        r"(?:[_-]?key)?['\"]?\s*[:=]\s*['\"]?[^\s'\"]+"
    ),
}

# Internal detectors force the private lane only when the lane is automatic.
TAILNET_NET = ipaddress.ip_network("100.64.0.0/10")
RFC1918_NETS = tuple(
    ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)
INTERNAL_DETECTORS = {  # IPv4 ranges are checked by _ip_hits
    "ts_net_host": re.compile(r"(?i)\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.ts\.net\b"),
    "local_host": re.compile(r"(?i)\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:local|lan)\b"),
    "email_address": re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
}
IPV4_CANDIDATE = re.compile(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b")


@dataclass(frozen=True)
class Decision:
    lane: str
    reasons: list[str] = field(default_factory=list)


def _ip_hits(text: str) -> set[str]:
    hits = set()
    for candidate in IPV4_CANDIDATE.findall(text):
        try:
            ip = ipaddress.IPv4Address(candidate)
        except ValueError:
            continue
        if ip in TAILNET_NET:
            hits.add("ipv4_tailnet")
        elif any(ip in net for net in RFC1918_NETS):
            hits.add("ipv4_private")
    return hits


def _names(text: str, detectors: dict) -> set[str]:
    return {name for name, pattern in detectors.items() if pattern.search(text)}


def choose_lane(text: str, requested: str | None, default: str = "public") -> Decision:
    """Pick the private or public lane for ``text``.

    Reasons are detector names only; matched text is never returned.
    """
    if requested not in REQUESTS:
        raise ValueError("requested lane must be None, 'auto', 'private' or 'public'")
    if default not in LANES:
        raise ValueError("default lane must be 'private' or 'public'")

    secrets = sorted(_names(text, SECRET_DETECTORS))
    if secrets:
        return Decision("private", secrets)
    if requested == "private":
        return Decision("private", ["explicit_private"])
    if requested == "public":
        return Decision("public", [])

    internal = sorted(_ip_hits(text) | _names(text, INTERNAL_DETECTORS))
    if internal and requested in (None, "auto"):
        return Decision("private", internal)
    return Decision(default, [])
