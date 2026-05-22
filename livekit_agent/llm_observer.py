"""
LLM Observability Module — tracks every LLM call's latency, success/failure,
token usage, and optional hallucination scoring.  All data stored in local SQLite.
"""

import logging
import time
import threading

import database

logger = logging.getLogger("llm-observer")


def _save_async(obs: dict):
    """Save to SQLite in a background thread to avoid blocking the event loop."""
    def _write():
        try:
            database.save_llm_observation(obs)
            lat = obs.get("total_latency_ms")
            lat_str = f", latency={lat:.0f}ms" if lat else ""
            logger.info(f"[LLMObserver] Saved: model={obs.get('model')}, "
                        f"status={obs.get('status')}{lat_str}, "
                        f"in={obs.get('input_tokens')}, out={obs.get('output_tokens')}")
            
            # Track token usage for production pricing
            try:
                import pricing_production
                room_name = obs.get('room_name')
                input_tokens = obs.get('input_tokens')
                output_tokens = obs.get('output_tokens')
                
                if room_name and input_tokens and output_tokens:
                    calculator = pricing_production.get_cost_calculator(room_name)
                    if calculator:
                        calculator.add_llm_usage(input_tokens, output_tokens)
                        logger.debug(f"[PricingProd] Tracked LLM usage: {input_tokens} in, {output_tokens} out")
            except Exception as e:
                logger.debug(f"[PricingProd] Failed to track LLM usage: {e}")
                
        except Exception as e:
            logger.error(f"[LLMObserver] Failed to save observation: {e}")
    threading.Thread(target=_write, daemon=True).start()


