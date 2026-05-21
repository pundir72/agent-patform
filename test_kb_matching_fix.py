#!/usr/bin/env python3
"""
Test KB matching fix for production issue.

Issue: User says "GDA required for patient MRI" but KB incorrectly matches 
"Not Met With Patient" service because of the word "not" in the query.

Fix: Enhanced word boundary matching in _find_index_mention() to prevent
partial word matches and filter out stopwords.
"""

import sys
import os

# Add livekit_agent to path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), 'livekit_agent'))

from structured_kb import _find_index_mention, _build_index, normalize_text

def test_kb_matching():
    """Test that KB matching correctly handles the production scenario."""
    
    # Sample services from production
    services = [
        {
            "service_id": "SRV001",
            "service_name": "GDA Required",
            "aliases": ["general duty assistant", "gda", "gda needed"]
        },
        {
            "service_id": "SRV002", 
            "service_name": "Not Met With Patient",
            "aliases": ["not met", "patient not met"]
        },
        {
            "service_id": "SRV003",
            "service_name": "MRI Scan Required",
            "aliases": ["mri", "mri scan", "mri needed"]
        },
        {
            "service_id": "SRV004",
            "service_name": "Wheelchair Required",
            "aliases": ["wheelchair", "wheelchair needed"]
        }
    ]
    
    # Build index
    schema = {
        "match_fields": ["service_name"],
        "alias_fields": ["aliases"],
        "return_fields": ["service_id", "service_name"]
    }
    index = _build_index(services, schema)
    
    print("=" * 80)
    print("KB MATCHING FIX TEST")
    print("=" * 80)
    print(f"\nTotal services: {len(services)}")
    print(f"Index entries: {len(index)}")
    print("\nIndex keys (first 20):")
    for i, key in enumerate(sorted(index.keys())[:20]):
        print(f"  {i+1}. '{key}'")
    
    # Test cases
    test_cases = [
        {
            "query": "GDA required for patient MRI",
            "expected_service": "GDA Required",
            "should_not_match": "Not Met With Patient"
        },
        {
            "query": "patient not met with doctor",
            "expected_service": "Not Met With Patient",
            "should_not_match": "GDA Required"
        },
        {
            "query": "need wheelchair for patient",
            "expected_service": "Wheelchair Required",
            "should_not_match": "Not Met With Patient"
        },
        {
            "query": "MRI scan required urgently",
            "expected_service": "MRI Scan Required",
            "should_not_match": "Not Met With Patient"
        },
        {
            "query": "GDA",
            "expected_service": "GDA Required",
            "should_not_match": "Not Met With Patient"
        }
    ]
    
    print("\n" + "=" * 80)
    print("TEST RESULTS")
    print("=" * 80)
    
    passed = 0
    failed = 0
    
    for i, test in enumerate(test_cases, 1):
        query = test["query"]
        expected = test["expected_service"]
        should_not = test["should_not_match"]
        
        print(f"\nTest {i}: '{query}'")
        print(f"  Expected: {expected}")
        
        result = _find_index_mention(query, index)
        
        if result:
            key, record = result
            matched_service = record.get("service_name", "Unknown")
            print(f"  Matched:  {matched_service} (via key: '{key}')")
            
            if matched_service == expected:
                print(f"  ✓ PASS - Correctly matched expected service")
                passed += 1
            elif matched_service == should_not:
                print(f"  ✗ FAIL - Incorrectly matched '{should_not}' (the bug!)")
                failed += 1
            else:
                print(f"  ✗ FAIL - Matched unexpected service")
                failed += 1
        else:
            print(f"  Matched:  None")
            if expected:
                print(f"  ✗ FAIL - Expected to match '{expected}' but got no match")
                failed += 1
            else:
                print(f"  ✓ PASS - Correctly returned no match")
                passed += 1
    
    print("\n" + "=" * 80)
    print(f"SUMMARY: {passed} passed, {failed} failed out of {len(test_cases)} tests")
    print("=" * 80)
    
    if failed == 0:
        print("\n✓ All tests passed! The KB matching fix is working correctly.")
        return True
    else:
        print(f"\n✗ {failed} test(s) failed. The fix needs adjustment.")
        return False

if __name__ == "__main__":
    success = test_kb_matching()
    sys.exit(0 if success else 1)

# Made with Bob
