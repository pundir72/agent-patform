"""
structured_kb.py  —  Generic Structured JSON KB Engine
=======================================================
Production-grade, multi-agent, fully generic.

Supports ANY structured data:
  hospital rooms, hotel services, ecommerce products, CRM leads,
  SKU databases, appointment mappings, inventory, delivery zones, etc.

Lookup strategy (in order):
  1. All query variants tried against O(1) index
  2. Regex partial match — O(n) fallback
  3. Word-level fuzzy match — handles partial descriptions
  4. Semantic similarity (optional, via kb_enhancements.py)
  5. Intelligent disambiguation (optional, via kb_enhancements.py)

Query variants generated automatically:
  - Exact normalized
  - Space-stripped
  - double/triple expansion (e.g. "double 9" → "99")
  - De-duplicated leading letters (e.g. "SS143" → "S143")
  - Token-joined (e.g. "LDR S 1161" → "LDRS1161")
  - Underscore/hyphen variants

Enhanced features (optional):
  - Semantic matching using embeddings
  - Context-aware disambiguation
  - Confidence scoring and fallback strategies
  - KB data quality validation

Storage layout:
  data/structured_kbs/{agent_id}/{kb_name}.json
"""

from __future__ import annotations

import csv
import io
import json
import logging
import math
import os
import re
from typing import Any

logger = logging.getLogger("structured-kb")

_SPOKEN_DIGIT_TO_DIGIT = {
    "zero": "0",
    "oh": "0",
    "शून्य": "0",
    "शुन्य": "0",
    "जीरो": "0",
    "ज़ीरो": "0",
    "one": "1",
    "एक": "1",
    "two": "2",
    "दो": "2",
    "three": "3",
    "तीन": "3",
    "four": "4",
    "चार": "4",
    "five": "5",
    "पांच": "5",
    "पाँच": "5",
    "six": "6",
    "छह": "6",
    "seven": "7",
    "सात": "7",
    "eight": "8",
    "आठ": "8",
    "nine": "9",
    "नौ": "9",
}
_SPOKEN_DIGIT_RE = re.compile(
    r"\b(" + "|".join(re.escape(k) for k in sorted(_SPOKEN_DIGIT_TO_DIGIT, key=len, reverse=True)) + r")\b",
    re.IGNORECASE,
)

# ── Storage root ──────────────────────────────────────────────────────────────
_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_DATA_ROOT = "/data" if os.path.isdir("/data") else os.path.join(_THIS_DIR, "data")
STRUCTURED_KB_DIR = os.path.join(_DATA_ROOT, "structured_kbs")
os.makedirs(STRUCTURED_KB_DIR, exist_ok=True)


# ─────────────────────────────────────────────────────────────────────────────
# Text normalization
# ─────────────────────────────────────────────────────────────────────────────

def normalize_text(text: str) -> str:
    """Normalize for deterministic matching: lowercase, strip punctuation/underscores."""
    text = str(text).lower().strip()
    text = re.sub(r"[_/&+-]", " ", text)  # separators should split tokens, not join them
    text = re.sub(r"[^\w\s]", "", text)   # remove remaining punctuation
    text = " ".join(text.split())
    return text


def _repair_stt_code_artifacts(text: str) -> str:
    """Repair common STT artifacts in spoken alphanumeric codes.

    Speech recognizers often render digit groups as clock times:
      "S 1 02:07" -> "S 1 0207"
    For room/code lookup we also need the spoken form:
      "S 1 02:07" -> "S 1 207" -> "S1207"
    
    PRODUCTION FIX: Also handles number words and "double/triple":
      "TSD double 215" -> "TSD 2 215"
      "room twenty two" -> "room 22"

    This mirrors the phone-number time repair used in ivr_bridge but keeps the
    function local so the structured KB stays dependency-free.
    """
    text = str(text)
    
    # PRODUCTION FIX: Convert number words to digits for better matching
    # Critical for: "twenty two" → "22", "double" → "2", etc.
    number_words = {
        'zero': '0', 'one': '1', 'two': '2', 'three': '3', 'four': '4',
        'five': '5', 'six': '6', 'seven': '7', 'eight': '8', 'nine': '9',
        'ten': '10', 'eleven': '11', 'twelve': '12', 'thirteen': '13',
        'fourteen': '14', 'fifteen': '15', 'sixteen': '16', 'seventeen': '17',
        'eighteen': '18', 'nineteen': '19', 'twenty': '20', 'thirty': '30',
        'forty': '40', 'fifty': '50', 'sixty': '60', 'seventy': '70',
        'eighty': '80', 'ninety': '90', 'hundred': '00'
    }
    
    # Replace number words with digits
    for word, digit in number_words.items():
        text = re.sub(r'\b' + word + r'\b', digit, text, flags=re.IGNORECASE)
    
    # Handle "double/triple" as digits (common in room codes)
    text = re.sub(r'\bdouble\b', '2', text, flags=re.IGNORECASE)
    text = re.sub(r'\btriple\b', '3', text, flags=re.IGNORECASE)

    def _fix_time(m):
        before = m.group(1).lstrip("0") or "0"
        after = m.group(2)
        return before + after

    return re.sub(r"\b(\d{1,2}):(\d{2})\b", _fix_time, text)


# ─────────────────────────────────────────────────────────────────────────────
# Query variant generator — the core of the fuzzy matching system
# ─────────────────────────────────────────────────────────────────────────────