class SessionObserver:
    """
    Attaches to an AgentSession to automatically track LLM observations.

    Uses multiple strategies to capture data:
      1. metrics_collected event: real TTFT, duration, token counts from SDK
      2. conversation_item_added: captures prompt/completion text + ChatMessage.metrics
      3. user_input_transcribed: tracks user speech transcripts
      4. error event: captures errors
    """

    def __init__(self, session, config: dict, room_name: str):
        self.session = session
        self.config = config
        self.room_name = room_name
        self.agent_id = config.get("id", "")
        self.agent_name = config.get("name", "")
        self.model = config.get("llm_model", "")
        self.provider = config.get("llm_provider", "")
        self._last_user_input = ""
        self._last_agent_reply = ""
        self._turn_count = 0
        self._user_speech_end_time: float | None = None
        self._metrics_received_for_turn = False
        self._attach_events()
        logger.info(f"[SessionObserver] Attached for room={room_name}, "
                    f"agent={self.agent_name}, model={self.model}")

    def _attach_events(self):
        """Hook into session events for automatic tracking."""

        @self.session.on("user_input_transcribed")
        def on_user_input(ev):
            try:
                if ev.is_final and ev.transcript:
                    self._last_user_input = ev.transcript
                    self._user_speech_end_time = time.perf_counter()
                    self._turn_count += 1
                    self._metrics_received_for_turn = False
                    logger.info(f"[SessionObserver] User input #{self._turn_count}: "
                                f"{ev.transcript[:80]}")
            except Exception as e:
                logger.error(f"[SessionObserver] user_input error: {e}")

        @self.session.on("conversation_item_added")
        def on_conversation_item(ev):
            try:
                item = ev.item
                role = getattr(item, "role", "unknown")

                if role == "assistant":
                    text = ""
                    tc = item.text_content
                    if tc:
                        text = tc
                    else:
                        for c in (item.content or []):
                            if isinstance(c, str):
                                text += c

                    if text:
                        self._last_agent_reply = text
                        logger.info(f"[SessionObserver] Agent reply ({len(text)} chars): "
                                    f"{text[:80]}")

                    # Use ChatMessage.metrics as a fallback source of timing data
                    msg_metrics = getattr(item, "metrics", None)
                    if msg_metrics and text and not self._metrics_received_for_turn:
                        e2e = msg_metrics.get("e2e_latency")
                        llm_ttft = msg_metrics.get("llm_node_ttft")
                        if e2e or llm_ttft:
                            logger.info(f"[SessionObserver] ChatMessage metrics: "
                                        f"e2e={e2e}, llm_ttft={llm_ttft}")
                            self._record_from_chat_metrics(text, msg_metrics)

                elif role == "user":
                    tc = item.text_content
                    if tc:
                        self._last_user_input = tc

            except Exception as e:
                logger.error(f"[SessionObserver] conversation_item error: {e}")

        @self.session.on("metrics_collected")
        def on_metrics(ev):
            try:
                m = ev.metrics
                metric_type = getattr(m, "type", "unknown")

                if metric_type in ("vad_metrics", "eou_metrics"):
                    logger.debug(f"[SessionObserver] Metrics event: type={metric_type}")
                    return

                if metric_type in ("llm_metrics", "realtime_model_metrics"):
                    self._record_llm_metrics(m, metric_type)
                    self._metrics_received_for_turn = True
                elif metric_type == "stt_metrics":
                    duration = getattr(m, 'duration', 0)
                    logger.info(f"[SessionObserver] STT: duration={duration}s")
                    # Track STT usage for production pricing
                    try:
                        import pricing_production
                        calculator = pricing_production.get_cost_calculator(self.room_name)
                        if calculator and duration:
                            calculator.add_stt_usage(duration)
                            logger.debug(f"[PricingProd] Tracked STT usage: {duration}s")
                    except Exception as e:
                        logger.debug(f"[PricingProd] Failed to track STT usage: {e}")
                        
                elif metric_type == "tts_metrics":
                    duration = getattr(m, 'duration', 0)
                    ttfb = getattr(m, 'ttfb', 0)
                    logger.info(f"[SessionObserver] TTS: duration={duration}s, ttfb={ttfb}s")
                    # Track TTS usage for production pricing (audio duration in seconds)
                    try:
                        import pricing_production
                        calculator = pricing_production.get_cost_calculator(self.room_name)
                        if calculator and duration:
                            calculator.add_tts_usage(duration)
                            logger.debug(f"[PricingProd] Tracked TTS usage: {duration}s audio")
                    except Exception as e:
                        logger.debug(f"[PricingProd] Failed to track TTS usage: {e}")
                else:
                    logger.info(f"[SessionObserver] Metrics event: type={metric_type}")
            except Exception as e:
                logger.error(f"[SessionObserver] metrics error: {e}")

        @self.session.on("error")
        def on_error(ev):
            try:
                error_msg = str(getattr(ev, "error", ev))[:2000]
                logger.warning(f"[SessionObserver] Session error: {error_msg}")
                obs = {
                    "run_id": self.room_name,
                    "agent_id": self.agent_id,
                    "agent_name": self.agent_name,
                    "room_name": self.room_name,
                    "model": self.model,
                    "provider": self.provider,
                    "role": "assistant",
                    "prompt": self._last_user_input[:4000] if self._last_user_input else None,
                    "completion": None,
                    "status": "error",
                    "error_message": error_msg,
                    "ttft_ms": None,
                    "total_latency_ms": None,
                    "input_tokens": None,
                    "output_tokens": None,
                    "hallucination_score": None,
                    "hallucination_reason": None,
                    "sequence_id": self._turn_count,
                }
                _save_async(obs)
            except Exception as e:
                logger.error(f"[SessionObserver] error handler failed: {e}")

        @self.session.on("close")
        def on_close(ev):
            try:
                # If there's a pending agent reply that wasn't captured by metrics,
                # record it now as a fallback
                if self._last_agent_reply and not self._metrics_received_for_turn:
                    logger.info("[SessionObserver] Session closing — saving pending observation")
                    latency_ms = None
                    if self._user_speech_end_time:
                        latency_ms = (time.perf_counter() - self._user_speech_end_time) * 1000

                    obs = {
                        "run_id": self.room_name,
                        "agent_id": self.agent_id,
                        "agent_name": self.agent_name,
                        "room_name": self.room_name,
                        "model": self.model,
                        "provider": self.provider,
                        "role": "assistant",
                        "prompt": self._last_user_input[:4000] if self._last_user_input else None,
                        "completion": self._last_agent_reply[:4000],
                        "status": "success",
                        "error_message": None,
                        "ttft_ms": None,
                        "total_latency_ms": latency_ms,
                        "input_tokens": len(self._last_user_input) // 4 if self._last_user_input else None,
                        "output_tokens": len(self._last_agent_reply) // 4 if self._last_agent_reply else None,
                        "hallucination_score": None,
                        "hallucination_reason": None,
                        "sequence_id": self._turn_count,
                    }
                    _save_async(obs)
            except Exception as e:
                logger.error(f"[SessionObserver] close handler error: {e}")

    def _record_from_chat_metrics(self, completion: str, msg_metrics: dict):
        """Record an observation from ChatMessage.metrics (fallback when SDK metrics don't fire)."""
        e2e_ms = None
        ttft_ms = None
        e2e = msg_metrics.get("e2e_latency")
        llm_ttft = msg_metrics.get("llm_node_ttft")
        if e2e:
            e2e_ms = e2e * 1000
        if llm_ttft:
            ttft_ms = llm_ttft * 1000

        # Estimate tokens from text
        input_tokens = len(self._last_user_input) // 4 if self._last_user_input else None
        output_tokens = len(completion) // 4 if completion else None

        obs = {
            "run_id": self.room_name,
            "agent_id": self.agent_id,
            "agent_name": self.agent_name,
            "room_name": self.room_name,
            "model": self.model,
            "provider": self.provider,
            "role": "assistant",
            "prompt": self._last_user_input[:4000] if self._last_user_input else None,
            "completion": completion[:4000] if completion else None,
            "status": "success",
            "error_message": None,
            "ttft_ms": ttft_ms,
            "total_latency_ms": e2e_ms,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "hallucination_score": None,
            "hallucination_reason": None,
            "sequence_id": self._turn_count,
        }
        _save_async(obs)
        self._last_agent_reply = ""

    def _record_llm_metrics(self, m, metric_type: str):
        """Record an observation from SDK metrics_collected event."""
        ttft_ms = None
        total_latency_ms = None
        input_tokens = None
        output_tokens = None
        model_name = self.model

        if metric_type == "llm_metrics":
            ttft_ms = m.ttft * 1000 if m.ttft else None
            total_latency_ms = m.duration * 1000 if m.duration else None
            input_tokens = m.prompt_tokens
            output_tokens = m.completion_tokens

        elif metric_type == "realtime_model_metrics":
            ttft_ms = m.ttft * 1000 if m.ttft and m.ttft > 0 else None
            total_latency_ms = m.duration * 1000 if m.duration else None
            input_tokens = m.input_tokens
            output_tokens = m.output_tokens

        label = getattr(m, "label", "")
        if label:
            model_name = label

        obs = {
            "run_id": self.room_name,
            "agent_id": self.agent_id,
            "agent_name": self.agent_name,
            "room_name": self.room_name,
            "model": model_name,
            "provider": self.provider,
            "role": "assistant",
            "prompt": self._last_user_input[:4000] if self._last_user_input else None,
            "completion": self._last_agent_reply[:4000] if self._last_agent_reply else None,
            "status": "success",
            "error_message": None,
            "ttft_ms": ttft_ms,
            "total_latency_ms": total_latency_ms,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "hallucination_score": None,
            "hallucination_reason": None,
            "sequence_id": self._turn_count,
        }

        logger.info(f"[SessionObserver] Recording LLM: model={model_name}, "
                    f"ttft={ttft_ms}, latency={total_latency_ms}, "
                    f"in={input_tokens}, out={output_tokens}")

        _save_async(obs)
        self._last_agent_reply = ""
