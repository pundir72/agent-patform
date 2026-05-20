#!/usr/bin/env python3
"""
test_kb_enhancements.py
=======================
Comprehensive test suite for KB enhancements.

Tests:
1. Semantic similarity matching
2. Context-aware disambiguation
3. Multi-language support
4. Confidence scoring
5. Fallback strategies
6. KB quality validation

Usage:
    python test_kb_enhancements.py
"""

import json
import os
import sys
from pathlib import Path

# Add livekit_agent to path
sys.path.insert(0, str(Path(__file__).parent / "livekit_agent"))

def test_semantic_matching():
    """Test semantic similarity matching."""
    print("\n" + "="*70)
    print("TEST 1: Semantic Similarity Matching")
    print("="*70)
    
    try:
        from kb_enhancements import semantic_match
        
        # Sample KB records
        records = [
            {"service_name": "AC Not Working", "service_id": 1366},
            {"service_name": "Room Cleaning", "service_id": 1200},
            {"service_name": "GDA Required for Patient MRI", "service_id": 2380},
            {"service_name": "Patient Transfer on Wheelchair", "service_id": 1250},
        ]
        
        test_queries = [
            "air conditioner broken",
            "AC repair needed",
            "cleaning service",
            "GDA for MRI",
            "wheelchair transport"
        ]
        
        for query in test_queries:
            print(f"\nQuery: '{query}'")
            matches = semantic_match(
                query=query,
                records=records,
                match_fields=["service_name"],
                top_k=3,
                min_score=0.70
            )
            
            if matches:
                for record, score in matches:
                    print(f"  {score:.1%}: {record['service_name']}")
            else:
                print("  No matches found")
        
        print("\n✅ Semantic matching test completed")
        return True
        
    except ImportError as e:
        print(f"\n⚠️  Semantic matching not available: {e}")
        print("   Make sure OPENAI_API_KEY is set")
        return False
    except Exception as e:
        print(f"\n❌ Semantic matching test failed: {e}")
        return False


def test_disambiguation():
    """Test disambiguation system."""
    print("\n" + "="*70)
    print("TEST 2: Intelligent Disambiguation")
    print("="*70)
    
    try:
        from kb_enhancements import create_disambiguation_prompt
        
        # Multiple similar matches
        matches = [
            ({"service_name": "GDA Required for Patient MRI", "service_id": 2380}, 0.88),
            ({"service_name": "GDA Required for Patient Shifting", "service_id": 3087}, 0.85),
            ({"service_name": "GDA Required for Patient Transport", "service_id": 5488}, 0.82),
        ]
        
        result = create_disambiguation_prompt(
            matches=matches,
            query="GDA required",
            primary_field="service_name"
        )
        
        print(f"\nQuery: 'GDA required'")
        print(f"Needs clarification: {result.get('needs_clarification')}")
        print(f"\nQuestion: {result.get('question')}")
        print("\nOptions:")
        for opt in result.get('options', []):
            print(f"  {opt['number']}. {opt['text']} (confidence: {opt['confidence']:.1%})")
        
        print("\n✅ Disambiguation test completed")
        return True
        
    except Exception as e:
        print(f"\n❌ Disambiguation test failed: {e}")
        return False


def test_enhanced_lookup():
    """Test enhanced lookup with fallback strategies."""
    print("\n" + "="*70)
    print("TEST 3: Enhanced Lookup with Fallback")
    print("="*70)
    
    try:
        from kb_enhancements import enhanced_lookup
        from structured_kb import structured_lookup
        
        records = [
            {"service_name": "AC Not Working", "service_id": 1366},
            {"service_name": "Room Cleaning", "service_id": 1200},
            {"service_name": "GDA Required for Patient MRI", "service_id": 2380},
        ]
        
        # Wrapper for exact match
        def exact_match_fn(query, recs, schema=None, include_metadata=False):
            return structured_lookup(query, recs, None, schema, include_metadata)
        
        test_cases = [
            ("AC not working", "en"),  # Exact match
            ("air conditioner broken", "en"),  # Semantic match
            ("AC खराब है", "hi"),  # Hindi query
            ("GDA", "en"),  # Ambiguous
        ]
        
        for query, language in test_cases:
            print(f"\nQuery: '{query}' (language: {language})")
            
            result = enhanced_lookup(
                query=query,
                records=records,
                exact_match_fn=exact_match_fn,
                schema={"match_fields": ["service_name"]},
                user_language=language,
                enable_semantic=True
            )
            
            print(f"  Match type: {result.match_type}")
            print(f"  Confidence: {result.confidence:.1%}")
            if result.record:
                print(f"  Result: {result.record.get('service_name')}")
            if result.needs_clarification:
                print(f"  Needs clarification: Yes")
                print(f"  Options: {len(result.clarification_options)}")
            print(f"  Explanation: {result.explanation}")
        
        print("\n✅ Enhanced lookup test completed")
        return True
        
    except Exception as e:
        print(f"\n❌ Enhanced lookup test failed: {e}")
        import traceback
        traceback.print_exc()
        return False