def _generate_query_variants(query: str) -> list[str]:
    """
    Generate all plausible normalized variants of a query.

    Works generically for ANY query type — room numbers, service names,
    product codes, SKUs, etc. No hardcoded domain knowledge.

    Handles:
    - STT fragmentation: "LDR S 1161" → "LDRS1161"
    - double/triple expansion: "double 9" → "99", "s double 143" → "s143143"
    - LLM over-expansion: "SS143" → "S143" (dedup leading letters)
    - Space variants: "LDR 1161" → "LDR1161"
    - Underscore/hyphen: "CRIB_LR02" → "CRIB LR02" → "CRIBLR02"
    """
    seen: set[str] = set()
    variants: list[str] = []

    def _add(v: str) -> None:
        v = v.strip()
        if v and len(v) >= 2 and v not in seen:
            seen.add(v)
            variants.append(v)

    def _add_code_zero_variants(v: str) -> None:
        compact = v.replace(" ", "")
        # STT often turns "S 1 02:07" into "S10207"; the intended spoken code
        # is commonly "S1207". Generate that candidate without discarding the
        # original, so exact codes containing the zero still win if present.
        if re.match(r"^[a-z]+\d0\d{2,}$", compact):
            _add(re.sub(r"^([a-z]+\d)0(\d{2,})$", r"\1\2", compact))
        if re.match(r"^\d0\d{2,}$", compact):
            _add(re.sub(r"^(\d)0(\d{2,})$", r"\1\2", compact))
        # Partial STT often hears zero-padded alphanumeric codes as the shorter
        # form first: "double 0 4" may briefly arrive as "04" before the final
        # transcript. Try one leading-zero padded candidate after the exact
        # compact form, so ABC04 can still resolve to ABC004 when ABC04 is not
        # present in the KB. This is schema-agnostic and works for any uploaded
        # room/code format that uses a letter prefix plus zero-padded digits.
        if re.match(r"^[a-z]+\d{2}$", compact):
            _add(re.sub(r"^([a-z]+)(\d{2})$", r"\g<1>0\2", compact))

    def _add_embedded_code_variants(v: str) -> None:
        tokens = normalize_text(v).split()
        for i, token in enumerate(tokens):
            if not re.match(r"^[a-z]{1,6}$", token):
                continue
            digits: list[str] = []
            for nxt in tokens[i + 1:]:
                if nxt.isdigit():
                    digits.append(nxt)
                    continue
                break
            if not digits:
                continue
            code = token + "".join(digits)
            _add(code)
            _add(" ".join([token] + digits))
            _add_code_zero_variants(code)

    def _add_common_service_language_variants(v: str) -> None:
        normalized = normalize_text(v)
        if "ac" in normalized.split() and any(phrase in normalized for phrase in (
            "नहीं चल", "नही चल", "नह चल", "चल नहीं", "चल नही", "चल नह",
            "काम नहीं", "काम नही", "काम नह", "खराब", "band", "बंद",
        )):
            _add("ac not working")
            _add("ac repair")

    q = str(query).strip()
    repaired_q = _repair_stt_code_artifacts(q)

    # ── Step 1: Normalize as-is ───────────────────────────────────────────────
    norm = normalize_text(q)
    normalized_inputs = [norm]
    repaired_norm = normalize_text(repaired_q)
    if repaired_norm != norm:
        normalized_inputs.append(repaired_norm)

    for base_norm in normalized_inputs:
        _add(base_norm)
        _add(base_norm.replace(" ", ""))  # space-stripped
        _add_code_zero_variants(base_norm)
        _add_embedded_code_variants(base_norm)
        _add_common_service_language_variants(base_norm)
        # Letter "S" is frequently transcribed as "it's" in room-code contexts:
        # "It's 1 02:07" should be searchable as "S 1 02:07".
        its_as_s = re.sub(r"^(its|it s)\s+(?=\d)", "s ", base_norm)
        if its_as_s != base_norm:
            _add(its_as_s)
            _add(its_as_s.replace(" ", ""))
            _add_code_zero_variants(its_as_s)
            _add_embedded_code_variants(its_as_s)
            _add_common_service_language_variants(its_as_s)

    # ── Step 2: Expand double/triple in raw text ──────────────────────────────
    def _expand(text: str) -> str:
        def _digit_token(token: str) -> str:
            clean = normalize_text(token)
            return _SPOKEN_DIGIT_TO_DIGIT.get(clean, token)

        def _repeat(m):
            count = 2 if m.group(1).lower() in {"double", "dbl"} else 3
            token = _digit_token(m.group(2))
            if len(token) == 1 and token.isdigit():
                return token * count
            return " ".join([token] * count)
        
        # PRODUCTION FIX: Handle "double" as digit "2" in alphanumeric codes
        # Examples: "TSD double 215" → "TSD 2 215", "room double 04" → "room 2 04"
        # This is critical for room numbers, product codes, SKUs across all industries
        text = re.sub(r'\b(double|dbl)\b', '2', text, flags=re.IGNORECASE)
        text = re.sub(r'\b(triple|treble)\b', '3', text, flags=re.IGNORECASE)
        
        # Original double/triple expansion for patterns like "double nine" → "99"
        text = re.sub(r'\b(two|2)\s+(\S+)', _repeat, text, flags=re.IGNORECASE)
        text = _SPOKEN_DIGIT_RE.sub(lambda m: _SPOKEN_DIGIT_TO_DIGIT[m.group(1).lower()], text)
        return text

    for raw_input in {q, repaired_q}:
        expanded = _expand(raw_input)
        if expanded != raw_input:
            norm_exp = normalize_text(expanded)
            _add(norm_exp)
            _add(norm_exp.replace(" ", ""))
            _add_code_zero_variants(norm_exp)
            _add_embedded_code_variants(norm_exp)
            _add_common_service_language_variants(norm_exp)

    # ── Step 3: De-duplicate consecutive repeated leading letters ─────────────
    # "SS143" → "S143", "LLDR" → "LDR"
    for v in list(variants):
        deduped = re.sub(r'^([a-z])\1+', r'\1', v)
        if deduped != v:
            _add(deduped)

    # ── Step 4: Token-join variants ───────────────────────────────────────────
    # "LDR S 1161" → "LDRS1161", "ldr s1161", etc.
    for base_norm in normalized_inputs:
        tokens = base_norm.split()
        if len(tokens) > 1:
            _add("".join(tokens))  # all joined
            for i in range(1, len(tokens)):
                _add("".join(tokens[:i]) + " " + " ".join(tokens[i:]))
                _add("".join(tokens[:i]) + "".join(tokens[i:]))

    # ── Step 5: Underscore/hyphen variants ────────────────────────────────────
    for v in list(variants):
        _add(v.replace(" ", "_"))   # spaces → underscore
        _add(re.sub(r'[_\-]', '', v))  # remove separators

    # Filter out bad values
    _BAD = {"nan", "none", "null", "n/a", "na"}
    return [v for v in variants if v not in _BAD]


