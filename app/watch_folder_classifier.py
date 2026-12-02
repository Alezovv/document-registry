from __future__ import annotations

from collections.abc import Iterable
from dataclasses import asdict, dataclass
import re

DEFAULT_OUTGOING_PREFIXES: tuple[str, ...] = ("гуз кбсм",)
DEFAULT_INCOMING_MARKERS: tuple[str, ...] = (
    "письмо запрос",
    "письмо жалоба",
    "запрос",
    "заявление",
    "жалоба",
    "обращение",
)

_NORM_SEPARATORS_RE = re.compile(r"[_—–\-]+")
_MULTI_SPACE_RE = re.compile(r"\s+")
_OUTGOING_ORG_PREFIX_RE = re.compile(
    r"^(?:ГУЗ|ГБУЗ)\s+КБСМП?\s*(?:№|N|#)?\s*\d+\s*[-–—\s]*",
    flags=re.IGNORECASE,
)
_OUTGOING_PAIR_RE = re.compile(
    r"(?:"
    r"(?:№|N|#)\s*(?P<num1>[0-9A-Za-zА-Яа-яЁё/-]+)\s+от\s+(?P<date1>\d{2}\.\d{2}\.\d{4})\s*(?:г\.?)?(?!\s*(?:,|[-–—])?\s*(?:№|N|#))"
    r"|"
    r"\bот\s+(?P<date2>\d{2}\.\d{2}\.\d{4})\s*(?:г\.?)?\s*(?:,|[-–—])?\s*(?:№|N|#)\s*(?P<num2>[0-9A-Za-zА-Яа-яЁё/-]+)"
    r")",
    flags=re.IGNORECASE,
)
_OUTGOING_DATE_RE = re.compile(
    r"\bот\s+(\d{2}\.\d{2}\.\d{4})\s*(?:г\.?)?(.*)$",
    flags=re.IGNORECASE,
)
_REPLY_REF_PREFIX_RE = re.compile(
    r"^(?:на\s+(?:вх\.?\s*)?|к\s+ответу\s+на\s+)(?:№|N|#)\s*[0-9A-Za-zА-Яа-яЁё/-]+"
    r"(?:\s+от\s+\d{2}\.\d{2}\.\d{4}\s*(?:г\.?)?)?\s*[-–—]\s*(.+)$",
    flags=re.IGNORECASE,
)
_CYRILLIC_WORD_RE = re.compile(r"[А-Яа-яЁё]{3,}")
_SEARCH_STOPWORDS = frozenset(
    {
        "гуз",
        "кбсм",
        "кбсмп",
        "гбуз",
        "ответ",
        "письмо",
        "запрос",
        "жалоба",
        "заявление",
        "обращение",
        "скан",
        "документ",
        "копия",
        "исх",
        "вх",
        "от",
        "на",
        "по",
        "для",
    }
)


@dataclass(frozen=True, slots=True)
class OutgoingMetadata:
    """Metadata parsed directly from an outgoing PDF filename (zero OCR)."""

    number: str = ""
    date: str = ""
    recipient: str = ""

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class WatchClassification:
    """Pre-OCR filename classification outcome."""

    category: str  # "outgoing" | "incoming" | "ambiguous"
    normalized_name: str
    matched_rule: str = ""
    outgoing_meta: OutgoingMetadata | None = None


def strip_pdf_suffix(filename: str) -> str:
    """Remove only trailing '.pdf' extension without touching dots inside dates."""
    raw = str(filename or "").strip()
    if raw.lower().endswith(".pdf"):
        return raw[:-4]
    return raw


def normalize_watch_name(filename: str) -> str:
    """Normalize filename (without .pdf) for deterministic prefix/marker matching."""
    base = strip_pdf_suffix(filename).lower().replace("ё", "е")
    base = _NORM_SEPARATORS_RE.sub(" ", base)
    return _MULTI_SPACE_RE.sub(" ", base).strip()


def normalize_rule_list(
    raw_items: Iterable[str] | None,
    defaults: tuple[str, ...],
    *,
    use_defaults_when_none: bool = True,
) -> list[str]:
    """Normalize custom prefixes/markers; return defaults if raw_items is None."""
    if raw_items is None:
        items = list(defaults) if use_defaults_when_none else []
    else:
        items = list(raw_items)
    result: list[str] = []
    seen: set[str] = set()
    for raw in items:
        norm = normalize_watch_name(str(raw or ""))
        if not norm or norm in seen:
            continue
        seen.add(norm)
        result.append(norm)
    return result


