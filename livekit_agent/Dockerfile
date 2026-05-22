FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    supervisor \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY database.py .
COPY runtime_policy.py .
COPY knowledge_base.py .
COPY token_server.py .
COPY agent_worker.py .
COPY tool_registry.py .
COPY pricing_config.py .
COPY pricing_production.py .
COPY ivr_bridge.py .
COPY llm_observer.py .
COPY plivo_bridge.py .
COPY kb_routes.py .
COPY knowledge_base.py .
COPY keycloak_client.py .
COPY human_chunker.py .
COPY prompt_builder.py .
COPY structured_kb.py .
COPY bakbak_tts.py .
COPY setup_sip_trunks.py .
COPY setup_sip_inbound.py .
COPY setup_dispatch_rule.py .
COPY seed_salon_appointment_agent.py .
COPY static/ static/
COPY supervisord.conf /etc/supervisor/conf.d/supervisord.conf

# Pre-download turn detector model (repo: livekit/turn-detector).
# Without this the inference process can't find model_q8.onnx / languages.json
# and falls back to VAD-only endpointing (no semantic end-of-turn detection).
RUN python3 -c "import livekit.plugins.turn_detector.multilingual as m; m._EUORunnerMultilingual._download_files(); print('Turn detector model downloaded')" \
    || echo "Turn detector download failed (non-fatal — will use VAD fallback)"

VOLUME /data
VOLUME /tmp/recordings

EXPOSE 5001

CMD ["/usr/bin/supervisord", "-c", "/etc/supervisor/conf.d/supervisord.conf"]