# ─────────────────────────────────────────────────────────────────────────────
# Storage helpers
# ─────────────────────────────────────────────────────────────────────────────

def _agent_dir(agent_id: str) -> str:
    d = os.path.join(STRUCTURED_KB_DIR, agent_id)
    os.makedirs(d, exist_ok=True)
    return d


def _kb_path(agent_id: str, kb_name: str) -> str:
    safe = re.sub(r"[^a-zA-Z0-9_\-]", "_", kb_name.strip().lower())
    return os.path.join(_agent_dir(agent_id), f"{safe}.json")


def _list_kb_names(agent_id: str) -> list[str]:
    d = os.path.join(STRUCTURED_KB_DIR, agent_id)
    if not os.path.isdir(d):
        return []
    return [os.path.splitext(f)[0] for f in os.listdir(d) if f.endswith(".json")]


# ─────────────────────────────────────────────────────────────────────────────
# CSV → JSON
# ─────────────────────────────────────────────────────────────────────────────

def csv_to_json(csv_bytes: bytes) -> list[dict]:
    text = csv_bytes.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    rows = [dict(row) for row in reader]
    if not rows:
        raise ValueError("CSV file is empty or has no data rows")
    return rows


def validate_structured_kb(records: list[dict], kb_name: str) -> None:
    if not records:
        raise ValueError("KB file is empty — at least one record is required")
    if not isinstance(records[0], dict):
        raise ValueError("KB file must contain an array of objects")


def ingest_structured_kb(agent_id: str, kb_name: str, records: list[dict], schema: dict | None = None) -> dict:
    validate_structured_kb(records, kb_name)
    resolved_schema = _infer_schema(records, schema)
    # Write to DB (primary storage)
    try:
        import database as _db
        _db.skb_upsert(agent_id, kb_name, records, resolved_schema)
        logger.info(f"[STRUCTURED-KB] Stored '{kb_name}' in DB for agent={agent_id}: {len(records)} records")
    except Exception as e:
        logger.warning(f"[STRUCTURED-KB] DB write failed, falling back to JSON: {e}")
        # Fallback: write to JSON file
        path = _kb_path(agent_id, kb_name)
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"schema": resolved_schema, "records": records}, f, ensure_ascii=False, indent=2)
    return {"kb_name": kb_name, "record_count": len(records), "schema": resolved_schema, "status": "ok"}


def delete_structured_kb(agent_id: str, kb_name: str) -> bool:
    deleted = False
    try:
        import database as _db
        deleted = _db.skb_delete(agent_id, kb_name) or deleted
    except Exception as e:
        logger.debug(f"[STRUCTURED-KB] DB delete failed, checking JSON fallback: {e}")

    path = _kb_path(agent_id, kb_name)
    if os.path.exists(path):
        os.remove(path)
        logger.info(f"[STRUCTURED-KB] Deleted '{kb_name}' for agent={agent_id}")
        deleted = True
    return deleted


def list_structured_kbs(agent_id: str) -> list[dict]:
    result = []
    seen: set[str] = set()
    try:
        import database as _db
        for item in _db.skb_list_kbs(agent_id):
            kb_name = item["kb_name"]
            records = _db.skb_get_all(agent_id, kb_name)
            schema = _infer_schema(records, _db.skb_get_schema(agent_id, kb_name))
            seen.add(kb_name)
            result.append({
                "kb_name": kb_name,
                "record_count": item["record_count"],
                "fields": list(records[0].keys()) if records else [],
                "schema": schema,
            })
    except Exception as e:
        logger.debug(f"[STRUCTURED-KB] DB list failed, checking JSON fallback: {e}")

    for kb_name in _list_kb_names(agent_id):
        if kb_name in seen:
            continue
        path = _kb_path(agent_id, kb_name)
        try:
            with open(path, encoding="utf-8") as f:
                payload = json.load(f)
            records, raw_schema = _extract_upload_payload(payload, kb_name)
            schema = _infer_schema(records, raw_schema)
            result.append({
                "kb_name": kb_name,
                "record_count": len(records),
                "fields": list(records[0].keys()) if records else [],
                "schema": schema,
            })
        except Exception as e:
            logger.warning(f"[STRUCTURED-KB] Could not read '{kb_name}': {e}")
    return result


# ─────────────────────────────────────────────────────────────────────────────
# Index builder
# ─────────────────────────────────────────────────────────────────────────────

_BAD_VALUES = {"nan", "none", "null", "n/a", "na"}
_GENERIC_FUZZY_WORDS = {
    "please", "kindly", "need", "needs", "required", "require", "request",
    "service", "patient", "number", "room", "issue", "problem",
}

_DEFAULT_ALIAS_FIELDS = ["aliases", "alias", "synonyms", "keywords"]
_DIGIT_WORDS = {
    "0": ("zero", "oh", "शून्य", "जीरो"),
    "1": ("one", "एक"),
    "2": ("two", "दो"),
    "3": ("three", "तीन"),
    "4": ("four", "चार"),
    "5": ("five", "पांच", "पाँच"),
    "6": ("six", "छह"),
    "7": ("seven", "सात"),
    "8": ("eight", "आठ"),
    "9": ("nine", "नौ"),
}


def _clean_field_list(value) -> list[str]:
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for item in value:
        name = str(item or "").strip()
        if name and name not in out:
            out.append(name)
    return out


def _infer_schema(records: list[dict], schema: dict | None = None) -> dict:
    """Return generic per-KB schema metadata with backward-compatible defaults."""
    schema = dict(schema or {})
    fields: list[str] = []
    for record in records:
        for field in record.keys():
            if field not in fields:
                fields.append(field)

    alias_fields = _clean_field_list(schema.get("alias_fields")) or [
        f for f in _DEFAULT_ALIAS_FIELDS if f in fields
    ] or ["aliases"]

    match_fields = _clean_field_list(schema.get("match_fields"))
    if not match_fields:
        match_fields = [
            f for f in fields
            if f not in alias_fields and any(isinstance(r.get(f), str) and r.get(f).strip() for r in records)
        ]

    return_fields = _clean_field_list(schema.get("return_fields")) or fields
    primary_fields = _clean_field_list(schema.get("primary_fields")) or match_fields[:2]

    return {
        "match_fields": match_fields,
        "alias_fields": alias_fields,
        "return_fields": return_fields,
        "primary_fields": primary_fields,
    }


