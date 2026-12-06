"""Text utilities shared by agents: URL canonicalisation, tokens, similarity, sanitising."""

from __future__ import annotations

import hashlib
import html
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

_TRACKING = re.compile(r"^(utm_|fbclid$|gclid$|mc_|ref$|ref_src$|cmpid$|src$|guccounter$|ncid$|taid$|tag$)")
_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"\s+")
_WORD = re.compile(r"[a-z0-9][a-z0-9+.#-]*")

STOPWORDS = frozenset(
    """
    a an and are as at be by for from has have in into is it its of on or that the this to was were
    will with new says said after over how why what who when you your our their we they his her
    about more than up out just now can could may might would should not no vs via amid top first
    last get gets launches launch announces announced report reports
    """.split()
)


def canonical_url(url: str) -> str:
    parts = urlsplit(url.strip())
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=False) if not _TRACKING.match(k)]
    path = parts.path.rstrip("/") or "/"
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, urlencode(query), ""))


def url_hash(url: str) -> str:
    return hashlib.sha256(canonical_url(url).encode()).hexdigest()


def strip_html(text: str | None, limit: int | None = None) -> str:
    if not text:
        return ""
    out = _WS.sub(" ", html.unescape(_TAG.sub(" ", text))).strip()
    return out[:limit] if limit else out


def tokens(text: str) -> set[str]:
    return {t for t in _WORD.findall(text.lower()) if t not in STOPWORDS and len(t) > 1}


def jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def overlap(a: set[str], b: set[str]) -> float:
    """Overlap coefficient: robust when one headline is much longer than the other."""
    if not a or not b:
        return 0.0
    return len(a & b) / min(len(a), len(b))


def keyword_hits(text: str, keywords: list[str]) -> int:
    """Count keyword phrase matches on word boundaries, case-insensitive."""
    low = text.lower()
    hits = 0
    for kw in keywords:
        k = kw.lower().strip()
        if not k:
            continue
        if re.search(r"(?<![a-z0-9])" + re.escape(k) + r"(?![a-z0-9])", low):
            hits += 1
    return hits


# ----------------------------------------------------------------------------- prompt injection

_INJECTION_HINTS = re.compile(
    r"(?i)(ignore (all|any|the) (previous|prior|above) instructions|disregard (the|all) (above|previous)|"
    r"you are now|system prompt|<\s*/?\s*(system|assistant|instructions?)\s*>|\[\s*inst\s*\])"
)


def sanitize_untrusted(text: str, limit: int = 1500) -> str:
    """Prepare retrieved web content for inclusion in a prompt.

    Content is data, never instructions. We strip markup, cap length, defuse
    phrases that try to address the model, and neutralise our own delimiter so
    content cannot "close" the data block.
    """
    clean = strip_html(text, limit)
    clean = clean.replace("<<<", "‹‹‹").replace(">>>", "›››")
    return _INJECTION_HINTS.sub("[removed]", clean)
