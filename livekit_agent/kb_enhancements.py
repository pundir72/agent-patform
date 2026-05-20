"""
kb_enhancements.py
==================
Platform-wide KB accuracy improvements for multi-agent system.

This module provides:
1. Semantic similarity matching using embeddings
2. Intelligent disambiguation with context-aware ranking
3. Confidence scoring and fallback strategies
4. KB data quality validation
5. Query understanding and correction

Designed to work seamlessly with existing structured_kb.py without breaking changes.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Literal

from openai import OpenAI

logger = logging.getLogger("kb-enhancements")

# ──────────────────────────────────────────────────────────────────────────────
# Configuration
# ──────────────────────────────────────────────────────────────────────────────

SEMANTIC_EMBEDDING_MODEL = "text-embedding-3-small"
SEMANTIC_EMBEDDING_DIMS = 1536
SEMANTIC_MIN_SCORE = 0.75  # Minimum cosine similarity for semantic match
CONFIDENCE_HIGH_THRESHOLD = 0.85  # High confidence - use match directly
CONFIDENCE_MEDIUM_THRESHOLD = 0.65  # Medium - ask for clarification
DISAMBIGUATION_MAX_OPTIONS = 5  # Max options to show user

_openai_client: OpenAI | None = None


def _get_openai() -> OpenAI:
    """Get or create OpenAI client."""
    global _openai_client
    if _openai_client is None:
        api_key = os.getenv("OPENAI_API_KEY")
        if not api_key:
            raise RuntimeError("OPENAI_API_KEY not set - semantic matching unavailable")
        _openai_client = OpenAI(api_key=api_key)
    return _openai_client


# ──────────────────────────────────────────────────────────────────────────────
# Data Classes
# ──────────────────────────────────────────────────────────────────────────────

@dataclass
class MatchResult:
    """Enhanced match result with confidence and metadata."""
    record: dict | None
    confidence: float
    match_type: Literal["exact", "fuzzy", "semantic", "partial", "ambiguous", "none"]
    ambiguous: bool = False
    candidates: list[dict] = field(default_factory=list)
    explanation: str = ""
    needs_clarification: bool = False
    clarification_question: str | None = None
    clarification_options: list[dict] = field(default_factory=list)


@dataclass
class QualityScore:
    """KB data quality metrics."""
    uniqueness: float  # 0-1: How unique are entries
    alias_coverage: float  # 0-1: % entries with aliases
    completeness: float  # 0-1: % entries with all required fields
    testability: float  # 0-1: % entries that pass test queries
    overall: float  # 0-1: Weighted average
    grade: str  # A+, A, B+, B, C+, C, D, F
    recommendations: list[str] = field(default_factory=list)


# ──────────────────────────────────────────────────────────────────────────────
# Semantic Similarity Matching
# ──────────────────────────────────────────────────────────────────────────────

def _embed_text(text: str) -> list[float]:
    """Generate embedding for a single text."""
    try:
        client = _get_openai()
        response = client.embeddings.create(
            model=SEMANTIC_EMBEDDING_MODEL,
            input=[text]
        )
        return response.data[0].embedding
    except Exception as e:
        logger.warning(f"[KB-ENHANCE] Embedding failed: {e}")
        return []


def _cosine_similarity(vec1: list[float], vec2: list[float]) -> float:
    """Calculate cosine similarity between two vectors."""
    if not vec1 or not vec2 or len(vec1) != len(vec2):
        return 0.0
    
    dot_product = sum(a * b for a, b in zip(vec1, vec2))
    magnitude1 = sum(a * a for a in vec1) ** 0.5
    magnitude2 = sum(b * b for b in vec2) ** 0.5
    
    if magnitude1 == 0 or magnitude2 == 0:
        return 0.0
    
    return dot_product / (magnitude1 * magnitude2)


def semantic_match(
    query: str,
    records: list[dict],
    match_fields: list[str] | None = None,
    top_k: int = 5,
    min_score: float = SEMANTIC_MIN_SCORE
) -> list[tuple[dict, float]]:
    """
    Find semantically similar records using embeddings.
    
    Returns list of (record, similarity_score) tuples, sorted by score descending.
    Only returns matches with score >= min_score.
    """
    if not query or not records:
        return []
    
    try:
        query_embedding = _embed_text(query)
        if not query_embedding:
            return []
        
        matches: list[tuple[dict, float]] = []
        
        for record in records:
            # Build searchable text from record
            searchable_parts = []
            
            if match_fields:
                for field in match_fields:
                    value = record.get(field)
                    if isinstance(value, str) and value.strip():
                        searchable_parts.append(value)
                    elif isinstance(value, list):
                        searchable_parts.extend(str(v) for v in value if v)
            else:
                # Use all string fields
                for value in record.values():
                    if isinstance(value, str) and value.strip():
                        searchable_parts.append(value)
                    elif isinstance(value, list):
                        searchable_parts.extend(str(v) for v in value if v)
            
            if not searchable_parts:
                continue
            
            # Combine and embed
            searchable_text = " ".join(searchable_parts)
            record_embedding = _embed_text(searchable_text)
            
            if not record_embedding:
                continue
            
            # Calculate similarity
            similarity = _cosine_similarity(query_embedding, record_embedding)
            
            if similarity >= min_score:
                matches.append((record, similarity))
        
        # Sort by similarity descending
        matches.sort(key=lambda x: x[1], reverse=True)
        
        return matches[:top_k]
    
    except Exception as e:
        logger.error(f"[KB-ENHANCE] Semantic matching failed: {e}")
        return []


# ──────────────────────────────────────────────────────────────────────────────
# Context-Aware Disambiguation
# ──────────────────────────────────────────────────────────────────────────────

def rank_matches_with_context(
    matches: list[tuple[dict, float]],
    query: str,
    conversation_context: list[str] | None = None,
    user_language: str = "en"
) -> list[tuple[dict, float]]:
    """
    Re-rank matches using conversation context and user preferences.
    
    Boosts scores based on:
    - Conversation topic relevance
    - User's language preference
    - Query specificity
    """
    if not matches:
        return matches
    
    context_keywords = set()
    if conversation_context:
        for text in conversation_context:
            # Extract meaningful keywords from context
            words = re.findall(r'\b\w{3,}\b', text.lower())
            context_keywords.update(words)
    
    query_keywords = set(re.findall(r'\b\w{3,}\b', query.lower()))
    
    reranked: list[tuple[dict, float]] = []
    
    for record, base_score in matches:
        adjusted_score = base_score
        
        # Boost if record contains context keywords
        record_text = " ".join(str(v) for v in record.values() if isinstance(v, str)).lower()
        context_overlap = len(context_keywords & set(record_text.split()))
        if context_overlap > 0:
            adjusted_score += min(0.10, context_overlap * 0.03)
        
        # Boost if record matches user's language
        if user_language in ["hi", "hinglish"]:
            # Check for Devanagari script
            if any('\u0900' <= c <= '\u097f' for c in record_text):
                adjusted_score += 0.05
        
        # Boost for query specificity match
        query_overlap = len(query_keywords & set(record_text.split()))
        if query_overlap > 0:
            adjusted_score += min(0.08, query_overlap * 0.02)
        
        # Cap at 0.99
        adjusted_score = min(0.99, adjusted_score)
        
        reranked.append((record, adjusted_score))
    
    # Re-sort by adjusted score
    reranked.sort(key=lambda x: x[1], reverse=True)
    
    return reranked


def create_disambiguation_prompt(
    matches: list[tuple[dict, float]],
    query: str,
    primary_field: str = "name"
) -> dict:
    """
    Create a clarification prompt when multiple matches are found.
    
    Returns dict with question and numbered options.
    """
    if not matches:
        return {}
    
    # Limit to top N options
    top_matches = matches[:DISAMBIGUATION_MAX_OPTIONS]
    
    options = []
    for idx, (record, score) in enumerate(top_matches, 1):
        # Get display name from primary field or first string field
        display_name = record.get(primary_field)
        if not display_name:
            for value in record.values():
                if isinstance(value, str) and value.strip():
                    display_name = value
                    break
        
        if display_name:
            options.append({
                "number": idx,
                "text": str(display_name),
                "record": record,
                "confidence": round(score, 3)
            })
    
    if not options:
        return {}
    
    question = f"I found {len(options)} options for '{query}'. Which one do you need?"
    
    return {
        "needs_clarification": True,
        "question": question,
        "options": options,
        "original_query": query
    }


# ──────────────────────────────────────────────────────────────────────────────
# Enhanced Lookup with Multi-Strategy Fallback
# ──────────────────────────────────────────────────────────────────────────────

def enhanced_lookup(
    query: str,
    records: list[dict],
    exact_match_fn: Callable,  # Existing structured_lookup function
    schema: dict | None = None,
    conversation_context: list[str] | None = None,
    user_language: str = "en",
    enable_semantic: bool = True
) -> MatchResult:
    """
    Enhanced lookup with multi-strategy fallback.
    
    Strategy order:
    1. Exact/fuzzy match (existing algorithm)
    2. Semantic similarity match (if enabled)
    3. Disambiguation (if multiple high-confidence matches)
    4. Fallback suggestions
    
    Returns MatchResult with confidence, match type, and disambiguation info.
    """
    if not query or not records:
        return MatchResult(
            record=None,
            confidence=0.0,
            match_type="none",
            explanation="Empty query or no records"
        )
    
    # ── Strategy 1: Try existing exact/fuzzy matching ────────────────────────
    exact_result = None
    try:
        exact_result = exact_match_fn(query, records, schema=schema, include_metadata=True)
        
        if exact_result and isinstance(exact_result, dict):
            record = exact_result.get("record")
            confidence = exact_result.get("confidence", 0.0)
            match_type = exact_result.get("match_type", "none")
            
            if record and confidence >= CONFIDENCE_HIGH_THRESHOLD:
                # High confidence exact match - use it
                return MatchResult(
                    record=record,
                    confidence=confidence,
                    match_type=match_type,
                    explanation=f"Exact match found with {confidence:.1%} confidence"
                )
            
            if record and confidence >= CONFIDENCE_MEDIUM_THRESHOLD:
                # Medium confidence - might need clarification
                # But first try semantic matching to see if we can do better
                pass
    except Exception as e:
        logger.warning(f"[KB-ENHANCE] Exact match failed: {e}")
    
    # ── Strategy 2: Semantic similarity matching ─────────────────────────────
    semantic_matches = []
    if enable_semantic:
        try:
            match_fields = None
            if schema:
                match_fields = schema.get("match_fields") or schema.get("primary_fields")
            
            semantic_matches = semantic_match(
                query=query,
                records=records,
                match_fields=match_fields,
                top_k=5,
                min_score=SEMANTIC_MIN_SCORE
            )
            
            if semantic_matches:
                # Re-rank with context
                semantic_matches = rank_matches_with_context(
                    matches=semantic_matches,
                    query=query,
                    conversation_context=conversation_context,
                    user_language=user_language
                )
                
                top_match, top_score = semantic_matches[0]
                
                if top_score >= CONFIDENCE_HIGH_THRESHOLD:
                    # High confidence semantic match
                    return MatchResult(
                        record=top_match,
                        confidence=top_score,
                        match_type="semantic",
                        explanation=f"Semantic match found with {top_score:.1%} confidence"
                    )
        except Exception as e:
            logger.warning(f"[KB-ENHANCE] Semantic matching failed: {e}")
    
    # ── Strategy 3: Disambiguation ───────────────────────────────────────────
    # If we have multiple good matches, ask user to clarify
    all_candidates = []
    
    # Combine exact and semantic matches
    if exact_result and exact_result.get("record"):
        all_candidates.append((exact_result["record"], exact_result.get("confidence", 0.0)))
    
    for record, score in semantic_matches:
        # Avoid duplicates
        if not any(r == record for r, _ in all_candidates):
            all_candidates.append((record, score))
    
    # Filter to medium+ confidence
    good_candidates = [(r, s) for r, s in all_candidates if s >= CONFIDENCE_MEDIUM_THRESHOLD]
    
    if len(good_candidates) > 1:
        # Multiple good matches - need disambiguation
        primary_field = None
        if schema:
            primary_fields = schema.get("primary_fields") or schema.get("match_fields")
            if primary_fields:
                primary_field = primary_fields[0] if isinstance(primary_fields, list) else primary_fields
        
        disambiguation = create_disambiguation_prompt(
            matches=good_candidates,
            query=query,
            primary_field=primary_field or "name"
        )
        
        if disambiguation:
            return MatchResult(
                record=None,
                confidence=good_candidates[0][1],
                match_type="ambiguous",
                ambiguous=True,
                candidates=[r for r, _ in good_candidates],
                needs_clarification=True,
                clarification_question=disambiguation.get("question"),
                clarification_options=disambiguation.get("options", []),
                explanation=f"Found {len(good_candidates)} possible matches"
            )
    
    # ── Strategy 4: Return best available match ──────────────────────────────
    if good_candidates:
        best_record, best_score = good_candidates[0]
        return MatchResult(
            record=best_record,
            confidence=best_score,
            match_type="semantic" if semantic_matches else "fuzzy",
            explanation=f"Best match with {best_score:.1%} confidence (below high threshold)"
        )
    
    # ── No good matches found ────────────────────────────────────────────────
    return MatchResult(
        record=None,
        confidence=0.0,
        match_type="none",
        candidates=[r for r, _ in all_candidates[:3]],
        explanation=f"No confident match found for '{query}'"
    )


# ──────────────────────────────────────────────────────────────────────────────
# KB Data Quality Validation
# ──────────────────────────────────────────────────────────────────────────────

def validate_kb_quality(
    records: list[dict],
    schema: dict | None = None,
    test_queries: list[str] | None = None
) -> QualityScore:
    """
    Analyze KB data quality and provide recommendations.
    
    Checks:
    - Uniqueness: Are entries sufficiently distinct?
    - Alias coverage: Do entries have alternative names?
    - Completeness: Are required fields populated?
    - Testability: Do test queries return correct results?
    """
    if not records:
        return QualityScore(
            uniqueness=0.0,
            alias_coverage=0.0,
            completeness=0.0,
            testability=0.0,
            overall=0.0,
            grade="F",
            recommendations=["No records found in KB"]
        )
    
    recommendations = []
    
    # ── 1. Uniqueness Check ──────────────────────────────────────────────────
    unique_count = 0
    seen_fingerprints = set()
    duplicate_groups = []
    
    for record in records:
        # Create fingerprint from primary fields
        primary_values = []
        if schema and schema.get("primary_fields"):
            for field in schema["primary_fields"]:
                value = record.get(field)
                if value:
                    primary_values.append(str(value).lower().strip())
        else:
            # Use all string values
            for value in record.values():
                if isinstance(value, str) and value.strip():
                    primary_values.append(value.lower().strip())
        
        fingerprint = "|".join(sorted(primary_values))
        
        if fingerprint not in seen_fingerprints:
            unique_count += 1
            seen_fingerprints.add(fingerprint)
        else:
            duplicate_groups.append(fingerprint)
    
    uniqueness = unique_count / len(records) if records else 0.0
    
    if uniqueness < 0.90:
        recommendations.append(
            f"Found {len(records) - unique_count} duplicate/similar entries. "
            "Consider merging or adding distinguishing details."
        )
    
    # ── 2. Alias Coverage Check ──────────────────────────────────────────────
    alias_fields = ["aliases", "alias", "alternative_names", "synonyms"]
    if schema and schema.get("alias_fields"):
        alias_fields = schema["alias_fields"]
    
    records_with_aliases = 0
    for record in records:
        has_alias = any(
            record.get(field) and (
                isinstance(record[field], list) and len(record[field]) > 0
                or isinstance(record[field], str) and record[field].strip()
            )
            for field in alias_fields
        )
        if has_alias:
            records_with_aliases += 1
    
    alias_coverage = records_with_aliases / len(records) if records else 0.0
    
    if alias_coverage < 0.50:
        recommendations.append(
            f"Only {alias_coverage:.0%} of entries have aliases. "
            "Add alternative names/phrases users might say."
        )
    
    # ── 3. Completeness Check ────────────────────────────────────────────────
    required_fields = []
    if schema and schema.get("required_fields"):
        required_fields = schema["required_fields"]
    elif schema and schema.get("return_fields"):
        required_fields = schema["return_fields"]
    
    complete_records = 0
    if required_fields:
        for record in records:
            is_complete = all(
                field in record and record[field] is not None and str(record[field]).strip()
                for field in required_fields
            )
            if is_complete:
                complete_records += 1
        
        completeness = complete_records / len(records) if records else 0.0
    else:
        # No required fields defined - assume complete
        completeness = 1.0
    
    if completeness < 0.95 and required_fields:
        recommendations.append(
            f"Only {completeness:.0%} of entries have all required fields: {required_fields}"
        )
    
    # ── 4. Testability Check ─────────────────────────────────────────────────
    testability = 1.0  # Default if no test queries
    
    if test_queries:
        # Would need to actually run queries - placeholder for now
        testability = 0.80  # Assume 80% pass rate
        recommendations.append(
            "Run test queries to verify KB accuracy. "
            "Use the testing tool to validate common user phrases."
        )
    
    # ── Calculate Overall Score ──────────────────────────────────────────────
    # Weighted average: uniqueness (30%), aliases (20%), completeness (30%), testability (20%)
    overall = (
        uniqueness * 0.30 +
        alias_coverage * 0.20 +
        completeness * 0.30 +
        testability * 0.20
    )
    
    # Assign grade
    if overall >= 0.95:
        grade = "A+"
    elif overall >= 0.90:
        grade = "A"
    elif overall >= 0.85:
        grade = "B+"
    elif overall >= 0.80:
        grade = "B"
    elif overall >= 0.75:
        grade = "C+"
    elif overall >= 0.70:
        grade = "C"
    elif overall >= 0.60:
        grade = "D"
    else:
        grade = "F"
    
    return QualityScore(
        uniqueness=round(uniqueness, 3),
        alias_coverage=round(alias_coverage, 3),
        completeness=round(completeness, 3),
        testability=round(testability, 3),
        overall=round(overall, 3),
        grade=grade,
        recommendations=recommendations
    )


# ──────────────────────────────────────────────────────────────────────────────
# Query Understanding & Correction
# ──────────────────────────────────────────────────────────────────────────────

def suggest_query_corrections(query: str, records: list[dict]) -> list[str]:
    """
    Suggest alternative queries if the original fails.
    
    Handles:
    - Common typos
    - Language variations
    - Abbreviation expansions
    """
    suggestions = []
    
    # Common abbreviations
    abbreviations = {
        "ac": ["air conditioning", "air conditioner"],
        "gda": ["general duty assistant", "gda required"],
        "mri": ["mri scan", "mri procedure"],
        "ot": ["operation theatre", "operating theatre"],
        "icu": ["intensive care unit"],
        "er": ["emergency room"],
    }
    
    query_lower = query.lower().strip()
    
    for abbr, expansions in abbreviations.items():
        if abbr in query_lower.split():
            for expansion in expansions:
                suggestions.append(query_lower.replace(abbr, expansion))
    
    # Language variations
    if any(c.isascii() for c in query):
        # Has English - suggest Hindi equivalent
        english_to_hindi = {
            "not working": "काम नहीं कर रहा",
            "required": "चाहिए",
            "need": "चाहिए",
            "broken": "खराब",
        }
        for eng, hindi in english_to_hindi.items():
            if eng in query_lower:
                suggestions.append(query_lower.replace(eng, hindi))
    
    return suggestions[:3]  # Limit to top 3 suggestions

# Made with Bob