def _extract_upload_payload(payload, kb_name: str) -> tuple[list[dict], dict]:
    """Accept either a raw record array or an envelope with schema + records."""
    if isinstance(payload, list):
        return payload, {}
    if not isinstance(payload, dict):
        raise ValueError("JSON file must contain an array of objects or an object with records/data")
    records = payload.get("records")
    if records is None:
        records = payload.get("data")
    if not isinstance(records, list):
        raise ValueError("JSON envelope must include a records or data array")
    schema = payload.get("schema") or payload.get("metadata") or payload.get("config") or {}
    if not isinstance(schema, dict):
        raise ValueError("schema metadata must be an object")
    if "kb_name" in schema and not kb_name:
        kb_name = str(schema.get("kb_name") or "").strip()
    return records, schema


def _project_record(record: dict, schema: dict | None) -> dict:
    if not schema:
        return record
    return_fields = _clean_field_list(schema.get("return_fields"))
    if not return_fields:
        return record
    projected = {field: record.get(field) for field in return_fields if field in record}
    return projected or record


def _spoken_digit_variants(digits: str) -> list[str]:
    if not digits or not digits.isdigit():
        return []
    variants = [digits]
    word_sets = [_DIGIT_WORDS.get(d, (d,)) for d in digits]
    # Keep this intentionally small: all-zero/oh combinations can explode for
    # long numbers, but room codes are short enough for the common spoken forms.
    if len(word_sets) <= 6:
        combos = [""]
        for options in word_sets:
            combos = [f"{prefix} {option}".strip() for prefix in combos for option in options[:2]]
        variants.extend(combos)
    variants.append(" ".join(digits))
    return variants


def _generated_aliases_for_value(value: str) -> list[str]:
    """Generate conservative aliases from one structured field value."""
    raw = str(value or "").strip()
    if not raw:
        return []

    aliases: list[str] = []

    def _add(v: str):
        v = " ".join(normalize_text(v).split())
        if v and v not in aliases:
            aliases.append(v)

    _add(raw)
    spaced = re.sub(r"[_/&+\-]+", " ", raw)
    _add(spaced)
    _add(re.sub(r"[_/&+\-\s]+", "", raw))

    # Code-like values: HDU004, CRIB_LR02, CCU_1307/01, Preop2315_01.
    compact = re.sub(r"[^A-Za-z0-9]", "", raw)
    code_parts = re.findall(r"[A-Za-z]+|\d+", compact)
    if len(code_parts) >= 2 and any(p.isdigit() for p in code_parts):
        _add(" ".join(code_parts))
        expanded_parts: list[str] = []
        for part in code_parts:
            if part.isalpha() and len(part) <= 6 and part.isupper():
                expanded_parts.append(" ".join(part))
            else:
                expanded_parts.append(part)
        _add(" ".join(expanded_parts))

        for i, part in enumerate(code_parts):
            if not part.isdigit() or len(part) > 6:
                continue
            for spoken_digits in _spoken_digit_variants(part):
                replaced = code_parts[:]
                replaced[i] = spoken_digits
                _add(" ".join(replaced))
                replaced_expanded = expanded_parts[:]
                replaced_expanded[i] = spoken_digits
                _add(" ".join(replaced_expanded))

    # Common service phrasing: users say update/correction for "change".
    norm = normalize_text(raw)
    if " change" in f" {norm}" or norm.endswith("change"):
        _add(norm.replace("change", "update"))
        _add(norm.replace("change", "correction"))
        words = norm.split()
        if words and words[-1] == "change":
            entity = " ".join(words[:-1])
            if entity:
                _add(f"change {entity}")
                _add(f"update {entity}")
                _add(f"{entity} update")
                _add(f"{entity} correction")
    if "required" in norm:
        _add(norm.replace("required", "require"))
    if "require" in norm:
        _add(norm.replace("require", "required"))
    words = norm.split()
    if words:
        # Common request-style services are often named as
        # "Patient <item> Required", while callers say only "<item> चाहिए" or
        # "need <item>". Generate conservative item-level aliases and let the
        # ambiguity guard remove them if multiple records share the same item.
        requirement_words = {"required", "require", "needed", "need"}
        trailing_requirement = words[-1] in requirement_words
        leading_patient = words[0] == "patient" and len(words) >= 3
        if trailing_requirement:
            entity_words = words[1:-1] if leading_patient else words[:-1]
            entity = " ".join(w for w in entity_words if w not in _GENERIC_FUZZY_WORDS)
            if entity and len(entity) >= 3:
                _add(entity)
                _add(f"{entity} required")
                _add(f"{entity} require")
                _add(f"need {entity}")
                _add(f"{entity} needed")
                _add(f"{entity} chahiye")
                _add(f"{entity} चाहिए")
                _add(f"patient {entity}")
    if words:
        first = words[0]
        # Service names often start with a short operational acronym that callers
        # use by itself first: "GDA required for patient shifting" -> "GDA".
        if 2 <= len(first) <= 5 and first.isalpha() and first not in _GENERIC_FUZZY_WORDS:
            _add(first)
    if "wheel chair" in norm:
        _add(norm.replace("wheel chair", "wheelchair"))
    if "wheelchair" in norm:
        _add(norm.replace("wheelchair", "wheel chair"))
    if "amenities" in norm or "laundry" in norm or "cleaning" in norm:
        base = norm.replace("amenities", "amenity")
        _add(base)
        if "patient room" in norm:
            _add("patient room cleaning")
            _add("patient room laundry")
            _add("patient room amenities")
            _add("room cleaning")

    return aliases


def _meaningful_words(text: str) -> list[str]:
    return [
        w for w in normalize_text(text).split()
        if (len(w) >= 3 or w.isdigit()) and w not in _GENERIC_FUZZY_WORDS
    ]


