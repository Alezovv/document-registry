from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import threading
from functools import wraps
from collections import Counter
from dataclasses import replace
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from app.models import Request

logger = logging.getLogger(__name__)

LEARNABLE_FIELDS = (
    "from_department",
    "from_position",
    "from_person",
    "to_person",
)


def _synchronized(method):
    """Serialize public access to the mutable parser-correction rule set."""
    @wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return wrapper


def _key(value: str) -> str:
    value = (value or "").strip().lower().replace("ё", "е")
    value = re.sub(r"(?<=[а-я])0(?=[а-я])", "о", value)
    value = re.sub(r"[^а-яa-z0-9]+", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def _digits(value: str) -> tuple[str, ...]:
    return tuple(
        re.findall(
            r"(?<![А-ЯЁа-яёA-Za-z0-9])(\d+)(?![А-ЯЁа-яёA-Za-z0-9])",
            value or "",
        )
    )


def _field_context(field: str, context: dict[str, Any] | None) -> dict[str, str]:
    """Extract small, stable parser context without persisting document text."""
    context = context or {}
    output: dict[str, str] = {}
    document_type = str(context.get("document_type", "") or "").strip()
    if document_type:
        output["document_type"] = document_type

    field_sources = context.get("field_sources")
    if isinstance(field_sources, dict):
        source = str(field_sources.get(field, "") or "").strip()
        if source:
            output["source"] = source

    field_regions = context.get("field_regions")
    if isinstance(field_regions, dict):
        regions = field_regions.get(field)
        if isinstance(regions, list):
            for region in regions:
                if isinstance(region, dict):
                    zone = str(region.get("parser_zone", "") or "").strip()
                    if zone:
                        output["zone"] = zone
                        break

    return output


def _context_key(context: dict[str, str]) -> str:
    return "|".join(f"{key}={context[key]}" for key in sorted(context) if context.get(key))


class ParserCorrectionMemory:
    """Portable memory of user-confirmed parser corrections.

    v2 keeps the safe source->target rules from earlier versions and adds a
    compact context fingerprint (document type / page zone / extractor source).
    Raw OCR text is never stored. Exact corrections still work after one user
    confirmation; fuzzy reuse remains conservative and requires repeated
    confirmation, with context used only as a ranking signal.
    """

    VERSION = 2
    MAX_RULES_PER_FIELD = 400
    MAX_CONTEXTS_PER_RULE = 12

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._cached_key: str | None = None
        self._cached_canonicals: dict[str, tuple[Counter[str], dict[str, str], list[str]]] = {}
        self._data = self._load()
        self._invalidate_caches()

    @_synchronized
    def _invalidate_caches(self) -> None:
        self._cached_key = None
        self._cached_canonicals.clear()

    @classmethod
    def for_data_dir(cls, data_dir: str | Path) -> "ParserCorrectionMemory":
        return cls(Path(data_dir) / "parser_corrections.json")

    def _empty(self) -> dict:
        return {
            "version": self.VERSION,
            "fields": {field: {"rules": []} for field in LEARNABLE_FIELDS},
        }

    @staticmethod
    def _parse_positive_int(raw: object) -> int:
        if isinstance(raw, bool):
            raise ValueError(f"Boolean is not a valid positive integer: {raw!r}")
        if isinstance(raw, float):
            if raw != raw or raw in (float("inf"), float("-inf")):
                raise ValueError(f"Non-finite float is not valid: {raw!r}")
        value = int(raw)
        if value <= 0:
            raise ValueError(f"Expected positive integer, got {value!r}")
        return value

    def _normalize_rule(self, rule: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(rule, dict):
            raise TypeError("Rule entry must be a dict")
        raw_source = rule.get("source", "")
        raw_source_key = rule.get("source_key", "")
        raw_target = rule.get("target", "")
        if not isinstance(raw_source, str) or (
            raw_source_key is not None and not isinstance(raw_source_key, str)
        ) or not isinstance(raw_target, str):
            raise TypeError("Rule string fields must be strings")

        count = self._parse_positive_int(rule["count"]) if "count" in rule else 1
        source_key = (raw_source_key or "").strip() or _key(raw_source)
        target = raw_target.strip()
        if not target or not (raw_source.strip() or source_key):
            raise ValueError("Rule must have non-empty source/source_key and target")

        normalized = {
            "source": raw_source,
            "source_key": source_key,
            "target": raw_target,
            "count": count,
            "contexts": [],
        }
        contexts = rule.get("contexts", [])
        if isinstance(contexts, list):
            for item in contexts:
                if not isinstance(item, dict):
                    continue
                key = str(item.get("key", "") or "").strip()
                if not key:
                    continue
                try:
                    ctx_count = self._parse_positive_int(item["count"]) if "count" in item else 1
                except (ValueError, TypeError, OverflowError) as error:
                    logger.warning("Пропущен повреждённый контекст правила parser: %s", error)
                    continue
                normalized["contexts"].append({
                    "key": key,
                    "count": ctx_count,
                    "document_type": str(item.get("document_type", "") or ""),
                    "zone": str(item.get("zone", "") or ""),
                    "source": str(item.get("source", "") or ""),
                })
        return normalized

    def _load(self) -> dict:
        if not self.path.is_file():
            return self._empty()
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
            logger.warning("Не удалось прочитать память исправлений parser: %s", error)
            return self._empty()
        if not isinstance(loaded, dict):
            logger.warning("Память исправлений parser имеет неверный корневой тип: %s", type(loaded).__name__)
            return self._empty()

        raw_version = loaded.get("version", 0)
        try:
            if isinstance(raw_version, bool):
                raise ValueError("boolean version")
            version = int(raw_version)
        except (ValueError, TypeError, OverflowError) as error:
            logger.warning("Некорректная версия памяти исправлений parser (%r): %s", raw_version, error)
            return self._empty()
        if version not in {1, self.VERSION}:
            return self._empty()

        migrated = self._empty()
        old_fields = loaded.get("fields", {})
        if isinstance(old_fields, dict):
            for field in LEARNABLE_FIELDS:
                field_data = old_fields.get(field, {})
                rules = field_data.get("rules", []) if isinstance(field_data, dict) else []
                if isinstance(rules, list):
                    valid_rules: list[dict[str, Any]] = []
                    for rule in rules:
                        try:
                            valid_rules.append(self._normalize_rule(rule))
                        except (ValueError, TypeError, OverflowError, AttributeError) as error:
                            logger.warning(
                                "Пропущено повреждённое правило памяти исправлений (%s): %s",
                                field,
                                error,
                            )
                    migrated["fields"][field]["rules"] = valid_rules
        if version == 1:
            logger.info("Память исправлений parser v1 загружена в совместимом формате v2")
        return migrated

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self._data, ensure_ascii=False, indent=2)
        fd, tmp_name = tempfile.mkstemp(
            prefix="parser_corrections_",
            suffix=".tmp",
            dir=self.path.parent,
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, self.path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def _rules(self, field: str) -> list[dict]:
        if field not in LEARNABLE_FIELDS:
            return []
        return self._data["fields"][field]["rules"]

    def _record_context(self, rule: dict[str, Any], field: str, context: dict[str, Any] | None) -> None:
        compact = _field_context(field, context)
        key = _context_key(compact)
        if not key:
            return
        contexts = rule.setdefault("contexts", [])
        for item in contexts:
            if str(item.get("key", "")) == key:
                item["count"] = max(1, int(item.get("count", 0))) + 1
                return
        contexts.append({
            "key": key,
            "count": 1,
            "document_type": compact.get("document_type", ""),
            "zone": compact.get("zone", ""),
            "source": compact.get("source", ""),
        })
        contexts.sort(key=lambda item: int(item.get("count", 0)), reverse=True)
        del contexts[self.MAX_CONTEXTS_PER_RULE :]

    @_synchronized
    def learn(
        self,
        before: Request,
        after: Request,
        context: dict[str, Any] | None = None,
    ) -> int:
        """Remember explicit edits and return how many correction rules changed."""
        changed = 0
        for field in LEARNABLE_FIELDS:
            source = str(getattr(before, field, "") or "").strip()
            target = str(getattr(after, field, "") or "").strip()
            source_key = _key(source)
            target_key = _key(target)
            if not source_key or not target_key or source_key == target_key:
                continue
            if _digits(source) != _digits(target):
                continue

            rules = self._rules(field)
            matched = None
            for rule in rules:
                if (
                    str(rule.get("source_key", "")) == source_key
                    and _key(str(rule.get("target", ""))) == target_key
                ):
                    matched = rule
                    break
            if matched is None:
                matched = {
                    "source": source,
                    "source_key": source_key,
                    "target": target,
                    "count": 1,
                    "contexts": [],
                }
                rules.append(matched)
            else:
                matched["source"] = source
                matched["target"] = target
                matched["count"] = max(1, int(matched.get("count", 0))) + 1
            self._record_context(matched, field, context)

            if len(rules) > self.MAX_RULES_PER_FIELD:
                rules.sort(key=lambda item: int(item.get("count", 0)), reverse=True)
                del rules[self.MAX_RULES_PER_FIELD :]
            changed += 1

        if changed:
            self._invalidate_caches()
            try:
                self._save()
            except OSError:
                logger.exception("Не удалось сохранить память исправлений parser")
        return changed

    @_synchronized
    def _get_canonical_index(
        self, field: str
    ) -> tuple[Counter[str], dict[str, str], list[str]]:
        if field not in LEARNABLE_FIELDS:
            return Counter(), {}, []
        cached = self._cached_canonicals.get(field)
        if cached is not None:
            return cached
        counts: Counter[str] = Counter()
        display_by_key: dict[str, str] = {}
        for rule in self._rules(field):
            target = str(rule.get("target", "") or "").strip()
            target_key = _key(target)
            if not target_key:
                continue
            counts[target_key] += max(1, int(rule.get("count", 1)))
            display_by_key[target_key] = target
        ordered_values = [display_by_key[key] for key, _ in counts.most_common()]
        entry = (counts, display_by_key, ordered_values)
        self._cached_canonicals[field] = entry
        return entry

    @_synchronized
    def canonical_values(self, field: str) -> list[str]:
        if field not in LEARNABLE_FIELDS:
            return []
        return list(self._get_canonical_index(field)[2])

    @_synchronized
    def _canonical_counts(self, field: str) -> Counter[str]:
        return Counter(self._get_canonical_index(field)[0])

    @_synchronized
    def _context_support(self, field: str, target_key: str, context: dict[str, Any] | None) -> int:
        wanted = _field_context(field, context)
        if not wanted:
            return 0
        score = 0
        for rule in self._rules(field):
            if _key(str(rule.get("target", "") or "")) != target_key:
                continue
            for item in rule.get("contexts", []) or []:
                if not isinstance(item, dict):
                    continue
                local = 0
                if wanted.get("document_type") and item.get("document_type") == wanted["document_type"]:
                    local += 2
                if wanted.get("zone") and item.get("zone") == wanted["zone"]:
                    local += 2
                if wanted.get("source") and item.get("source") == wanted["source"]:
                    local += 1
                if local:
                    score += local * max(1, int(item.get("count", 1) or 1))
        return score


    @_synchronized
    def cache_key(self) -> str:
        """Stable short fingerprint used to invalidate parser cache after learning."""
        if self._cached_key is None:
            payload = json.dumps(self._data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            self._cached_key = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
        return self._cached_key

    @_synchronized
    def suggest_correction(
        self,
        field: str,
        value: str,
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Return a provenance-rich correction candidate without mutating text.

        Exact user-confirmed source->target rules are allowed after one
        confirmation. Fuzzy canonical reuse keeps the existing conservative
        requirement of at least two confirmations.
        """
        source = str(value or "").strip()
        source_key = _key(source)
        if field not in LEARNABLE_FIELDS or not source_key:
            return None

        exact = [
            rule for rule in self._rules(field)
            if str(rule.get("source_key", "")) == source_key
        ]
        if exact:
            exact.sort(
                key=lambda item: (
                    self._context_support(field, _key(str(item.get("target", ""))), context),
                    int(item.get("count", 0)),
                ),
                reverse=True,
            )
            rule = exact[0]
            target = str(rule.get("target", source) or source).strip()
            target_key = _key(target)
            if not target_key or target_key == source_key:
                return None
            confirmations = max(1, int(rule.get("count", 1) or 1))
            context_support = self._context_support(field, target_key, context)
            confidence = min(0.99, 0.94 + min(0.03, 0.01 * (confirmations - 1)) + min(0.02, 0.002 * context_support))
            return {
                "target": target,
                "confidence": round(confidence, 3),
                "exact": True,
                "confirmations": confirmations,
                "context_support": context_support,
            }

        counts, display, _ = self._get_canonical_index(field)
        best: dict[str, Any] | None = None
        source_digits = _digits(source)
        for target_key, confirmations in counts.items():
            if confirmations < 2 or not target_key or source_digits != _digits(display[target_key]):
                continue
            ratio_len = min(len(source_key), len(target_key)) / max(len(source_key), len(target_key))
            if ratio_len < 0.72:
                continue
            similarity = SequenceMatcher(None, source_key, target_key).ratio()
            if similarity < 0.94:
                continue
            context_support = self._context_support(field, target_key, context)
            score = similarity + min(0.02, context_support * 0.001)
            if best is None or score > float(best["score"]):
                best = {
                    "score": score,
                    "target": display[target_key],
                    "similarity": similarity,
                    "confirmations": confirmations,
                    "context_support": context_support,
                }
        if best is None:
            return None
        confidence = min(0.95, 0.88 + 0.05 * float(best["similarity"]) + min(0.02, 0.002 * int(best["context_support"])))
        return {
            "target": str(best["target"]),
            "confidence": round(confidence, 3),
            "exact": False,
            "confirmations": int(best["confirmations"]),
            "context_support": int(best["context_support"]),
        }

    @_synchronized
    def correct_value(
        self,
        field: str,
        value: str,
        context: dict[str, Any] | None = None,
    ) -> str:
        source = str(value or "").strip()
        source_key = _key(source)
        if field not in LEARNABLE_FIELDS or not source_key:
            return source

        exact = [
            rule
            for rule in self._rules(field)
            if str(rule.get("source_key", "")) == source_key
        ]
        if exact:
            exact.sort(
                key=lambda item: (
                    self._context_support(field, _key(str(item.get("target", ""))), context),
                    int(item.get("count", 0)),
                ),
                reverse=True,
            )
            return str(exact[0].get("target", source) or source).strip()

        counts, display, _ = self._get_canonical_index(field)
        best_score = 0.94
        best_context = -1
        best = source
        source_digits = _digits(source)
        for target_key, count in counts.items():
            if count < 2 or not target_key or source_digits != _digits(display[target_key]):
                continue
            ratio_len = min(len(source_key), len(target_key)) / max(len(source_key), len(target_key))
            if ratio_len < 0.72:
                continue
            score = SequenceMatcher(None, source_key, target_key).ratio()
            context_support = self._context_support(field, target_key, context)
            if score > best_score or (abs(score - best_score) < 0.005 and context_support > best_context):
                best_score = score
                best_context = context_support
                best = display[target_key]
        return best

    @_synchronized
    def apply(self, request: Request, context: dict[str, Any] | None = None) -> Request:
        corrected = replace(request)
        for field in LEARNABLE_FIELDS:
            value = getattr(corrected, field, "")
            if value:
                setattr(corrected, field, self.correct_value(field, value, context=context))
        return corrected

    @_synchronized
    def merge_suggestions(
        self,
        suggestions: dict[str, list[str]] | None,
    ) -> dict[str, list[str]]:
        merged = {key: list(values) for key, values in (suggestions or {}).items()}
        for field in LEARNABLE_FIELDS:
            seen: set[str] = set()
            values: list[str] = []
            for value in [*self.canonical_values(field), *merged.get(field, [])]:
                value = str(value or "").strip()
                key = _key(value)
                if not value or not key or key in seen:
                    continue
                seen.add(key)
                values.append(value)
            merged[field] = values
        return merged