def _clean_outgoing_recipient(raw_tail: str) -> str:
    tail = str(raw_tail or "").strip(" \t-–—")
    if not tail:
        return ""
    ref_match = _REPLY_REF_PREFIX_RE.match(tail)
    if ref_match:
        tail = str(ref_match.group(1) or "").strip(" \t-–—")
    return tail


def parse_outgoing_filename(filename: str) -> OutgoingMetadata:
    """Extract outgoing number, date and recipient strictly from the filename."""
    base = strip_pdf_suffix(filename).strip()
    if not base:
        return OutgoingMetadata()

    stripped_base = _OUTGOING_ORG_PREFIX_RE.sub("", base, count=1).strip() or base
    match = _OUTGOING_PAIR_RE.search(stripped_base)
    if match is None and stripped_base != base:
        match = _OUTGOING_PAIR_RE.search(base)
        search_target = base
    else:
        search_target = stripped_base
    if match:
        number = str(match.group("num1") or match.group("num2") or "").strip()
        date_str = str(match.group("date1") or match.group("date2") or "").strip()
        recipient = _clean_outgoing_recipient(search_target[match.end() :])
        return OutgoingMetadata(number=number, date=date_str, recipient=recipient)

    date_match = _OUTGOING_DATE_RE.search(base)
    if date_match:
        date_str = str(date_match.group(1) or "").strip()
        recipient = _clean_outgoing_recipient(date_match.group(2) or "")
        return OutgoingMetadata(number="", date=date_str, recipient=recipient)

    dash_parts = re.split(r"\s+[-–—]\s+", base)
    if len(dash_parts) >= 2:
        tail = dash_parts[-1].strip(" \t-–—")
        if tail:
            return OutgoingMetadata(recipient=tail)

    return OutgoingMetadata()


def extract_related_search_queries(
    filename: str,
    outgoing_meta: OutgoingMetadata | None = None,
) -> list[str]:
    """Return candidate search strings (recipient, surname tokens) for matching open requests."""
    meta = outgoing_meta or parse_outgoing_filename(filename)
    candidates: list[str] = []
    seen: set[str] = set()

    def _add(val: str) -> None:
        cleaned = str(val or "").strip(" \t.,-–—№#")
        if len(cleaned) < 2:
            return
        key = cleaned.lower().replace("ё", "е")
        if key in _SEARCH_STOPWORDS or key in seen:
            return
        seen.add(key)
        candidates.append(cleaned)

    base = strip_pdf_suffix(filename)
    # Prefer surname-like words before/outside institutional boilerplate, plus recipient
    for word in _CYRILLIC_WORD_RE.findall(base):
        low = word.lower().replace("ё", "е")
        if low in _SEARCH_STOPWORDS:
            continue
        if meta.recipient and low == meta.recipient.lower().replace("ё", "е"):
            continue
        _add(word)

    if meta.recipient:
        _add(meta.recipient)
        for token in _CYRILLIC_WORD_RE.findall(meta.recipient):
            _add(token)

    return candidates


def classify_watch_filename(
    filename: str,
    *,
    outgoing_prefixes: Iterable[str] | None = None,
    incoming_markers: Iterable[str] | None = None,
) -> WatchClassification:
    """Classify a watch-folder PDF by filename before running any OCR.

    Priority:
      1. Outgoing prefixes (default: starts with ``гуз кбсм``) -> ``outgoing``.
      2. Incoming markers (default: substring match) -> ``incoming``.
      3. Otherwise -> ``ambiguous`` (``needs_review``).
    """
    norm = normalize_watch_name(filename)
    out_rules = normalize_rule_list(outgoing_prefixes, DEFAULT_OUTGOING_PREFIXES)
    in_rules = normalize_rule_list(incoming_markers, DEFAULT_INCOMING_MARKERS)

    for prefix in out_rules:
        if norm.startswith(prefix):
            return WatchClassification(
                category="outgoing",
                normalized_name=norm,
                matched_rule=prefix,
                outgoing_meta=parse_outgoing_filename(filename),
            )

    for marker in in_rules:
        if marker in norm:
            return WatchClassification(
                category="incoming",
                normalized_name=norm,
                matched_rule=marker,
                outgoing_meta=None,
            )

    return WatchClassification(
        category="ambiguous",
        normalized_name=norm,
        matched_rule="",
        outgoing_meta=None,
    )