def _query_acronyms(raw_query: str) -> list[str]:
    """Return short all-caps tokens that must be preserved in fuzzy matches."""
    acronyms: list[str] = []
    for token in re.findall(r"\b[A-Z]{2,5}\b", str(raw_query)):
        lower = token.lower()
        if lower not in acronyms:
            acronyms.append(lower)
    return acronyms


def _word_match_score(query_words: list[str], normalized_value: str) -> int:
    compact_value = normalized_value.replace(" ", "")
    return sum(
        1
        for word in query_words
        if word in normalized_value or word in compact_value
    )


def _find_index_mention(text: str, index: dict[str, dict]) -> tuple[str, dict] | None:
    """
    Find the longest indexed entity mentioned inside a larger utterance.
    
    CRITICAL FIX: Use word boundary matching to prevent false substring matches.
    Examples:
    - "ICU" should NOT match within "MICU"
    - "not" should NOT match "Not Met With Patient"
    - "MICU005" should match exactly
    
    This is a DYNAMIC solution that works for ANY KB data (rooms, services, products, etc.)
    """
    normalized = normalize_text(text)
    compact = normalized.replace(" ", "")
    repaired_normalized = normalize_text(_repair_stt_code_artifacts(text))
    repaired_compact = repaired_normalized.replace(" ", "")
    required_acronyms = _query_acronyms(str(text))
    if not normalized:
        return None

    # CRITICAL: Stopwords that should never match as standalone entity names
    _STOPWORDS = {
        "not", "for", "the", "and", "but", "with", "from", "into", "that", "this",
        "have", "has", "had", "was", "were", "been", "are", "can", "will", "would",
        "could", "should", "may", "might", "must", "need", "want", "get", "got",
    }

    # Longest first prevents "HDU" from winning when "HDU004" is present.
    for key in sorted(index.keys(), key=lambda k: len(k.replace(" ", "")), reverse=True):
        if key in _BAD_VALUES:
            continue
        compact_key = key.replace(" ", "")
        
        # Skip very short keys
        if len(compact_key) < 3:
            continue
        
        key_lower = key.lower()
        key_words = key_lower.split()
        
        # Skip if entire key is a single stopword
        if len(key_words) == 1 and key_lower in _STOPWORDS:
            continue
        
        # Skip multi-word keys starting with stopwords unless full phrase matches
        if len(key_words) > 1 and key_words[0] in _STOPWORDS:
            pattern = r'\b' + re.escape(key) + r'\b'
            if re.search(pattern, normalized, re.IGNORECASE):
                return key, index[key]
            if re.search(pattern, repaired_normalized, re.IGNORECASE):
                return key, index[key]
            continue
        
        # Acronym matching: if key has acronyms, they must be in query
        key_acronyms = _query_acronyms(key)
        if key_acronyms:
            if not all(a in required_acronyms for a in key_acronyms):
                continue
        
        # CRITICAL FIX: Use word boundary matching for ALL keys
        # This prevents "ICU" from matching within "MICU"
        
        # For multi-word phrases, use word boundary on the entire phrase
        if " " in key:
            pattern = r'\b' + re.escape(key) + r'\b'
            if re.search(pattern, normalized, re.IGNORECASE):
                return key, index[key]
            if re.search(pattern, repaired_normalized, re.IGNORECASE):
                return key, index[key]
        else:
            # For single words/codes, check word boundaries
            pattern = r'\b' + re.escape(key) + r'\b'
            if re.search(pattern, normalized, re.IGNORECASE):
                return key, index[key]
            if re.search(pattern, repaired_normalized, re.IGNORECASE):
                return key, index[key]
            
            # ALSO check compact versions for alphanumeric codes (e.g., "MICU005", "HDU004")
            # But ONLY if the key contains digits (to avoid false matches on pure text)
            if re.search(r'\d', compact_key):
                if compact_key in compact or compact_key in repaired_compact:
                    return key, index[key]

    for variant in _generate_query_variants(text):
        result = index.get(variant)
        if result is not None:
            return variant, result
        if variant.isdigit() and len(variant) >= 3:
            suffix_match = _find_unique_numeric_suffix_match(variant, index)
            if suffix_match:
                return suffix_match
    return None


def _find_unique_numeric_suffix_match(digits: str, index: dict[str, dict]) -> tuple[str, dict] | None:
    """Match digit-only STT fragments to one unique alphanumeric code suffix."""
    digits = str(digits or "").strip()
    if not digits.isdigit() or len(digits) < 3:
        return None
    matches: list[tuple[str, dict]] = []
    seen_records: set[str] = set()
    for key, record in index.items():
        compact_key = key.replace(" ", "")
        if not re.match(r"^[a-z]+\d+$", compact_key):
            continue
        if compact_key.endswith(digits):
            fingerprint = json.dumps(record, sort_keys=True, ensure_ascii=False)
            if fingerprint in seen_records:
                continue
            seen_records.add(fingerprint)
            matches.append((key, record))
    if len(matches) == 1:
        return matches[0]
    return None


def _build_index(records: list[dict], schema: dict | None = None) -> dict[str, dict]:
    """Build normalized flat index over all string fields in every record."""
    resolved_schema = _infer_schema(records, schema)
    match_fields = set(resolved_schema.get("match_fields") or [])
    alias_fields = set(resolved_schema.get("alias_fields") or _DEFAULT_ALIAS_FIELDS)
    return_schema = {"return_fields": resolved_schema.get("return_fields") or []}
    index: dict[str, dict] = {}
    fingerprints: dict[str, str] = {}
    ambiguous_keys: set[str] = set()

    def _add_index_key(key: str, indexed_record: dict) -> None:
        if not key or key in _BAD_VALUES or len(key) < 2 or key in ambiguous_keys:
            return
        fingerprint = json.dumps(indexed_record, sort_keys=True, ensure_ascii=False)
        existing = fingerprints.get(key)
        if existing is not None and existing != fingerprint:
            index.pop(key, None)
            fingerprints.pop(key, None)
            ambiguous_keys.add(key)
            return
        fingerprints[key] = fingerprint
        index[key] = indexed_record

    for record in records:
        indexed_record = _project_record(record, return_schema)
        for field, value in record.items():
            if field in alias_fields:
                continue
            if match_fields and field not in match_fields:
                continue
            if isinstance(value, str) and value.strip():
                for alias in _generated_aliases_for_value(value):
                    key = normalize_text(alias)
                    _add_index_key(key, indexed_record)
            elif isinstance(value, list):
                for item in value:
                    if isinstance(item, str) and item.strip():
                        for alias in _generated_aliases_for_value(item):
                            key = normalize_text(alias)
                            _add_index_key(key, indexed_record)
        for alias_field in alias_fields:
            aliases = record.get(alias_field)
            values = aliases if isinstance(aliases, list) else [aliases]
            for alias in values:
                if isinstance(alias, str) and alias.strip():
                    for generated_alias in _generated_aliases_for_value(alias):
                        key = normalize_text(generated_alias)
                        _add_index_key(key, indexed_record)
    return index


