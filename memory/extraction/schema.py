"""The answer the model must give, and the check that it did (03-CONTRACTS section 5)."""

from __future__ import annotations

SCHEMA_VERSION = "1.0"
KINDS = ("preference", "decision", "goal", "project", "fact", "relationship", "constraint", "skill", "activity", "other")
CLAIM_TYPES = ("explicit", "inferred", "assistant_suggested", "third_party", "hypothetical", "imported_summary")
TEXT_LIMITS = {"subject": 255, "predicate": 255, "value": 4000}
MAX_LANGUAGE_LENGTH = 8
MAX_TAGS, MAX_TAG_LENGTH = 20, 64  # the memory screen (memory/records) refuses more

_DOCUMENT_KEYS = {"schema_version", "chunk_id", "candidates"}
_REQUIRED = {"kind", "subject", "predicate", "value", "claim_type", "confidence", "evidence"}
_OPTIONAL = {"language", "tags", "space"}
_EVIDENCE_KEYS = {"record_id", "message_id", "span_start", "span_end", "quote"}


def json_schema() -> dict:
    """JSON Schema to send to the model. Our own check below decides what is accepted."""
    text = {"type": "string"}

    def obj(properties: dict) -> dict:
        return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}

    evidence = obj({
        "record_id": text, "message_id": text,
        "span_start": {"type": "integer"}, "span_end": {"type": "integer"}, "quote": text,
    })
    candidate = obj({
        "kind": {"type": "string", "enum": list(KINDS)},
        "subject": text, "predicate": text, "value": text, "language": text,
        "claim_type": {"type": "string", "enum": list(CLAIM_TYPES)},
        "confidence": {"type": "number"},
        "space": text,
        "evidence": {"type": "array", "items": evidence},
        "tags": {"type": "array", "items": text},
    })
    return obj({
        "schema_version": {"type": "string", "enum": [SCHEMA_VERSION]},
        "chunk_id": text,
        "candidates": {"type": "array", "items": candidate},
    })


def _is_text(value: object, limit: int) -> bool:
    return isinstance(value, str) and bool(value.strip()) and len(value) <= limit and "\x00" not in value


def _is_offset(value: object) -> bool:
    return type(value) is int and value >= 0


def _check_keys(item: dict, required: set, allowed: set, where: str) -> list[str]:
    # Unknown key names come from the model, so they are counted, not repeated.
    errors = [f"{where}: missing {name}" for name in sorted(required - item.keys())]
    unknown = len(item.keys() - allowed)
    return errors + ([f"{where}: {unknown} unknown key(s)"] if unknown else [])


def _check_evidence(item: object, where: str) -> list[str]:
    if not isinstance(item, dict):
        return [f"{where}: not an object"]
    errors = _check_keys(item, _EVIDENCE_KEYS - {"message_id"}, _EVIDENCE_KEYS, where)
    if "record_id" in item and not isinstance(item["record_id"], str):
        errors.append(f"{where}.record_id: not text")
    if not isinstance(item.get("message_id"), (str, type(None))):
        errors.append(f"{where}.message_id: not text")
    if "quote" in item and not isinstance(item["quote"], str):
        errors.append(f"{where}.quote: not text")
    errors += [f"{where}.{name}: not a position" for name in ("span_start", "span_end") if name in item and not _is_offset(item[name])]
    return errors


def _check_candidate(item: object, where: str) -> list[str]:
    if not isinstance(item, dict):
        return [f"{where}: not an object"]
    errors = _check_keys(item, _REQUIRED, _REQUIRED | _OPTIONAL, where)
    for name, allowed in (("kind", KINDS), ("claim_type", CLAIM_TYPES)):
        if name in item and not (isinstance(item[name], str) and item[name] in allowed):
            errors.append(f"{where}.{name}: unknown value")
    for name, limit in TEXT_LIMITS.items():
        if name in item and not _is_text(item[name], limit):
            errors.append(f"{where}.{name}: must be 1 to {limit} characters")
    if "language" in item and not _is_text(item["language"], MAX_LANGUAGE_LENGTH):
        errors.append(f"{where}.language: must be 1 to {MAX_LANGUAGE_LENGTH} characters")
    if "confidence" in item:
        value = item["confidence"]
        if type(value) not in (int, float) or not 0 <= value <= 1:
            errors.append(f"{where}.confidence: must be 0 to 1")
    tags = item.get("tags", [])
    if not isinstance(tags, list) or len(tags) > MAX_TAGS or not all(_is_text(tag, MAX_TAG_LENGTH) for tag in tags):
        errors.append(f"{where}.tags: must be a list of text")
    # A bad "space" is not an error: spaces.py files the memory under "other".
    if "evidence" in item:
        if isinstance(item["evidence"], list):
            for index, entry in enumerate(item["evidence"]):
                errors += _check_evidence(entry, f"{where}.evidence[{index}]")
        else:
            errors.append(f"{where}.evidence: not a list")
    return errors


def tidy(doc: object) -> object:
    """Repair what does not touch the claim: a long language code or too many tags must not cost a whole answer."""
    for item in doc.get("candidates") or () if isinstance(doc, dict) and isinstance(doc.get("candidates"), list) else ():
        if not isinstance(item, dict):
            continue
        language = item.get("language", "en")
        if isinstance(language, str) and not _is_text(language, MAX_LANGUAGE_LENGTH):
            main = language.strip().split("-")[0]
            item["language"] = main if 2 <= len(main) <= 3 and main.isalpha() else "en"
        if isinstance(item.get("tags"), list):
            kept = [tag for tag in item["tags"] if not (isinstance(tag, str) and not _is_text(tag, MAX_TAG_LENGTH))]
            item["tags"] = kept[:MAX_TAGS]
    return doc


def validate_document(doc: object, *, chunk_id: str, max_candidates: int) -> list[str]:
    """Problems with the whole answer; empty when it is valid. Never repeats model text."""
    if not isinstance(doc, dict):
        return ["document: not an object"]
    errors = _check_keys(doc, _DOCUMENT_KEYS, _DOCUMENT_KEYS, "document")
    if doc.get("schema_version") != SCHEMA_VERSION:
        errors.append("schema_version: unsupported")
    if doc.get("chunk_id") != chunk_id:
        errors.append("chunk_id: does not match the request")
    candidates = doc.get("candidates")
    if not isinstance(candidates, list):
        return errors + ["candidates: not a list"]
    if len(candidates) > max_candidates:
        return errors + [f"candidates: more than {max_candidates}"]
    for index, item in enumerate(candidates):
        errors += _check_candidate(item, f"candidates[{index}]")
    return errors
