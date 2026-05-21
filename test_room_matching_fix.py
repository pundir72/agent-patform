#!/usr/bin/env python3
"""
Test room matching fix for MICU vs ICU issue.

Issue: User says "MICU 005" but system matches "ICU Nursing Station" 
because "ICU" is a substring of "MICU".

Fix: Use word boundary matching to prevent substring matches.
"""

import sys
import os

# Add livekit_agent to path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), 'livekit_agent'))

from structured_kb import _find_index_mention, _build_index, normalize_text

def test_room_matching():
    """Test that room matching correctly handles MICU vs ICU."""
    
    # Sample rooms from production
    rooms = [
        {
            "room_id": 2356,
            "room_number": "ICU Nursing Station",
            "hco_id": 21,
            "aliases": ["icu", "icu nursing"]
        },
        {
            "room_id": 2357,
            "room_number": "MICU005",
            "hco_id": 21,
            "aliases": ["micu 005", "micu double 0 5", "micu zero zero five"]
        },
        {
            "room_id": 2358,
            "room_number": "MICU007",
            "hco_id": 21,
            "aliases": ["micu 007", "micu double 0 7", "micu zero zero seven"]
        },
        {
            "room_id": 2359,
            "room_number": "HDU004",
            "hco_id": 21,
            "aliases": ["hdu 004", "hdu double 0 4"]
        }
    ]
    
    # Build index
    schema = {
        "match_fields": ["room_number"],
        "alias_fields": ["aliases"],
        "return_fields": ["room_id", "room_number", "hco_id"]
    }
    index = _build_index(rooms, schema)
    
    print("=" * 80)
    print("ROOM MATCHING FIX TEST - MICU vs ICU")
    print("=" * 80)
    print(f"\nTotal rooms: {len(rooms)}")
    print(f"Index entries: {len(index)}")
    
    # Test cases
    test_cases = [
        {
            "query": "MICU double 0 5",
            "expected_room": "MICU005",
            "should_not_match": "ICU Nursing Station"
        },
        {
            "query": "MICU 005",
            "expected_room": "MICU005",
            "should_not_match": "ICU Nursing Station"
        },
        {
            "query": "MICU005",
            "expected_room": "MICU005",
            "should_not_match": "ICU Nursing Station"
        },
        {
            "query": "ICU",
            "expected_room": "ICU Nursing Station",
            "should_not_match": "MICU005"
        },
        {
            "query": "ICU Nursing Station",
            "expected_room": "ICU Nursing Station",
            "should_not_match": "MICU005"
        },
        {
            "query": "MICU double 0 7",
            "expected_room": "MICU007",
            "should_not_match": "ICU Nursing Station"
        },
        {
            "query": "HDU 004",
            "expected_room": "HDU004",
            "should_not_match": "ICU Nursing Station"
        },
        {
            "query": "My room is MICU 005",
            "expected_room": "MICU005",
            "should_not_match": "ICU Nursing Station"
        }
    ]
    
    print("\n" + "=" * 80)
    print("TEST RESULTS")
    print("=" * 80)
    
    passed = 0
    failed = 0
    
    for i, test in enumerate(test_cases, 1):
        query = test["query"]
        expected = test["expected_room"]
        should_not = test["should_not_match"]
        
        print(f"\nTest {i}: '{query}'")
        print(f"  Expected: {expected}")
        
        result = _find_index_mention(query, index)
        
        if result:
            key, record = result
            matched_room = record.get("room_number", "Unknown")
            print(f"  Matched:  {matched_room} (via key: '{key}')")
            
            if matched_room == expected:
                print(f"  ✓ PASS - Correctly matched expected room")
                passed += 1
            elif matched_room == should_not:
                print(f"  ✗ FAIL - Incorrectly matched '{should_not}' (the bug!)")
                print(f"         This is the MICU/ICU substring matching bug")
                failed += 1
            else:
                print(f"  ✗ FAIL - Matched unexpected room")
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
        print("\n✓ All tests passed! The room matching fix is working correctly.")
        print("  'ICU' no longer matches within 'MICU' - word boundaries are respected!")
        return True
    else:
        print(f"\n✗ {failed} test(s) failed. The fix needs adjustment.")
        return False

if __name__ == "__main__":
    success = test_room_matching()
    sys.exit(0 if success else 1)

# Made with Bob