# ─────────────────────────────────────────────────────────────────────────────
# Generic lookup engine
# ─────────────────────────────────────────────────────────────────────────────

def structured_lookup(
    query: str,
    records: list[dict],
    index: dict[str, dict] | None = None,
    schema: dict | None = None,
    include_metadata: bool = False,
) -> dict | None:
    """
    Generic deterministic lookup. Works for ANY agent, ANY KB, ANY query.

    Strategy:
      1. Generate all plausible query variants (handles STT artifacts, double/triple,
         space fragmentation, LLM over-expansion, etc.)
      2. Try each variant against the O(1) index
      3. Regex partial match fallback
      4. Word-level fuzzy match (handles partial descriptions)
    """
    if not query or not records:
        return _lookup_response(None, include_metadata=include_metadata)

    normalized_query = normalize_text(query)
    if not normalized_query or normalized_query in _BAD_VALUES or len(normalized_query) < 2:
        logger.info(f"[STRUCTURED-KB] Rejected bad query: {query!r}")
        return _lookup_response(None, include_metadata=include_metadata)

    # ── 1. Try all variants against the index ────────────────────────────────
    if index is not None:
        variants = _generate_query_variants(query)
        for variant in variants:
            result = index.get(variant)
            if result is not None:
                logger.info(f"[STRUCTURED-KB] Index match (variant={variant!r}): {query!r} → {_record_summary(result)}")
                return _lookup_response(result, confidence=0.99, match_type="index", include_metadata=include_metadata)
            if variant.isdigit() and len(variant) >= 3:
                suffix_match = _find_unique_numeric_suffix_match(variant, index)
                if suffix_match:
                    key, result = suffix_match
                    logger.info(f"[STRUCTURED-KB] Unique suffix match (variant={variant!r}, key={key!r}): {query!r} → {_record_summary(result)}")
                    return _lookup_response(result, confidence=0.95, match_type="numeric_suffix", include_metadata=include_metadata)
        mention = _find_index_mention(query, index)
        if mention:
            key, result = mention
            logger.info(f"[STRUCTURED-KB] Mention match via lookup (key={key!r}): {query!r} → {_record_summary(result)}")
            return _lookup_response(result, confidence=0.93, match_type="mention", include_metadata=include_metadata)

    # ── 2. Regex partial match (O(n)) ────────────────────────────────────────
    try:
        stripped_query = normalized_query.replace(" ", "")
        pattern = re.compile(re.escape(stripped_query), re.IGNORECASE)
    except re.error:
        pattern = None

    if pattern:
        regex_allowed = len(stripped_query) >= 4
        resolved_schema = _infer_schema(records, schema)
        match_fields = set(resolved_schema.get("match_fields") or [])
        alias_fields = set(resolved_schema.get("alias_fields") or _DEFAULT_ALIAS_FIELDS)
        for record in records:
            for field, value in record.items():
                if field in alias_fields:
                    continue
                if match_fields and field not in match_fields:
                    continue
                if isinstance(value, str):
                    norm_val = normalize_text(value).replace(" ", "")
                    if regex_allowed and pattern.search(norm_val):
                        projected = _project_record(record, resolved_schema)
                        logger.info(f"[STRUCTURED-KB] Regex match: {query!r} → {_record_summary(projected)}")
                        return _lookup_response(projected, confidence=0.82, match_type="regex", include_metadata=include_metadata)
            for alias_field in alias_fields:
                aliases = record.get(alias_field)
                values = aliases if isinstance(aliases, list) else [aliases]
                for alias in values:
                    if isinstance(alias, str):
                        norm_alias = normalize_text(alias).replace(" ", "")
                        if regex_allowed and pattern.search(norm_alias):
                            projected = _project_record(record, resolved_schema)
                            logger.info(f"[STRUCTURED-KB] Alias regex match: {query!r} → {_record_summary(projected)}")
                            return _lookup_response(projected, confidence=0.88, match_type="alias_regex", include_metadata=include_metadata)

    # ── 3. Word-level fuzzy match ─────────────────────────────────────────────
    # "outlook config" → "Outlook Configuration"
    # "system shift" → "System Shifting"
    query_words = _meaningful_words(normalized_query)
    if query_words:
        required_acronyms = _query_acronyms(str(query))
        best_record = None
        best_score = 0
        resolved_schema = _infer_schema(records, schema)
        match_fields = set(resolved_schema.get("match_fields") or [])
        alias_fields = set(resolved_schema.get("alias_fields") or _DEFAULT_ALIAS_FIELDS)
        for record in records:
            for field, value in record.items():
                if field in alias_fields:
                    continue
                if match_fields and field not in match_fields:
                    continue
                if isinstance(value, str):
                    norm_val = normalize_text(value)
                    if required_acronyms and not all(a in norm_val.split() for a in required_acronyms):
                        continue
                    score = _word_match_score(query_words, norm_val)
                    if score > best_score:
                        best_score = score
                        best_record = record
        min_score = max(2, math.ceil(len(query_words) * 0.6))
        if best_record is not None and best_score >= min_score:
            projected = _project_record(best_record, resolved_schema)
            logger.info(f"[STRUCTURED-KB] Word-fuzzy match (score={best_score}/{len(query_words)}): {query!r} → {_record_summary(projected)}")
            confidence = min(0.9, 0.55 + (0.35 * (best_score / max(len(query_words), 1))))
            return _lookup_response(projected, confidence=confidence, match_type="word_fuzzy", include_metadata=include_metadata)

    candidates = _candidate_records_for_query(query, records, schema)
    ambiguous = len(candidates) > 1
    logger.info(f"[STRUCTURED-KB] No match found: {query!r}")
    return _lookup_response(
        None,
        confidence=0.0,
        match_type="none",
        ambiguous=ambiguous,
        candidates=candidates,
        include_metadata=include_metadata,
    )


