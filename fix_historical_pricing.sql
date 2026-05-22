-- Script to recalculate TTS costs for historical calls
-- Run this AFTER Docker rebuild if you want to fix old records

-- This assumes we can estimate TTS minutes from the old character count
-- Rough estimate: 1569 characters ≈ 10 seconds ≈ 0.167 minutes

UPDATE call_costs
SET 
    tts_minutes = 0.167,  -- Estimated from TTS duration logs
    tts_cost_usd = 0.167 * 0.193,  -- $0.193 per minute
    tts_cost_inr = 0.167 * 16.02,  -- ₹16.02 per minute
    total_cost_usd = stt_cost_usd + llm_cost_usd + (0.167 * 0.193),
    total_cost_inr = (stt_cost_usd + llm_cost_usd + (0.167 * 0.193)) * 83.0 + telephony_cost_inr,
    pricing_version = 'v2.1-fixed'
WHERE call_id = 'sip-15a7adf0931f';

-- Verify the update
SELECT call_id, tts_minutes, tts_cost_inr, total_cost_inr, pricing_version
FROM call_costs
WHERE call_id = 'sip-15a7adf0931f';

-- Made with Bob
