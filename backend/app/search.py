from __future__ import annotations

import difflib
import re
from datetime import datetime, timezone
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .models import LoyaltyCard

_CYR_TO_LAT = {
    "а": "a",
    "б": "b",
    "в": "v",
    "г": "g",
    "д": "d",
    "е": "e",
    "ё": "e",
    "ж": "zh",
    "з": "z",
    "и": "i",
    "й": "y",
    "к": "k",
    "л": "l",
    "м": "m",
    "н": "n",
    "о": "o",
    "п": "p",
    "р": "r",
    "с": "s",
    "т": "t",
    "у": "u",
    "ф": "f",
    "х": "h",
    "ц": "ts",
    "ч": "ch",
    "ш": "sh",
    "щ": "sch",
    "ъ": "",
    "ы": "y",
    "ь": "",
    "э": "e",
    "ю": "yu",
    "я": "ya",
}

_FILLER_WORDS = {
    "покажи",
    "открой",
    "найди",
    "карта",
    "карту",
    "карточка",
    "карточку",
    "лояльности",
    "show",
    "open",
    "find",
    "card",
    "loyalty",
    "please",
    "my",
    "the",
    "мою",
    "моя",
}

_NON_ALNUM_RE = re.compile(r"[^\w\s]+", re.UNICODE)
_MULTI_SPACE_RE = re.compile(r"\s+")


def transliterate_ru_to_lat(value: str) -> str:
    return "".join(_CYR_TO_LAT.get(ch, ch) for ch in value.lower())


def normalize_query(value: str) -> str:
    cleaned = _NON_ALNUM_RE.sub(" ", (value or "").lower())
    cleaned = _MULTI_SPACE_RE.sub(" ", cleaned).strip()
    if not cleaned:
        return ""
    words = [w for w in cleaned.split(" ") if w and w not in _FILLER_WORDS]
    return " ".join(words) if words else cleaned


def _dt_timestamp(dt: datetime | None) -> float:
    if dt is None:
        return 0.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def sort_cards_for_device(cards: list["LoyaltyCard"], sort_mode: str = "auto") -> list["LoyaltyCard"]:
    # Unified sorting rule (no manual/auto toggle):
    # 1) Manual ordering (manual_rank set by drag-and-drop) ALWAYS has priority.
    # 2) Cards without manual_rank sort by auto-favorites (use_count DESC, last_used_at DESC, sort_order ASC).
    return sorted(
        cards,
        key=lambda c: (
            0 if c.manual_rank is not None else 1,
            c.manual_rank if c.manual_rank is not None else 0,
            -(c.use_count or 0),
            -_dt_timestamp(c.last_used_at),
            c.sort_order or 0,
            c.id or 0,
        ),
    )


def _score_pair(query_norm: str, label_norm: str) -> tuple[float, str]:
    if not query_norm or not label_norm:
        return 0.0, "none"

    if label_norm == query_norm:
        return 1.0, "exact"

    if label_norm.startswith(query_norm):
        coverage = len(query_norm) / max(len(label_norm), 1)
        return round(0.90 + 0.08 * coverage, 4), "prefix"

    words = label_norm.split(" ")
    if any(w.startswith(query_norm) for w in words):
        return 0.82, "word_prefix"

    if query_norm in label_norm:
        return 0.72, "substring"

    ratio = difflib.SequenceMatcher(None, query_norm, label_norm).ratio()
    if words:
        best_word = max(difflib.SequenceMatcher(None, query_norm, w).ratio() for w in words)
        ratio = max(ratio, best_word)

    if ratio >= 0.55:
        return round(0.45 + 0.25 * ratio, 4), "fuzzy"

    return 0.0, "none"


def rank_card_matches(
    query: str,
    cards: list["LoyaltyCard"],
) -> list[tuple["LoyaltyCard", float, str]]:
    """Rank cards by exact, prefix, word-prefix, substring, and transliterated fuzzy match."""
    q_norm = normalize_query(query)
    if not q_norm:
        return []
    q_lat = transliterate_ru_to_lat(q_norm)

    scored: list[tuple["LoyaltyCard", float, str]] = []
    for card in cards:
        l_norm = _MULTI_SPACE_RE.sub(" ", _NON_ALNUM_RE.sub(" ", (card.label or "").lower())).strip()
        l_lat = transliterate_ru_to_lat(l_norm)

        best_score, best_type = _score_pair(q_norm, l_norm)
        for q_cand, l_cand in ((q_lat, l_lat), (q_lat, l_norm), (q_norm, l_lat)):
            s, t = _score_pair(q_cand, l_cand)
            if s > best_score:
                best_score, best_type = s, t

        if best_score > 0:
            scored.append((card, best_score, best_type))

    scored.sort(
        key=lambda item: (
            -item[1],
            -(item[0].use_count or 0),
            -_dt_timestamp(item[0].last_used_at),
            item[0].sort_order or 0,
        )
    )
    return scored