def structured_lookup_detailed(
    query: str,
    records: list[dict],
    index: dict[str, dict] | None = None,
    schema: dict | None = None,
) -> dict:
    return structured_lookup(query, records, index, schema, include_metadata=True) or _lookup_response(None, include_metadata=True)


def _lookup_response(
    record: dict | None,
    *,
    confidence: float = 0.0,
    match_type: str = "none",
    ambiguous: bool = False,
    candidates: list[dict] | None = None,
    include_metadata: bool = False,
) -> dict | None:
    if not include_metadata:
        return record
    candidates = candidates or []
    return {
        "record": record,
        "confidence": round(float(confidence), 3),
        "match_type": match_type,
        "ambiguous": bool(ambiguous),
        "candidates": candidates,
    }


def _candidate_records_for_query(query: str, records: list[dict], schema: dict | None = None, limit: int = 5) -> list[dict]:
    normalized_query = normalize_text(query)
    query_words = _meaningful_words(normalized_query)
    if not query_words:
        return []
    resolved_schema = _infer_schema(records, schema)
    match_fields = set(resolved_schema.get("match_fields") or [])
    alias_fields = set(resolved_schema.get("alias_fields") or _DEFAULT_ALIAS_FIELDS)
    scored: list[tuple[int, str, dict]] = []
    for record in records:
        best_score = 0
        for field, value in record.items():
            values = []
            if field in alias_fields:
                values = value if isinstance(value, list) else [value]
            elif not match_fields or field in match_fields:
                values = value if isinstance(value, list) else [value]
            for item in values:
                if isinstance(item, str):
                    best_score = max(best_score, _word_match_score(query_words, normalize_text(item)))
        if best_score > 0:
            projected = _project_record(record, resolved_schema)
            scored.append((best_score, _record_summary(projected), projected))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [record for _, _, record in scored[:limit]]


def _record_summary(record: dict) -> str:
    items = [(k, v) for k, v in record.items() if k != "aliases"][:3]
    return "{" + ", ".join(f"{k}: {v!r}" for k, v in items) + "}"


# ─────────────────────────────────────────────────────────────────────────────
# Per-session KB loader
# ─────────────────────────────────────────────────────────────────────────────