def test_quality_validation():
    """Test KB quality validation."""
    print("\n" + "="*70)
    print("TEST 4: KB Quality Validation")
    print("="*70)
    
    try:
        from kb_enhancements import validate_kb_quality
        
        # Sample KB with quality issues
        records = [
            {"service_name": "AC Not Working", "service_id": 1366},
            {"service_name": "AC Not Working", "service_id": 1367},  # Duplicate
            {"service_name": "Room Cleaning", "service_id": 1200},
            {"service_name": "GDA Required", "service_id": 2380, "aliases": ["GDA", "general duty assistant"]},
            {"service_name": "Patient Transfer", "service_id": 1250},
            {"service_name": "Incomplete Entry"},  # Missing service_id
        ]
        
        quality = validate_kb_quality(
            records=records,
            schema={
                "primary_fields": ["service_name"],
                "required_fields": ["service_name", "service_id"],
                "alias_fields": ["aliases"]
            }
        )
        
        print(f"\nQuality Metrics:")
        print(f"  Overall Score: {quality.overall:.1%} (Grade: {quality.grade})")
        print(f"  Uniqueness: {quality.uniqueness:.1%}")
        print(f"  Alias Coverage: {quality.alias_coverage:.1%}")
        print(f"  Completeness: {quality.completeness:.1%}")
        print(f"  Testability: {quality.testability:.1%}")
        
        print(f"\nRecommendations:")
        for rec in quality.recommendations:
            print(f"  - {rec}")
        
        print("\n✅ Quality validation test completed")
        return True
        
    except Exception as e:
        print(f"\n❌ Quality validation test failed: {e}")
        return False


def test_context_ranking():
    """Test context-aware ranking."""
    print("\n" + "="*70)
    print("TEST 5: Context-Aware Ranking")
    print("="*70)
    
    try:
        from kb_enhancements import rank_matches_with_context
        
        matches = [
            ({"service_name": "GDA Required", "service_id": 2380}, 0.80),
            ({"service_name": "GDA Required for Patient MRI", "service_id": 16451}, 0.78),
            ({"service_name": "GDA Required for Patient Shifting", "service_id": 3087}, 0.76),
        ]
        
        # Test without context
        print("\nWithout context:")
        ranked = rank_matches_with_context(
            matches=matches,
            query="GDA required",
            conversation_context=None,
            user_language="en"
        )
        for record, score in ranked:
            print(f"  {score:.1%}: {record['service_name']}")
        
        # Test with MRI context
        print("\nWith MRI context:")
        ranked = rank_matches_with_context(
            matches=matches,
            query="GDA required",
            conversation_context=["User mentioned MRI scan", "Talking about medical procedure"],
            user_language="en"
        )
        for record, score in ranked:
            print(f"  {score:.1%}: {record['service_name']}")
        
        print("\n✅ Context ranking test completed")
        return True
        
    except Exception as e:
        print(f"\n❌ Context ranking test failed: {e}")
        return False


def test_multi_language():
    """Test multi-language support."""
    print("\n" + "="*70)
    print("TEST 6: Multi-Language Support")
    print("="*70)
    
    try:
        from kb_enhancements import suggest_query_corrections
        
        records = [
            {"service_name": "AC Not Working", "service_id": 1366},
            {"service_name": "Room Cleaning", "service_id": 1200},
        ]
        
        test_queries = [
            "AC not working",
            "AC काम नहीं कर रहा",
            "safai chahiye",
            "cleaning required"
        ]
        
        for query in test_queries:
            print(f"\nQuery: '{query}'")
            suggestions = suggest_query_corrections(query, records)
            if suggestions:
                print("  Suggestions:")
                for sug in suggestions:
                    print(f"    - {sug}")
            else:
                print("  No suggestions")
        
        print("\n✅ Multi-language test completed")
        return True
        
    except Exception as e:
        print(f"\n❌ Multi-language test failed: {e}")
        return False


