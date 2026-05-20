"""Plivo WebSocket Bridge.

Implements the Plivo Media Streams bidirectional WebSocket protocol:
  start → media* → stop
  (outbound: playAudio, clearAudio)

Audio format: mu-law 8 kHz mono, base64-encoded.

Reuses StandardPipeline / RealtimePipeline from ivr_bridge.
"""

import asyncio
import audioop
import base64
import json
import logging
import os
import time
import urllib.parse
import uuid
import wave
from datetime import datetime, timezone

import numpy as np

from fastapi import WebSocket
from starlette.websockets import WebSocketDisconnect

import database
from ivr_bridge import AudioResampler, StandardPipeline, RealtimePipeline, get_http_client, OPENAI_API_KEY

logger = logging.getLogger("plivo-bridge")
logger.setLevel(logging.DEBUG)
_handler = logging.StreamHandler()
_handler.setLevel(logging.DEBUG)
_handler.setFormatter(
    logging.Formatter("%(asctime)s [%(name)s] %(levelname)s %(message)s", datefmt="%H:%M:%S")
)
logger.addHandler(_handler)

# Force the ivr-bridge logger (used by StandardPipeline) to be visible in docker.
# Uvicorn's logging config silences it by removing root-level handlers or raising
# the root level to WARNING. We attach the same StreamHandler directly so that
# all STT/LLM/TTS events from StandardPipeline appear in docker logs.
_ivr_logger = logging.getLogger("ivr-bridge")
_ivr_logger.setLevel(logging.DEBUG)
_ivr_logger.addHandler(_handler)
_ivr_logger.propagate = False  # avoid double-printing if root handler is present