class StructuredKBSession:
    """
    Loads all structured KBs for one agent into memory at call start.
    Provides generic lookup(kb_name, query) for any KB type.
    kb_name is fuzzy-matched — 'service' finds 'services', 'room' finds 'rooms', etc.
    """

    def __init__(self, agent_id: str):
        self.agent_id = agent_id
        self._kbs: dict[str, dict] = {}
        self._load_all()

    def _load_all(self) -> None:
        # Try DB-backed storage first
        try:
            import database as _db
            db_kbs = _db.skb_list_kbs(self.agent_id)
            if db_kbs:
                for kb_info in db_kbs:
                    kb_name = kb_info["kb_name"]
                    records = _db.skb_get_all(self.agent_id, kb_name)
                    if records:
                        schema = _infer_schema(records, _db.skb_get_schema(self.agent_id, kb_name))
                        index = _build_index(records, schema)
                        self._kbs[kb_name] = {"records": records, "index": index, "schema": schema}
                        logger.info(
                            f"[STRUCTURED-KB] Loaded '{kb_name}' for agent={self.agent_id}: "
                            f"{len(records)} records, {len(index)} index entries"
                        )
        except Exception as e:
            logger.debug(f"[STRUCTURED-KB] DB load failed, falling back to JSON: {e}")

        # JSON fallback/override. If both DB and JSON exist for the same KB,
        # keep whichever has more records; this prevents a partial DB ingest from
        # hiding a fuller file-backed KB.
        for kb_name in _list_kb_names(self.agent_id):
            self._load_kb(kb_name)

    def _load_kb(self, kb_name: str) -> None:
        path = _kb_path(self.agent_id, kb_name)
        try:
            with open(path, encoding="utf-8") as f:
                payload = json.load(f)
            records, raw_schema = _extract_upload_payload(payload, kb_name)
        except Exception as e:
            logger.warning(f"[STRUCTURED-KB] Failed to load '{kb_name}': {e}")
            return
        if not records:
            logger.warning(f"[STRUCTURED-KB] '{kb_name}' is empty — skipping")
            return
        existing = self._kbs.get(kb_name)
        if existing and len(existing["records"]) >= len(records):
            logger.info(
                f"[STRUCTURED-KB] Keeping DB '{kb_name}' for agent={self.agent_id}: "
                f"{len(existing['records'])} records >= JSON {len(records)} records"
            )
            return
        schema = _infer_schema(records, raw_schema)
        index = _build_index(records, schema)
        self._kbs[kb_name] = {"records": records, "index": index, "schema": schema}
        logger.info(
            f"[STRUCTURED-KB] Loaded '{kb_name}' for agent={self.agent_id}: "
            f"{len(records)} records, {len(index)} index entries"
        )

    def has_structured_kb(self) -> bool:
        return bool(self._kbs)

    def kb_names(self) -> list[str]:
        return list(self._kbs.keys())

    def summary(self) -> dict:
        return {name: len(kb["records"]) for name, kb in self._kbs.items()}

    def _resolve_kb_name(self, kb_name: str) -> str | None:
        """
        Fuzzy-match kb_name against loaded KBs.
        'service' → 'services', 'room' → 'rooms', 'SERVICES' → 'services', etc.
        """
        if not kb_name:
            return None
        if kb_name in self._kbs:
            return kb_name
        lower = kb_name.lower().strip()
        for name in self._kbs:
            if name.lower() == lower:
                return name
        # singular/plural
        for name in self._kbs:
            if name.lower() == lower + "s" or name.lower() + "s" == lower:
                return name
        # prefix match
        for name in self._kbs:
            if name.lower().startswith(lower) or lower.startswith(name.lower()):
                return name
        # substring
        for name in self._kbs:
            if lower in name.lower() or name.lower() in lower:
                return name
        return None

    def lookup(self, kb_name: str, query: str, use_enhancements: bool = True, conversation_context: list[str] | None = None, user_language: str = "en") -> dict | None:
        """
        Look up a record in the specified KB.
        
        Args:
            kb_name: Name of the KB to search
            query: Search query
            use_enhancements: Enable semantic matching and disambiguation (default: True)
            conversation_context: Recent conversation for context-aware ranking
            user_language: User's preferred language for ranking
        
        Returns:
            Matched record or None
        """
        detailed = self.lookup_detailed(kb_name, query, use_enhancements, conversation_context, user_language)
        record = detailed.get("record") if isinstance(detailed, dict) else None
        return record if isinstance(record, dict) else None

    def lookup_detailed(self, kb_name: str, query: str, use_enhancements: bool = True, conversation_context: list[str] | None = None, user_language: str = "en") -> dict:
        """
        Look up a record with detailed metadata including confidence and disambiguation.
        
        Args:
            kb_name: Name of the KB to search
            query: Search query
            use_enhancements: Enable semantic matching and disambiguation (default: True)
            conversation_context: Recent conversation for context-aware ranking
            user_language: User's preferred language for ranking
        
        Returns:
            Dict with record, confidence, match_type, and disambiguation info
        """
        resolved = self._resolve_kb_name(kb_name)
        if not resolved:
            logger.info(f"[STRUCTURED-KB] KB '{kb_name}' not found for agent={self.agent_id} (available: {list(self._kbs.keys())})")
            detailed = _lookup_response(None, include_metadata=True) or {}
            self._record_lookup_event(kb_name, query, detailed)
            return detailed
        if resolved != kb_name:
            logger.info(f"[STRUCTURED-KB] KB name resolved: '{kb_name}' → '{resolved}'")
        
        kb = self._kbs[resolved]
        
        # Try enhanced lookup if enabled and available
        if use_enhancements:
            try:
                from kb_enhancements import enhanced_lookup
                
                # Wrap structured_lookup for enhanced_lookup
                def exact_match_wrapper(q, recs, schema=None, include_metadata=False):
                    return structured_lookup(q, recs, kb["index"], schema, include_metadata)
                
                result = enhanced_lookup(
                    query=query,
                    records=kb["records"],
                    exact_match_fn=exact_match_wrapper,
                    schema=kb.get("schema"),
                    conversation_context=conversation_context,
                    user_language=user_language,
                    enable_semantic=True
                )
                
                # Convert MatchResult to dict format
                detailed = {
                    "record": result.record,
                    "confidence": result.confidence,
                    "match_type": result.match_type,
                    "ambiguous": result.ambiguous,
                    "candidates": result.candidates,
                    "needs_clarification": result.needs_clarification,
                    "clarification_question": result.clarification_question,
                    "clarification_options": result.clarification_options,
                }
                
                logger.info(f"[STRUCTURED-KB] Enhanced lookup: {result.explanation}")
                
            except ImportError:
                logger.debug("[STRUCTURED-KB] kb_enhancements not available, using standard lookup")
                detailed = structured_lookup_detailed(query, kb["records"], kb["index"], kb.get("schema"))
            except Exception as e:
                logger.warning(f"[STRUCTURED-KB] Enhanced lookup failed: {e}, falling back to standard")
                detailed = structured_lookup_detailed(query, kb["records"], kb["index"], kb.get("schema"))
        else:
            # Standard lookup
            detailed = structured_lookup_detailed(query, kb["records"], kb["index"], kb.get("schema"))
        
        self._record_lookup_event(resolved, query, detailed)
        return detailed

    def lookup_mentioned_entity(self, kb_name: str, text: str) -> dict | None:
        """Resolve an entity that appears inside a full user sentence."""
        resolved = self._resolve_kb_name(kb_name)
        if not resolved:
            return None
        kb = self._kbs[resolved]
        match = _find_index_mention(text, kb["index"])
        if not match:
            return None
        key, record = match
        logger.info(
            f"[STRUCTURED-KB] Mention match (key={key!r}): {text!r} → "
            f"{_record_summary(record)}"
        )
        self._record_lookup_event(kb_name, text, {
            "record": record,
            "confidence": 0.93,
            "match_type": "mention",
            "ambiguous": False,
            "candidates": [],
        })
        return record

    def _record_lookup_event(self, kb_name: str, query: str, detailed: dict) -> None:
        try:
            import database as _db
            record = detailed.get("record") if isinstance(detailed, dict) else None
            _db.save_kb_lookup_event(
                agent_id=self.agent_id,
                kb_name=kb_name,
                query=query,
                normalized_query=normalize_text(query),
                matched=bool(record),
                match_type=str(detailed.get("match_type") or "none") if isinstance(detailed, dict) else "none",
                confidence=float(detailed.get("confidence") or 0.0) if isinstance(detailed, dict) else 0.0,
                ambiguous=bool(detailed.get("ambiguous")) if isinstance(detailed, dict) else False,
                record_summary=_record_summary(record) if isinstance(record, dict) else None,
                candidates=detailed.get("candidates") if isinstance(detailed, dict) else [],
            )
        except Exception as e:
            logger.debug(f"[STRUCTURED-KB] Failed to record lookup event: {e}")

    def get_fields(self, kb_name: str) -> list[str]:
        kb = self._kbs.get(kb_name)
        if not kb or not kb["records"]:
            return []
        return list(kb["records"][0].keys())

    def get_schema(self, kb_name: str) -> dict:
        kb = self._kbs.get(kb_name)
        return kb.get("schema", {}) if kb else {}

    def get_all(self, kb_name: str) -> list[dict]:
        kb = self._kbs.get(kb_name)
        return kb["records"] if kb else []