def test_integration():
    """Test integration with structured_kb."""
    print("\n" + "="*70)
    print("TEST 7: Integration with Structured KB")
    print("="*70)
    
    try:
        from structured_kb import StructuredKBSession
        import tempfile
        import shutil
        
        # Create temp agent directory
        temp_dir = tempfile.mkdtemp()
        agent_id = "test-agent"
        
        # Create KB data
        kb_data = {
            "schema": {
                "match_fields": ["service_name"],
                "return_fields": ["service_name", "service_id"],
                "primary_fields": ["service_name"]
            },
            "records": [
                {"service_name": "AC Not Working", "service_id": 1366},
                {"service_name": "Room Cleaning", "service_id": 1200},
                {"service_name": "GDA Required for Patient MRI", "service_id": 2380},
            ]
        }
        
        # Save KB file
        kb_dir = Path(temp_dir) / "structured_kbs" / agent_id
        kb_dir.mkdir(parents=True, exist_ok=True)
        kb_file = kb_dir / "services.json"
        with open(kb_file, 'w') as f:
            json.dump(kb_data, f)
        
        # Override KB directory
        import structured_kb
        original_dir = structured_kb.STRUCTURED_KB_DIR
        structured_kb.STRUCTURED_KB_DIR = str(Path(temp_dir) / "structured_kbs")
        
        try:
            # Load KB
            kb_session = StructuredKBSession(agent_id)
            
            print(f"\nLoaded KBs: {kb_session.kb_names()}")
            print(f"Summary: {kb_session.summary()}")
            
            # Test standard lookup
            print("\nStandard lookup:")
            result = kb_session.lookup("services", "AC not working", use_enhancements=False)
            print(f"  Result: {result}")
            
            # Test enhanced lookup
            print("\nEnhanced lookup:")
            result = kb_session.lookup("services", "air conditioner broken", use_enhancements=True)
            print(f"  Result: {result}")
            
            # Test detailed lookup
            print("\nDetailed lookup:")
            detailed = kb_session.lookup_detailed("services", "GDA", use_enhancements=True)
            print(f"  Confidence: {detailed.get('confidence', 0):.1%}")
            print(f"  Match type: {detailed.get('match_type')}")
            print(f"  Needs clarification: {detailed.get('needs_clarification')}")
            
            print("\n✅ Integration test completed")
            return True
            
        finally:
            # Restore original directory
            structured_kb.STRUCTURED_KB_DIR = original_dir
            # Cleanup
            shutil.rmtree(temp_dir, ignore_errors=True)
        
    except Exception as e:
        print(f"\n❌ Integration test failed: {e}")
        import traceback
        traceback.print_exc()
        return False


def main():
    """Run all tests."""
    print("\n" + "="*70)
    print("KB ENHANCEMENTS TEST SUITE")
    print("="*70)
    
    # Check environment
    if not os.getenv("OPENAI_API_KEY"):
        print("\n⚠️  WARNING: OPENAI_API_KEY not set")
        print("   Semantic matching tests will be skipped")
    
    results = {
        "Semantic Matching": test_semantic_matching(),
        "Disambiguation": test_disambiguation(),
        "Enhanced Lookup": test_enhanced_lookup(),
        "Quality Validation": test_quality_validation(),
        "Context Ranking": test_context_ranking(),
        "Multi-Language": test_multi_language(),
        "Integration": test_integration(),
    }
    
    # Summary
    print("\n" + "="*70)
    print("TEST SUMMARY")
    print("="*70)
    
    passed = sum(1 for v in results.values() if v)
    total = len(results)
    
    for test_name, result in results.items():
        status = "✅ PASS" if result else "❌ FAIL"
        print(f"{status}: {test_name}")
    
    print(f"\nTotal: {passed}/{total} tests passed ({passed/total*100:.0f}%)")
    
    if passed == total:
        print("\n🎉 All tests passed!")
        return 0
    else:
        print(f"\n⚠️  {total - passed} test(s) failed")
        return 1


if __name__ == "__main__":
    sys.exit(main())

# Made with Bob