class PlivoCallSession:
    """Manages a single Plivo phone call via Media Streams WebSocket.

    Duck-typed to match IVRCallSession interface so StandardPipeline / RealtimePipeline
    work unchanged.

    Required attributes: call_id, config, is_agent_speaking, _cancel_tts,
                         transcript_log, _agent_speech_end_time, _last_user_speech_time
    Required methods: _send_audio_to_ivr(), _send_clear(), _end_call()
    """

    # FIX #12: Respect the per-preset use_realtime flag (same logic as IVRCallSession).
    # Previously Plivo always used realtime for any openai provider, ignoring
    # planters-01's explicit use_realtime=False setting.

    # FIX #3 (Plivo): 2 chunks = 40ms — same as IVR bridge fix.
    BUFFER_SIZE = 2

    # Cap recording buffers to avoid unbounded RAM usage on long calls.
    # At 8kHz/16-bit mono, 60 MB ≈ 60 minutes of audio per track.
    MAX_RECORDING_BYTES = 60 * 1024 * 1024

    def __init__(self, websocket: WebSocket, agent_config: dict):
        self.ws = websocket
        self.config = agent_config
        self.call_id = str(uuid.uuid4())[:12]
        self.stream_id: str | None = None
        self.plivo_call_id: str | None = None
        self._transferred: bool = False

        self._media_buf: list[bytes] = []
        self._chunk_count = 0
        self._running = True
        self._cancel_tts = asyncio.Event()
        self.is_agent_speaking = False
        # FIX #18: IVRCallSession attributes that StandardPipeline reads must exist here too.
        self._agent_speech_end_time: float = 0.0
        self._last_user_speech_time: float = time.monotonic()
        self.transcript_log: list[dict] = []
        self.call_start: datetime | None = None
        self.pipeline: StandardPipeline | RealtimePipeline | None = None

        # ECHO SUPPRESSION: Plivo echoes our own TTS back as inbound audio.
        # _echo_suppress_until = monotonic time until which ALL inbound audio is
        # treated as echo and dropped. Updated every time we send TTS audio.
        # _tts_audio_duration_s tracks how long the current TTS chunk plays so we
        # can estimate the correct suppression window dynamically.
        self._echo_suppress_until: float = 0.0
        self._tts_total_bytes_sent: int = 0  # bytes of mulaw sent in current TTS turn
        self._is_outbound: bool = False  # True for outbound calls (no echo from Plivo)

        # Recording buffers: list of (offset_samples, pcm_bytes) tuples.
        # offset_samples is relative to _recording_start so chunks can be
        # placed at the correct position in the final mixed WAV.
        self._user_audio_chunks: list[tuple[int, bytes]] = []
        self._agent_audio_chunks: list[tuple[int, bytes]] = []
        self._user_recording_bytes: int = 0
        self._agent_recording_bytes: int = 0
        # Set at session start so BOTH agent and user tracks share the same
        # time reference. Previously set lazily on first audio which caused
        # the agent welcome message and user responses to have misaligned
        # offsets — making the recording sound like bot answered before user spoke.
        self._recording_start: float = time.monotonic()
        # Recording: turn-level accumulator.
        # _turn_pcm collects ALL agent PCM across an entire LLM turn (multiple
        # ElevenLabs HTTP chunks / _send_audio_to_ivr calls).
        # _turn_start_samples is set ONCE when the turn begins (is_agent_speaking
        # transitions False→True) so EL inter-chunk latency never becomes silence.
        # On turn end, one (offset, blob) entry is saved to _agent_audio_chunks.
        self._turn_pcm: bytearray = bytearray()
        self._turn_start_samples: int | None = None  # None = no turn in progress

        # User utterance accumulator — sequential append avoids asyncio-queue
        # delay corrupting wall-clock offsets (packets queue while LLM/TTS runs).
        # PLC (Packet Loss Concealment): Plivo VAD sends exact-zero packets between
        # speech bursts (60-80ms gaps). We fade out gracefully instead of recording
        # hard zeros so the recording sounds natural.
        self._user_utt_pcm: bytearray = bytearray()
        self._user_utt_start: int | None = None
        self._user_in_speech: bool = False
        self._user_plc_buf: bytes = b''       # last real audio frame for fade-out
        self._user_silence_frames: int = 0    # consecutive silence frames since speech

        # DTMF collection state
        self._dtmf_mode: bool = False
        self._dtmf_digits: str = ""
        self._dtmf_callback = None  # async callable to invoke when number complete

        # Transfer state
        self._transfer_to: str = ""

        # Audio output buffer — accumulate PCM before converting + sending.
        # Sends when: (a) >= 8000 bytes (5 × 1600, ≈500ms), OR
        #             (b) >40ms since last send (prevents audio sticking in buffer),
        #             OR (c) flush=True at sentence end.
        self._pcm_out_buf: bytearray = bytearray()
        self._last_audio_send_time: float = 0.0

    async def run(self) -> None:
        self.call_start = datetime.now(timezone.utc)
        logger.info(f"[Plivo:{self.call_id}] Session started for agent '{self.config.get('name')}'")
        try:
            await self._receive_loop()
        except WebSocketDisconnect:
            logger.info(f"[Plivo:{self.call_id}] WebSocket disconnected")
        except Exception as e:
            logger.error(f"[Plivo:{self.call_id}] Session error: {e}", exc_info=True)
        finally:
            await self._cleanup()

    async def _receive_loop(self) -> None:
        while self._running:
            try:
                raw = await self.ws.receive_text()
            except WebSocketDisconnect:
                break
            except Exception as e:
                logger.info(f"[Plivo:{self.call_id}] Receive error: {e}")
                break

            try:
                packet = json.loads(raw)
            except json.JSONDecodeError:
                logger.warning(f"[Plivo:{self.call_id}] Non-JSON message: {raw[:100]}")
                continue

            event = packet.get("event")
            if event == "start":
                await self._handle_start(packet)
            elif event == "media":
                await self._handle_media(packet)
            elif event == "dtmf":
                await self._handle_dtmf(packet)
            elif event == "stop":
                logger.info(f"[Plivo:{self.call_id}] Stop event received")
                self._running = False
            elif event == "checkpoint":
                logger.debug(f"[Plivo:{self.call_id}] Checkpoint: {packet}")
            else:
                logger.info(f"[Plivo:{self.call_id}] Unknown event: {event} — {raw[:200]}")

    async def _handle_dtmf(self, packet: dict) -> None:
        digit = packet.get("dtmf", {}).get("digit", "")
        if not digit or not self._dtmf_mode:
            return

        if digit == "#":
            number = self._dtmf_digits.strip()
            logger.info(f"[Plivo:{self.call_id}] DTMF complete: {number}")
            self._dtmf_mode = False
            if self._dtmf_callback:
                await self._dtmf_callback(number)
            return

        if digit == "*":
            self._dtmf_digits = ""
            if self.pipeline:
                await self.pipeline.say("Number clear हो गया। Please फिर से enter करें, और # दबाएं जब हो जाए।")
            return

        self._dtmf_digits += digit
        logger.info(f"[Plivo:{self.call_id}] DTMF digit: {digit}, so far: {self._dtmf_digits}")

        if len(self._dtmf_digits) == 10:
            number = self._dtmf_digits
            logger.info(f"[Plivo:{self.call_id}] DTMF auto-complete: {number}")
            self._dtmf_mode = False
            if self._dtmf_callback:
                await self._dtmf_callback(number)

    async def start_dtmf_collection(self, callback) -> None:
        """Switch to DTMF mode. Agent stops processing STT until number is received."""
        self._dtmf_digits = ""
        self._dtmf_mode = True
        self._dtmf_callback = callback
        logger.info(f"[Plivo:{self.call_id}] DTMF mode activated")

    async def _handle_start(self, packet: dict) -> None:
        start = packet.get("start", {})
        self.plivo_call_id = start.get("callId", "")
        self.stream_id = start.get("streamId", "")
        # Outbound calls: Plivo only streams called party audio (tracks=["inbound"])
        # — no TTS echo is sent back, so echo gate must be disabled.
        tracks = start.get("tracks", [])
        self._is_outbound = (tracks == ["inbound"])
        if self._is_outbound:
            logger.info(f"[Plivo:{self.call_id}] Outbound call — echo gate disabled")
        self.caller_phone = start.get("from") or start.get("callFrom") or start.get("from_number") or None
        logger.info(
            f"[Plivo:{self.call_id}] Start: callId={self.plivo_call_id!r} "
            f"streamId={self.stream_id!r} full_packet={json.dumps(packet)[:500]}"
        )

        try:
            # FIX #12: Mirror IVRCallSession._init_pipeline() logic exactly.
            # Respect the per-preset use_realtime flag so planters-01
            # (use_realtime=False) always goes through StandardPipeline.
            llm_provider = self.config.get("llm_provider", "openai")
            pipeline_type = self.config.get("pipeline_type", "standard")
            if pipeline_type == "realtime":
                use_realtime = True
            elif pipeline_type == "standard":
                use_realtime = False
            else:
                use_realtime = (
                    llm_provider == "openai"
                    and self.config.get("use_realtime", False)
                )

            logger.info(
                f"[Plivo:{self.call_id}] Initializing pipeline: "
                f"llm_provider={llm_provider}, use_realtime={use_realtime}"
            )

            if use_realtime:
                self.pipeline = RealtimePipeline(self)
                logger.info(f"[Plivo:{self.call_id}] Pipeline: realtime (OpenAI Realtime API)")
            else:
                self.pipeline = StandardPipeline(self)
                logger.info(f"[Plivo:{self.call_id}] Pipeline: standard")

            logger.info(f"[Plivo:{self.call_id}] Calling pipeline.start()...")
            await self.pipeline.start()
            logger.info(f"[Plivo:{self.call_id}] ✓ Pipeline started")

            # Run welcome as a background task so _receive_loop keeps draining
            # Plivo's inbound packets — blocking here for 2-6s caused Plivo to
            # pile up unread packets and sometimes close the WebSocket.
            # Echo suppression in _handle_media drops any inbound audio that
            # arrives while the welcome is still playing.
            asyncio.create_task(self._send_welcome())
            asyncio.create_task(self._silence_watchdog())

        except Exception as e:
            logger.error(
                f"[Plivo:{self.call_id}] ✗ CRITICAL: Failed to initialize pipeline: {e}",
                exc_info=True,
            )

    async def _handle_media(self, packet: dict) -> None:
        media = packet.get("media", {})
        payload = media.get("payload", "")
        if not payload:
            return

        if not hasattr(self, '_first_media_logged'):
            logger.info(
                f"[Plivo:{self.call_id}] First media packet received, payload length: {len(payload)}"
            )
            self._first_media_logged = True

        mulaw_bytes = base64.b64decode(payload)
        pcm_bytes = audioop.ulaw2lin(mulaw_bytes, 2)
        now = time.monotonic()

        # ECHO GATE: Drop inbound audio during the echo suppression window.
        # Outbound calls: Plivo only streams called party audio — no TTS echo.
        if not self._is_outbound and now < self._echo_suppress_until:
            if not getattr(self, '_echo_gate_logged', False):
                logger.debug(
                    f"[Plivo:{self.call_id}] Echo gate active, "
                    f"suppressing for {self._echo_suppress_until - now:.1f}s more"
                )
                self._echo_gate_logged = True
            return
        if getattr(self, '_echo_gate_logged', False):
            logger.info(f"[Plivo:{self.call_id}] Echo gate expired — now accepting user audio")
            self._echo_gate_logged = False

        # _recording_start is now set in __init__ — no lazy init needed here.

        # ── User recording: utterance accumulator + PLC ────────────────────
        # Problem 1: Per-packet wall-clock offsets produce gaps because asyncio
        #   queues packets while LLM/TTS runs — time.monotonic() at processing
        #   time >> real arrival time → 100s of silence in recording.
        # Problem 2: Plivo VAD/CNG sends exact-zero packets (60-80ms) between
        #   speech bursts — recording faithfully captures these as hard cuts.
        #
        # Fix: utterance-level accumulator (no per-packet offsets) + PLC fade.
        # PLC_HANGOVER: how many consecutive silence frames to fade out before
        # treating as real silence and flushing the utterance.
        PLC_HANGOVER = 6   # 6 × 20ms = 120ms — covers Plivo's 60-80ms CNG gaps

        pkt_rms = np.sqrt(np.mean(
            np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32)**2
        ))
        is_speech = pkt_rms > 100  # Plivo speech packets are 400-2600 RMS

        if is_speech:
            self._user_silence_frames = 0
            self._last_user_speech_time = now  # reset watchdog on real user speech
            if not self._user_in_speech:
                # New utterance — record wall-clock start once
                self._user_in_speech = True
                self._user_utt_pcm = bytearray()
                self._user_utt_start = int((now - self._recording_start) * 8000)
            self._user_utt_pcm.extend(pcm_bytes)
            self._user_plc_buf = pcm_bytes  # keep last real frame for fade-out
        else:
            if self._user_in_speech:
                self._user_silence_frames += 1
                if self._user_silence_frames <= PLC_HANGOVER:
                    # Within hangover: apply fade-out PLC instead of hard zero.
                    # Linear fade from last real frame to silence over hangover.
                    if self._user_plc_buf:
                        fade = max(0.0, 1.0 - self._user_silence_frames / PLC_HANGOVER)
                        last = np.frombuffer(self._user_plc_buf, dtype=np.int16).astype(np.float32)
                        plc = (last * fade).astype(np.int16).tobytes()
                        self._user_utt_pcm.extend(plc)
                else:
                    # Real silence — flush utterance to recording
                    self._user_in_speech = False
                    self._user_silence_frames = 0
                    if self._user_utt_pcm and self._user_recording_bytes < self.MAX_RECORDING_BYTES:
                        self._user_audio_chunks.append(
                            (self._user_utt_start or 0, bytes(self._user_utt_pcm))
                        )
                        self._user_recording_bytes += len(self._user_utt_pcm)
                    self._user_utt_pcm = bytearray()
                    self._user_utt_start = None
                    self._user_plc_buf = b''
        # ──────────────────────────────────────────────────────────────────

        self._media_buf.append(pcm_bytes)
        self._chunk_count += 1
        if self._chunk_count >= self.BUFFER_SIZE:
            merged = b"".join(self._media_buf)
            self._media_buf = []
            self._chunk_count = 0
            if self.pipeline:
                # Log periodically so we can confirm audio reaches the pipeline.
                # Uses plivo-bridge logger (visible in docker) since ivr-bridge
                # logger is silenced by uvicorn's logging config.
                if not hasattr(self, '_pipeline_send_count'):
                    self._pipeline_send_count = 0
                self._pipeline_send_count += 1
                if self._pipeline_send_count % 100 == 1:
                    rms_check = int((sum(s * s for s in __import__('array').array('h', merged)) / max(len(merged) // 2, 1)) ** 0.5)
                    logger.debug(
                        f"[Plivo:{self.call_id}] → pipeline.send_audio #{self._pipeline_send_count} "
                        f"rms={rms_check} is_agent_speaking={self.is_agent_speaking}"
                    )
                async def _safe_send(data: bytes, cid: str = self.call_id) -> None:
                    try:
                        await self.pipeline.send_audio(data)
                    except Exception as _e:
                        logger.error(f"[Plivo:{cid}] pipeline.send_audio CRASHED: {_e}", exc_info=True)
                asyncio.create_task(_safe_send(merged))
            else:
                logger.error(f"[Plivo:{self.call_id}] Pipeline not initialized!")

    async def _send_audio_to_ivr(
        self, pcm_8k: bytes = b"", skip_dsp: bool = False, flush: bool = False
    ) -> None:
        """Buffer PCM, convert to mu-law, and send to Plivo in batched bursts.

        Accumulates 6 × 1600-byte PCM batches (≈600ms) before sending, reducing
        WebSocket message rate and eliminating inter-chunk jitter.
        Pass flush=True to drain the buffer immediately at sentence end.

        FIX #13: DSP inner loop is fully vectorised via numpy.
        """
        if not self._running:
            return

        # Add incoming PCM to buffer (set turn-start timestamp on first arrival)
        if pcm_8k:
            if self._turn_start_samples is None:
                self._turn_start_samples = int(
                    (time.monotonic() - self._recording_start) * 8000
                )
            self._pcm_out_buf.extend(pcm_8k)

        _now = time.monotonic()
        # Send when: flush requested, buffer >= 5 chunks (≈500ms), OR 40ms timeout
        should_send = (
            flush
            or len(self._pcm_out_buf) >= 8000
            or (_now - self._last_audio_send_time) > 0.04
        )

        if not should_send or not self._pcm_out_buf:
            return

        # On barge-in, discard buffered audio rather than playing it
        if self._cancel_tts.is_set():
            self._pcm_out_buf.clear()
            return

        # Snapshot + clear before any async work to prevent double-sends
        pcm_8k = bytes(self._pcm_out_buf)
        self._pcm_out_buf.clear()
        self._last_audio_send_time = _now

        try:
            processed_pcm = self._process_telephony_audio(pcm_8k) if not skip_dsp else pcm_8k
            if not processed_pcm:
                logger.error(f"[Plivo:{self.call_id}] ✗ DSP returned empty buffer")
                return

            mulaw_audio = audioop.lin2ulaw(processed_pcm, 2)

            PCM_CHUNK   = 320  # 20ms @ 8kHz 16-bit = 320 bytes PCM
            MULAW_CHUNK = 160  # 20ms @ 8kHz mu-law = 160 bytes
            chunks_sent = 0

            # _turn_start_samples is set when first bytes enter buffer (above)

            for i in range(0, len(mulaw_audio), MULAW_CHUNK):
                if self._cancel_tts.is_set():
                    logger.info(f"[Plivo:{self.call_id}] TTS cancelled mid-send at chunk {chunks_sent}")
                    break

                chunk = mulaw_audio[i: i + MULAW_CHUNK]
                if len(chunk) < MULAW_CHUNK:
                    chunk = chunk + b"\xff" * (MULAW_CHUNK - len(chunk))

                b64 = base64.b64encode(chunk).decode()
                sent_ok = False
                try:
                    await self.ws.send_text(json.dumps({
                        "event": "playAudio",
                        "media": {
                            "contentType": "audio/x-mulaw",
                            "sampleRate": 8000,
                            "payload": b64,
                        },
                    }))
                    chunks_sent += 1
                    sent_ok = True
                except Exception as e:
                    err_str = str(e)
                    if any(tok in err_str for tok in ("websocket.close", "already completed", "after sending")):
                        self._running = False
                        return  # Silent exit — WebSocket already closed
                    logger.error(f"[Plivo:{self.call_id}] ✗ Error sending chunk {chunks_sent}: {e}")
                    break

                # Accumulate into turn buffer — only actually-sent chunks
                if sent_ok:
                    pcm_chunk = processed_pcm[i * 2 : i * 2 + PCM_CHUNK]
                    if pcm_chunk:
                        self._turn_pcm.extend(pcm_chunk)
            # (turn buffer is flushed in end_agent_turn() called by _synthesize)

            # Only log occasionally — per-chunk logging floods stdout during TTS
            if not hasattr(self, '_tts_log_counter'):
                self._tts_log_counter = 0
            self._tts_log_counter += 1
            if self._tts_log_counter % 20 == 1:
                logger.debug(f"[Plivo:{self.call_id}] TTS streaming... ({chunks_sent} chunks/call)")
            # Update agent speech-end timestamp for VAD cooldown.
            # NOTE: We do NOT reset _last_user_speech_time here — that would
            # restart the silence watchdog countdown after every agent sentence,
            # causing premature hangups when the agent speaks long turns.
            # _last_user_speech_time is only updated when the USER actually speaks.
            now = time.monotonic()
            self._agent_speech_end_time = now
            # ECHO SUPPRESSION: Set suppression window to cover TTS playback + 300ms.
            # Window is extended (never shrunk) per sentence chunk.
            # Hard cap: never suppress more than 3s from now, so user can always
            # speak in a gap even during a long bot response.
            mulaw_duration_s = len(mulaw_audio) / 8000.0
            new_until = now + mulaw_duration_s + 0.3
            capped_until = min(new_until, now + 3.0)  # never block > 3s from now
            self._echo_suppress_until = max(self._echo_suppress_until, capped_until)

        except Exception as e:
            logger.error(f"[Plivo:{self.call_id}] ✗ _send_audio_to_ivr() failed: {e}", exc_info=True)

    def _process_telephony_audio(self, pcm_8k: bytes) -> bytes:
        """Enterprise-grade DSP pipeline for PSTN telephony quality.

        FIX #13: Dynamic range compression is now fully vectorised using numpy
        instead of a Python for-loop, making it ~100× faster under load.

        Processing chain:
        1. Pre-emphasis filter (improves articulation in narrowband)
        2. High-pass filter @ 80 Hz (removes plosive rumble)
        3. Vectorised DRC 2:1 (smooths transients, no Python loops)
        4. Soft peak limiter at -1 dBFS
        """
        try:
            import numpy as np
            from scipy import signal

            if not pcm_8k or len(pcm_8k) < 4:
                return pcm_8k or b""

            samples = np.frombuffer(pcm_8k, dtype=np.int16).astype(np.float64)

            if not hasattr(self, "_dsp_state"):
                # sosfilt zi must be (n_sections, 2). butter(2) → 1 section.
                # lfilter zi for pre-emphasis (order-1 FIR) must be length 1.
                self._dsp_state = {
                    "pre_emphasis_zi": np.zeros(1, dtype=np.float64),
                    "hpf_zi": np.zeros((1, 2), dtype=np.float64),
                    "compressor_env": np.float64(0.0),
                }
                logger.info(f"[Plivo:{self.call_id}] DSP: Initialized filter states")

            state = self._dsp_state
            fs = 8000

            # Work in float64 throughout to avoid lfilter dtype mismatches
            samples = samples.astype(np.float64)

            # 1. Pre-emphasis: y[n] = x[n] - 0.95 * x[n-1]
            pre_b = np.array([1.0, -0.95])
            pre_a = np.array([1.0])
            samples, state["pre_emphasis_zi"] = signal.lfilter(
                pre_b, pre_a, samples, zi=state["pre_emphasis_zi"]
            )

            # 2. High-pass @ 80 Hz (2nd-order Butterworth, sosfilt for stability)
            sos_hpf = signal.butter(2, 80, btype="high", fs=fs, output="sos")
            samples, state["hpf_zi"] = signal.sosfilt(sos_hpf, samples, zi=state["hpf_zi"])

            # 3. Vectorised DRC (2:1 ratio, -18 dBFS threshold)
            # Envelope follower implemented as a 1-pole IIR via scipy.signal.lfilter
            # so the entire loop runs in C — no Python iteration at all.
            threshold_lin = np.float32(32768.0 * (10.0 ** (-18.0 / 20.0)))
            attack_c  = np.float32(np.exp(-1.0 / (0.005 * fs)))   # 5 ms attack
            release_c = np.float32(np.exp(-1.0 / (0.050 * fs)))   # 50 ms release

            abs_s = np.abs(samples).astype(np.float64)
            env_prev = float(state["compressor_env"])

            # Attack envelope: 1-pole IIR  y[n] = c*y[n-1] + (1-c)*x[n]
            a_c = float(attack_c)
            att_b = np.array([1.0 - a_c])
            att_a = np.array([1.0, -a_c])
            att_env, att_zi = signal.lfilter(att_b, att_a, abs_s, zi=np.array([env_prev]))

            # Release envelope: same structure, slower constant
            r_c = float(release_c)
            rel_b = np.array([1.0 - r_c])
            rel_a = np.array([1.0, -r_c])
            rel_env, _ = signal.lfilter(rel_b, rel_a, abs_s, zi=np.array([env_prev]))

            # Use attack where rising, release where falling (asymmetric detector)
            envs = np.where(abs_s >= np.roll(abs_s, 1), att_env, rel_env)
            state["compressor_env"] = np.float32(envs[-1])

            # Apply gain reduction — fully vectorised
            gain = np.where(
                envs > threshold_lin,
                (threshold_lin / np.maximum(envs, 1e-9)) ** np.float32(0.5),
                np.float32(1.0),
            )
            samples = (samples * gain).astype(np.float32)

            # 4. Soft peak limiter at -1 dBFS
            peak_limit = np.float32(32768.0 * (10.0 ** (-1.0 / 20.0)))
            peak = np.abs(samples).max()
            if peak > peak_limit:
                samples = peak_limit * np.tanh(samples / peak_limit)

            return np.clip(samples, -32768, 32767).astype(np.int16).tobytes()

        except Exception as e:
            logger.error(f"[Plivo:{self.call_id}] ✗ DSP failed: {e}", exc_info=True)
            return pcm_8k or b""

    def start_agent_turn(self) -> None:
        """Called when agent starts speaking — resets turn accumulator."""
        self._turn_pcm = bytearray()
        self._turn_start_samples = None  # will be set on first _send_audio_to_ivr

    def end_agent_turn(self) -> None:
        """Called when agent finishes speaking — flushes turn buffer to recording."""
        if self._turn_pcm and self._agent_recording_bytes < self.MAX_RECORDING_BYTES:
            start = self._turn_start_samples if self._turn_start_samples is not None else 0
            self._agent_audio_chunks.append((start, bytes(self._turn_pcm)))
            self._agent_recording_bytes += len(self._turn_pcm)
            logger.debug(
                f"[Plivo:{self.call_id}] Turn recorded: "
                f"{len(self._turn_pcm)//320*20}ms at offset {start/8000:.1f}s"
            )
        self._turn_pcm = bytearray()
        self._turn_start_samples = None

    async def _end_call(self) -> None:
        """Hang up — triggered by the end_call tool."""
        logger.info(f"[Plivo:{self.call_id}] end_call tool → hanging up")
        self._running = False
        try:
            await self.ws.close()
        except Exception:
            pass

    async def _send_clear(self) -> None:
        """Send clearAudio to interrupt playback (barge-in)."""
        try:
            await self.ws.send_text(json.dumps({"event": "clearAudio"}))
            logger.info(f"[Plivo:{self.call_id}] Sent clearAudio")
        except Exception:
            pass

    async def _send_welcome(self) -> None:
        logger.info(f"[Plivo:{self.call_id}] _send_welcome() called")
        try:
            if not self.pipeline:
                logger.error(f"[Plivo:{self.call_id}] ✗ Pipeline is None, cannot send welcome")
                return
            await self.pipeline.generate_welcome()
            logger.info(f"[Plivo:{self.call_id}] ✓ Welcome generation completed")
        except Exception as e:
            logger.error(f"[Plivo:{self.call_id}] ✗ Welcome error: {e}", exc_info=True)

    async def _silence_watchdog(self) -> None:
        """Hang up if user is silent for hangup_after_silence seconds.

        Also plays a language-matched mid-silence prompt at ~10s to check
        if the user is still there, before hanging up at hangup_after seconds.
        """
        hangup_after = self.config.get("hangup_after_silence", 25)
        if hangup_after <= 0:
            return

        # Raised from 8s → 10s: GPT-4.1-mini can take up to 5s to respond, so
        # the silence watchdog must not fire during the LLM processing window.
        POST_AGENT_GRACE = 10.0
        MID_SILENCE_PROMPT_AT = 20.0  # seconds of silence before asking "are you there?"
        _mid_silence_prompted = False

        await asyncio.sleep(6.0)

        agent_finished_at: float | None = None

        while self._running:
            await asyncio.sleep(0.5)
            if not self._running:
                break

            if self.is_agent_speaking or (self.pipeline and getattr(self.pipeline, '_processing', False)):
                agent_finished_at = None
                _mid_silence_prompted = False
                continue

            if agent_finished_at is None:
                agent_finished_at = time.monotonic()

            since_agent_done = time.monotonic() - agent_finished_at
            if since_agent_done < POST_AGENT_GRACE:
                continue

            since_last_user = time.monotonic() - self._last_user_speech_time

            # Mid-silence prompt — ask once if user has been silent for ~10s
            if (not _mid_silence_prompted
                    and since_last_user > MID_SILENCE_PROMPT_AT
                    and not self.is_agent_speaking):
                _mid_silence_prompted = True
                try:
                    from ivr_bridge import _detect_conv_language
                    lang = _detect_conv_language(
                        getattr(self.pipeline, 'history', [])
                    ) if self.pipeline else "hi"
                    if lang == "hi":
                        prompt = "Sir, क्या आप सुन रहे हैं?"
                    elif lang == "multi":
                        prompt = "Sir, are you there?"
                    else:
                        prompt = "Are you still there?"
                    if self.pipeline:
                        await self.pipeline.say(prompt)
                except Exception:
                    pass

            if since_last_user > hangup_after:
                logger.info(
                    f"[Plivo:{self.call_id}] Silence watchdog: "
                    f"no user speech for {since_last_user:.0f}s — hanging up"
                )
                await self._end_call()
                break

    async def _cleanup(self) -> None:
        self._running = False  # Stop all loops immediately
        logger.info(f"[Plivo:{self.call_id}] Cleaning up")
        if self.pipeline:
            try:
                await self.pipeline.close()
            except Exception:
                pass

        # Flush any in-progress user utterance (call ended mid-speech)
        if self._user_in_speech and self._user_utt_pcm:
            if self._user_recording_bytes < self.MAX_RECORDING_BYTES:
                self._user_audio_chunks.append(
                    (self._user_utt_start or 0, bytes(self._user_utt_pcm))
                )
                self._user_recording_bytes += len(self._user_utt_pcm)
            self._user_utt_pcm = bytearray()
            self._user_in_speech = False

        # Flush any in-progress agent turn
        if self._turn_pcm:
            self.end_agent_turn()

        call_end = datetime.now(timezone.utc)
        duration = int((call_end - self.call_start).total_seconds()) if self.call_start else 0
        room_name = f"plivo-{self.call_id}"

        recording_file = None
        RECORDINGS_DIR = "/tmp/recordings"
        os.makedirs(RECORDINGS_DIR, exist_ok=True)

        has_user = len(self._user_audio_chunks) > 0
        has_agent = len(self._agent_audio_chunks) > 0
        logger.info(
            f"[Plivo:{self.call_id}] Audio chunks: "
            f"user={len(self._user_audio_chunks)} ({self._user_recording_bytes // 1024}KB), "
            f"agent={len(self._agent_audio_chunks)} ({self._agent_recording_bytes // 1024}KB)"
        )

        if has_user or has_agent:
            try:
                import numpy as np

                # ── Build tracks by sequential concatenation ────────────────
                # Sorting chunks by offset and concatenating sequentially
                # produces gapless audio. The old numpy scatter approach left
                # silence holes whenever offsets weren't perfectly contiguous.
                def _build_track(chunks: list) -> np.ndarray:
                    if not chunks:
                        return np.array([], dtype=np.int16)
                    # Sort by offset
                    sorted_chunks = sorted(chunks, key=lambda x: x[0])
                    parts = []
                    write_pos = 0
                    for offset, pcm in sorted_chunks:
                        samples = np.frombuffer(pcm, dtype=np.int16)
                        if offset > write_pos:
                            # Fill gap with silence
                            parts.append(np.zeros(offset - write_pos, dtype=np.int16))
                        elif offset < write_pos:
                            # Overlap: trim the chunk
                            trim = write_pos - offset
                            samples = samples[trim:]
                        if len(samples) > 0:
                            parts.append(samples)
                            write_pos = offset + len(samples)
                    return np.concatenate(parts) if parts else np.array([], dtype=np.int16)

                agent_track = _build_track(self._agent_audio_chunks)
                user_track  = _build_track(self._user_audio_chunks)

                max_sample = max(len(agent_track), len(user_track))

                if max_sample > 0:
                    # Pad shorter track with silence to match length
                    if len(agent_track) < max_sample:
                        agent_track = np.concatenate([
                            agent_track,
                            np.zeros(max_sample - len(agent_track), dtype=np.int16)
                        ])
                    if len(user_track) < max_sample:
                        user_track = np.concatenate([
                            user_track,
                            np.zeros(max_sample - len(user_track), dtype=np.int16)
                        ])

                    # Stereo: left = agent, right = user
                    stereo = np.empty(max_sample * 2, dtype=np.int16)
                    stereo[0::2] = agent_track
                    stereo[1::2] = user_track

                    recording_path = os.path.join(RECORDINGS_DIR, f"{room_name}.wav")
                    with wave.open(recording_path, "wb") as wf:
                        wf.setnchannels(2)
                        wf.setsampwidth(2)
                        wf.setframerate(8000)
                        wf.writeframes(stereo.tobytes())
                    recording_file = recording_path
                    size_kb = os.path.getsize(recording_path) // 1024
                    duration_sec = max_sample / 8000
                    logger.info(
                        f"[Plivo:{self.call_id}] Recording saved: "
                        f"{size_kb}KB stereo WAV ({duration_sec:.1f}s)"
                    )
            except Exception as e:
                logger.error(f"[Plivo:{self.call_id}] Failed to save recording: {e}", exc_info=True)

        call_record = {
            "room_name": room_name,
            "agent_id": self.config.get("id", ""),
            "agent_name": self.config.get("name", ""),
            "call_start": self.call_start.isoformat() if self.call_start else "",
            "call_end": call_end.isoformat(),
            "duration_seconds": duration,
            "transcript": self.transcript_log,
            "summary": None,
            "source": "plivo",
            "plivo_call_id": self.plivo_call_id,
            "stream_id": self.stream_id,
            "recording_file": recording_file,
        }
        try:
            database.save_call(self.call_id, self.config.get("id", ""), call_record)
            logger.info(f"[Plivo:{self.call_id}] Call record saved ({duration}s)")
        except Exception as e:
            logger.error(f"[Plivo:{self.call_id}] Failed to save call record: {e}")

        if self.transcript_log:
            asyncio.create_task(self._run_analysis(call_record))

    async def transfer_call(self, transfer_to: str) -> bool:
        """Transfer the active call to a human agent via Plivo API."""
        try:
            import plivo as _plivo
            auth_id = os.getenv("PLIVO_AUTH_ID", "")
            auth_token = os.getenv("PLIVO_AUTH_TOKEN", "")
            client = _plivo.RestClient(auth_id, auth_token)

            call_uuid = self.plivo_call_id or self.call_id
            public_url = os.getenv("PUBLIC_URL", "").rstrip("/")
            self._transfer_to = transfer_to

            await asyncio.to_thread(
                client.calls.transfer,
                call_uuid,
                legs="aleg",
                aleg_url=f"{public_url}/plivo/transfer?to={urllib.parse.quote(transfer_to, safe='')}",
                aleg_method="POST",
            )
            logger.info(f"[Plivo:{self.call_id}] Call transferred to {transfer_to}")
            self._transferred = True
            # Close the WebSocket after a short delay so Plivo ends the media stream
            # and fetches the aleg_url to bridge the call to the transfer number.
            asyncio.create_task(self._close_after_transfer())
            return True
        except Exception as e:
            logger.error(f"[Plivo:{self.call_id}] Transfer failed: {e}")
            return False

    async def _close_after_transfer(self) -> None:
        """Close WebSocket ~3s after transfer so Plivo fetches the transfer aleg_url."""
        await asyncio.sleep(3.0)
        logger.info(f"[Plivo:{self.call_id}] Closing stream after transfer — handing off to Plivo")
        self._running = False
        try:
            await self.ws.close()
        except Exception:
            pass

    async def _run_analysis(self, call_record: dict) -> None:
        transcript_text = "\n".join(
            f"{e.get('role','?')}: {e.get('text','')}"
            for e in self.transcript_log
        )
        duration = call_record.get("duration_seconds", 0)
        agent_name = self.config.get("name", "Agent")
        analysis = None

        # Try LLM-based analysis first
        try:
            import openai as _oai
            client = _oai.AsyncOpenAI(api_key=OPENAI_API_KEY)
            analysis_prompt = (
                "Analyze this voice call transcript and return JSON with: "
                "call_score(0-100), outcome, summary(2-3 sentences), "
                "strengths(list), improvements(list). Return ONLY valid JSON."
            )
            resp = await client.chat.completions.create(
                model="gpt-4.1-mini",
                messages=[
                    {"role": "system", "content": analysis_prompt},
                    {"role": "user", "content": f"Agent: {agent_name}\nDuration: {duration}s\n\n{transcript_text}"},
                ],
                max_tokens=600, temperature=0.2,
            )
            raw = resp.choices[0].message.content or ""
            try:
                analysis = json.loads(raw)
            except json.JSONDecodeError:
                cleaned = raw.strip().lstrip("```json").lstrip("```").rstrip("```").strip()
                analysis = json.loads(cleaned)
            logger.info(f"[Plivo:{self.call_id}] LLM analysis saved")
        except Exception as e:
            logger.warning(f"[Plivo:{self.call_id}] LLM analysis failed ({e}), using rule-based fallback")

        # Rule-based fallback
        if not analysis:
            turns = self.transcript_log
            user_turns = [t for t in turns if t.get("role") == "user"]
            agent_turns = [t for t in turns if t.get("role") == "agent"]
            user_words = sum(len(t.get("text", "").split()) for t in user_turns)
            agent_words = sum(len(t.get("text", "").split()) for t in agent_turns)
            total_words = user_words + agent_words or 1
            talk_ratio = round(user_words / total_words, 2)
            score = min(100, max(30, 50 + len(turns) * 3 + min(duration // 10, 20)))
            outcome = "Completed" if duration > 30 else "Short call"
            last_lines = [t.get("text", "") for t in agent_turns[-3:] if t.get("text")]
            summary = " ".join(last_lines)[:300] or f"Call lasted {int(duration)}s with {len(turns)} exchanges."
            analysis = {
                "call_score": score,
                "outcome": outcome,
                "summary": summary,
                "talk_ratio": talk_ratio,
                "strengths": ["Call connected successfully"],
                "improvements": ["Enable OpenAI API credits for detailed AI analysis"],
                "rule_based": True,
            }

        call_record["analysis"] = analysis
        call_record["post_call_analysis"] = analysis
        call_record["summary"] = analysis.get("summary") or call_record.get("summary")
        try:
            database.save_call_update(self.call_id, call_record)
            logger.info(f"[Plivo:{self.call_id}] Analysis saved (rule_based={analysis.get('rule_based', False)})")
        except Exception as e:
            logger.error(f"[Plivo:{self.call_id}] Failed to save analysis: {e}")

        # POST to analytics webhook URL if configured
        analytics_cfg = self.config.get("analytics") or {}
        webhook_url = analytics_cfg.get("webhook_url", "").strip()
        if webhook_url and (webhook_url.startswith("http://") or webhook_url.startswith("https://")):
            try:
                extractions = {}
                fields = [f.strip() for f in (analytics_cfg.get("extraction_fields") or []) if f.strip()]
                if analytics_cfg.get("extraction_enabled") and fields:
                    try:
                        import openai as _oai
                        ext_prompt = (
                            f"Extract the following fields from this call transcript: {', '.join(fields)}. "
                            "Return ONLY a JSON object with those keys. Use null if a value was not mentioned."
                        )
                        ext_client = _oai.AsyncOpenAI(api_key=OPENAI_API_KEY)
                        ext_resp = await ext_client.chat.completions.create(
                            model="gpt-4.1-mini",
                            messages=[
                                {"role": "system", "content": ext_prompt},
                                {"role": "user", "content": transcript_text},
                            ],
                            max_tokens=300, temperature=0.0,
                        )
                        raw_ext = (ext_resp.choices[0].message.content or "").strip()
                        raw_ext = raw_ext.lstrip("```json").lstrip("```").rstrip("```").strip()
                        extractions = json.loads(raw_ext)
                        logger.info(f"[Plivo:{self.call_id}] Extractions: {extractions}")
                    except Exception as ex:
                        logger.warning(f"[Plivo:{self.call_id}] Extraction failed: {ex}")

                webhook_payload = {
                    "call_id": self.call_id,
                    "agent_id": self.config.get("id", ""),
                    "agent_name": self.config.get("name", ""),
                    "duration_seconds": call_record.get("duration_seconds", 0),
                    "transcript": self.transcript_log,
                    "analysis": analysis,
                    "summary": call_record.get("summary", ""),
                    "call_start": call_record.get("call_start", ""),
                    "extractions": extractions,
                }
                http_client = await get_http_client()
                resp = await http_client.post(webhook_url, json=webhook_payload, timeout=10)
                logger.info(f"[Plivo:{self.call_id}] Analytics webhook posted → {resp.status_code}")
            except Exception as e:
                logger.warning(f"[Plivo:{self.call_id}] Analytics webhook failed: {e}")