# Voice AI Agent Platform

A production-ready voice AI agent platform built on LiveKit, supporting real-time voice conversations over phone (SIP/Plivo) and web channels. Features include multi-language support, RAG-powered knowledge bases, tool calling, and comprehensive observability.

## 🎯 Overview

This platform enables you to build, deploy, and manage AI voice agents that can:
- Handle phone calls via SIP trunks (Plivo integration)
- Conduct web-based voice conversations (LiveKit WebRTC)
- Support multiple languages (English, Hindi, Hinglish, and 10+ others)
- Access knowledge bases via RAG (pgvector + OpenAI embeddings)
- Execute custom tools (appointments, transfers, data collection)
- Provide real-time observability and call analytics

## 🏗️ Architecture

```
┌─────────────────────────────────────────────────────────────┐
│                     Client Layer                             │
│  ┌──────────────┐  ┌──────────────┐  ┌──────────────┐      │
│  │  Phone/SIP   │  │  Web Browser │  │  Dashboard   │      │
│  └──────┬───────┘  └──────┬───────┘  └──────┬───────┘      │
└─────────┼──────────────────┼──────────────────┼─────────────┘
          │                  │                  │
┌─────────┼──────────────────┼──────────────────┼─────────────┐
│         │    LiveKit Infrastructure           │             │
│  ┌──────▼───────┐  ┌──────▼───────┐  ┌───────▼──────┐     │
│  │  SIP Service │  │ LiveKit Core │  │ Token Server │     │
│  │   (Plivo)    │  │   (WebRTC)   │  │   (FastAPI)  │     │
│  └──────┬───────┘  └──────┬───────┘  └───────┬──────┘     │
└─────────┼──────────────────┼──────────────────┼─────────────┘
          │                  │                  │
┌─────────┼──────────────────┼──────────────────┼─────────────┐
│         │      Agent Worker Layer             │             │
│  ┌──────▼──────────────────▼──────────────────▼──────┐     │
│  │           Agent Worker (Python)                    │     │
│  │  ┌──────────────┐  ┌──────────────┐              │     │
│  │  │ STT Pipeline │  │ LLM Pipeline │              │     │
│  │  │  (Deepgram/  │  │   (OpenAI/   │              │     │
│  │  │  AssemblyAI) │  │  Anthropic)  │              │     │
│  │  └──────┬───────┘  └──────┬───────┘              │     │
│  │         │                  │                       │     │
│  │  ┌──────▼──────────────────▼──────┐              │     │
│  │  │    Runtime Policy Engine        │              │     │
│  │  │  (Intent, Language Detection)   │              │     │
│  │  └──────┬──────────────────────────┘              │     │
│  │         │                                          │     │
│  │  ┌──────▼──────────────────────────┐              │     │
│  │  │      Tool Registry               │              │     │
│  │  │  (Idempotent Execution)          │              │     │
│  │  └──────┬──────────────────────────┘              │     │
│  │         │                                          │     │
│  │  ┌──────▼──────────────────────────┐              │     │
│  │  │    TTS Pipeline                  │              │     │
│  │  │  (OpenAI/ElevenLabs/BakBak)     │              │     │
│  │  └──────────────────────────────────┘              │     │
│  └────────────────────────────────────────────────────┘     │
└─────────────────────────────────────────────────────────────┘
          │                  │                  │
┌─────────┼──────────────────┼──────────────────┼─────────────┐
│         │      Data Layer                     │             │
│  ┌──────▼───────┐  ┌──────▼───────┐  ┌───────▼──────┐     │
│  │   SQLite     │  │  PostgreSQL  │  │    Redis     │     │
│  │  (Agents,    │  │  + pgvector  │  │  (Sessions)  │     │
│  │   Calls)     │  │     (KB)     │  │              │     │
│  └──────────────┘  └──────────────┘  └──────────────┘     │
└─────────────────────────────────────────────────────────────┘
```

## 🚀 Quick Start

### Prerequisites

- Docker & Docker Compose
- Python 3.11+
- OpenAI API key (required)
- Plivo account (for phone calls)
- LiveKit Cloud account or self-hosted instance

### Local Development Setup

1. **Clone the repository**
   ```bash
   git clone <repository-url>
   cd agent-platform
   ```

2. **Create environment file**
   ```bash
   cp local_setup/.env.example local_setup/.env
   ```

3. **Configure environment variables** (edit `local_setup/.env`):
   ```env
   # LiveKit Configuration
   LIVEKIT_URL=ws://localhost:7880
   LIVEKIT_API_KEY=APIdjMBfNc4tqkb
   LIVEKIT_API_SECRET=nyLofFU217FuTghJ95umPyeGlxfUCezGO6vgBHTaESmA
   
   # OpenAI (Required)
   OPENAI_API_KEY=sk-...
   
   # Database
   SQLITE_DB_PATH=/data/hireagent.db
   KB_DATABASE_URL=postgresql://voiceai:password@voiceai_pgvector:5432/voiceai
   
   # JWT Secret (Generate with: python -c "import secrets; print(secrets.token_hex(32))")
   JWT_SECRET=your-secret-key-here
   
   # Optional: Additional providers
   ANTHROPIC_API_KEY=sk-ant-...
   DEEPGRAM_API_KEY=...
   ELEVENLABS_API_KEY=...
   ASSEMBLYAI_API_KEY=...
   
   # Plivo (for phone calls)
   PLIVO_AUTH_ID=...
   PLIVO_AUTH_TOKEN=...
   
   # CORS (comma-separated origins)
   CORS_ALLOWED_ORIGINS=http://localhost:3000,http://localhost:8080
   ```

4. **Start the platform**
   ```bash
   cd local_setup
   docker-compose up -d
   ```

5. **Access the dashboard**
   - Open http://localhost:5050
   - Default credentials will be created on first run

### Services

After starting, the following services will be available:

| Service | Port | Description |
|---------|------|-------------|
| Token Server & Dashboard | 5050 | Web UI and API |
| LiveKit Server | 7880 | WebRTC signaling |
| LiveKit API | 7881 | HTTP API |
| SIP Service | 5060 | SIP signaling (UDP) |
| PostgreSQL (pgvector) | 5432 | Knowledge base storage |
| Redis | 6381 | Session management |

## 📁 Project Structure

```
.
├── livekit_agent/              # Main agent application
│   ├── agent_worker.py         # LiveKit agent worker (voice pipeline)
│   ├── token_server.py         # FastAPI server (auth, API, dashboard)
│   ├── database.py             # SQLite database layer
│   ├── knowledge_base.py       # RAG knowledge base (pgvector)
│   ├── kb_routes.py            # Knowledge base API routes
│   ├── runtime_policy.py       # Conversation state & intent detection
│   ├── tool_registry.py        # Tool execution & idempotency
│   ├── prompt_builder.py       # System prompt composition
│   ├── llm_observer.py         # LLM call observability
│   ├── ivr_bridge.py           # IVR/Twilio WebSocket bridge
│   ├── plivo_bridge.py         # Plivo Media Streams bridge
│   ├── bakbak_tts.py           # BakBak (Raya) TTS plugin
│   ├── human_chunker.py        # Natural speech chunking
│   ├── keycloak_client.py      # SSO integration
│   ├── structured_kb.py        # Structured data KB
│   ├── setup_sip_trunks.py     # SIP trunk configuration
│   ├── setup_sip_inbound.py    # Inbound SIP setup
│   ├── setup_dispatch_rule.py  # Call routing rules
│   ├── supervisord.conf        # Process management
│   ├── Dockerfile              # Container image
│   ├── requirements.txt        # Python dependencies
│   └── static/                 # Web dashboard UI
│       ├── index.html
│       ├── login.html
│       ├── dashboard.html
│       ├── observability.html
│       ├── customers.html
│       ├── analysis.html
│       └── theme.js
├── local_setup/                # Local development environment
│   ├── docker-compose.yml      # Service orchestration
│   └── livekit.yaml            # LiveKit server config
├── scripts/                    # Utility scripts
│   └── seed_salon_appointment_agent.py
├── requirements.txt            # Root dependencies
└── README.md                   # This file
```

## 🔧 Core Components

### 1. Agent Worker (`agent_worker.py`)

The heart of the voice pipeline. Handles:
- **Speech-to-Text**: Deepgram, AssemblyAI, or OpenAI Whisper
- **Language Detection**: Automatic detection of English, Hindi, Hinglish
- **LLM Integration**: OpenAI GPT-4, Anthropic Claude, Google Gemini
- **Tool Calling**: Function execution with idempotency
- **Text-to-Speech**: OpenAI TTS, ElevenLabs, Cartesia, BakBak
- **VAD**: Silero VAD + semantic turn detection
- **Knowledge Base**: RAG injection into system prompts

### 2. Token Server (`token_server.py`)

FastAPI application providing:
- **Authentication**: JWT-based auth with bcrypt password hashing
- **Agent Management**: CRUD operations for voice agents
- **Call History**: Recording and playback
- **Knowledge Base API**: Document upload, search, management
- **LiveKit Token Generation**: Secure room access
- **Dashboard**: Web UI for agent configuration
- **Observability**: LLM call logs and analytics

### 3. Runtime Policy (`runtime_policy.py`)

Deterministic conversation helpers:
- **Intent Detection**: Approve, reject, repeat, correct, end_call
- **Language Detection**: English, Hindi, Hinglish, Devanagari
- **Turn Analysis**: Conversation state management
- **Recording Notices**: Automatic detection and handling

### 4. Tool Registry (`tool_registry.py`)

Production-grade tool execution:
- **Validation**: Required field checking
- **Idempotency**: Prevents duplicate executions
- **Payload Hashing**: Stable idempotency keys
- **Execution Tracking**: Per-session state management

### 5. Knowledge Base (`knowledge_base.py`)

RAG-powered knowledge retrieval:
- **Storage**: PostgreSQL + pgvector extension
- **Embeddings**: OpenAI text-embedding-3-small (1536 dims)
- **Sources**: PDF, FAQ, URL, plain text
- **Chunking**: 400 words per chunk, 50-word overlap
- **Retrieval**: Cosine similarity, top-K results
- **Context Injection**: Automatic prompt augmentation

### 6. Telephony Bridges

#### IVR Bridge (`ivr_bridge.py`)
- Twilio-compatible WebSocket protocol
- SLIN audio format (16-bit PCM, 8kHz)
- OpenAI Realtime API integration
- Fallback to Whisper STT + GPT + TTS

#### Plivo Bridge (`plivo_bridge.py`)
- Plivo Media Streams protocol
- μ-law audio format (8kHz)
- Bidirectional audio streaming
- Call control (transfer, hangup)

## 🎨 Features

### Multi-Language Support

Built-in support for:
- **English** (en, en-US, en-IN, en-GB)
- **Hindi** (hi)
- **Hinglish** (natural code-switching)
- **Regional**: Telugu, Tamil, Kannada, Malayalam, Marathi, Gujarati, Bengali, Punjabi, Urdu
- **International**: Arabic, French, Spanish, German, Portuguese, Indonesian, Japanese, Korean, Chinese

### Voice Providers

#### Speech-to-Text
- **Deepgram**: Low-latency, multi-language
- **AssemblyAI**: High accuracy, speaker diarization
- **OpenAI Whisper**: Multilingual, robust

#### Text-to-Speech
- **OpenAI TTS**: Natural voices, multiple languages
- **ElevenLabs**: Ultra-realistic, voice cloning
- **Cartesia**: Low-latency streaming
- **BakBak (Raya)**: Indian language specialists

#### LLM Providers
- **OpenAI**: GPT-4, GPT-4 Turbo, GPT-3.5
- **Anthropic**: Claude 3 (Opus, Sonnet, Haiku)
- **Google**: Gemini Pro

### Tool System

Built-in tools:
- `end_call`: Graceful call termination
- `transfer_call`: Transfer to human agent
- `collect_phone_dtmf`: DTMF digit collection
- `get_current_time`: Timezone-aware time
- `calculate`: Math operations
- `web_search`: Internet search (when configured)
- `lookup_weather`: Weather information

Custom tools can be added via agent configuration.

### Observability

- **LLM Call Logs**: Every LLM request/response logged
- **Token Usage**: Track costs per call
- **Latency Metrics**: STT, LLM, TTS timing
- **Call Recordings**: Automatic recording with playback
- **Transcript Logs**: Full conversation history
- **Error Tracking**: Detailed error logs with stack traces

## 🔐 Security

- **JWT Authentication**: Secure token-based auth
- **Password Hashing**: bcrypt with salt
- **CORS Protection**: Configurable allowed origins
- **SSRF Prevention**: Restricted proxy endpoints
- **SQL Injection**: Parameterized queries
- **Input Validation**: Pydantic models
- **Rate Limiting**: (Configure via reverse proxy)

## 📊 Database Schema

### SQLite (Agent & Call Data)

```sql
-- User authentication
users (id, email, password_hash, name, created_at)

-- Organization users (multi-tenant)
org_users (id, email, name, role, parent_id, auth_provider, is_active)

-- Agent configurations
agents (id, data, created_at, updated_at)

-- Agent versioning
agent_versions (id, agent_id, version_number, stage, data, changelog)

-- Call history
call_history (id, agent_id, data, created_at)

-- LLM observability
llm_observations (id, run_id, agent_id, model, provider, tokens, latency, ...)
```

### PostgreSQL + pgvector (Knowledge Base)

```sql
-- Knowledge base documents
kb_documents (id, agent_id, source_type, title, source_url, file_hash, metadata)

-- Vector embeddings
kb_chunks (id, document_id, chunk_index, content, embedding vector(1536))
```

## 🛠️ Configuration

### Agent Configuration

Agents are configured via JSON stored in the database:

```json
{
  "name": "Customer Support Agent",
  "system_prompt": "You are a helpful customer support agent...",
  "stt_provider": "deepgram",
  "stt_language": "en-IN",
  "llm_provider": "openai",
  "llm_model": "gpt-4-turbo",
  "tts_provider": "openai",
  "tts_voice": "alloy",
  "tools": [
    {
      "name": "book_appointment",
      "description": "Book a customer appointment",
      "parameters": {
        "type": "object",
        "properties": {
          "date": {"type": "string"},
          "time": {"type": "string"},
          "service": {"type": "string"}
        },
        "required": ["date", "time", "service"]
      }
    }
  ],
  "knowledge_base_enabled": true,
  "recording_enabled": true
}
```

### Environment Variables

See `local_setup/.env.example` for all available options.

## 📞 Phone Integration

### Plivo Setup

1. **Create Plivo Application**
   - Go to Plivo Console → Voice → Applications
   - Create new application
   - Set Answer URL: `https://your-domain.com/plivo/answer`
   - Set Message URL: `https://your-domain.com/plivo/message`

2. **Configure SIP Trunk**
   ```bash
   python livekit_agent/setup_sip_trunks.py
   ```

3. **Setup Inbound Rules**
   ```bash
   python livekit_agent/setup_sip_inbound.py
   ```

4. **Test Call**
   - Call your Plivo number
   - Agent should answer automatically

## 🌐 Web Integration

### Embed Voice Widget

```html
<script src="https://your-domain.com/static/widget.js"></script>
<script>
  VoiceWidget.init({
    agentId: 'your-agent-id',
    apiUrl: 'https://your-domain.com',
    position: 'bottom-right'
  });
</script>
```

## 🧪 Testing

### Run Agent Worker Locally

```bash
cd livekit_agent
python agent_worker.py start
```

### Test Knowledge Base

```bash
# Upload document
curl -X POST http://localhost:5050/kb/documents \
  -H "Authorization: Bearer $TOKEN" \
  -F "agent_id=test-agent" \
  -F "file=@document.pdf"

# Search
curl -X POST http://localhost:5050/kb/search \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"agent_id": "test-agent", "query": "pricing"}'
```

## 📈 Monitoring

### Logs

```bash
# View all logs
docker-compose logs -f

# Agent worker only
docker-compose logs -f bolna

# Token server only
docker-compose logs -f bolna | grep token-server
```

### Metrics

Access observability dashboard at: http://localhost:5050/observability

Metrics include:
- Calls per hour/day
- Average call duration
- LLM token usage
- Error rates
- Latency percentiles

## 🚢 Production Deployment

### Docker Deployment

1. **Build image**
   ```bash
   docker build -t voice-agent:latest livekit_agent/
   ```

2. **Push to registry**
   ```bash
   docker tag voice-agent:latest your-registry/voice-agent:latest
   docker push your-registry/voice-agent:latest
   ```

3. **Deploy with docker-compose**
   ```bash
   docker-compose -f docker-compose.prod.yml up -d
   ```

### Environment Checklist

- [ ] Set strong `JWT_SECRET`
- [ ] Configure `CORS_ALLOWED_ORIGINS`
- [ ] Set production database URLs
- [ ] Configure external IP for SIP
- [ ] Enable HTTPS/TLS
- [ ] Set up backup strategy
- [ ] Configure monitoring/alerting
- [ ] Review rate limits
- [ ] Test failover scenarios

## 🤝 Contributing

Contributions are welcome! Please:
1. Fork the repository
2. Create a feature branch
3. Make your changes
4. Add tests if applicable
5. Submit a pull request

## 📄 License

[Add your license here]

## 🆘 Support

For issues and questions:
- GitHub Issues: [repository-url]/issues
- Documentation: [docs-url]
- Email: [support-email]

## 🙏 Acknowledgments

Built with:
- [LiveKit](https://livekit.io/) - Real-time communication infrastructure
- [OpenAI](https://openai.com/) - LLM and embeddings
- [FastAPI](https://fastapi.tiangolo.com/) - Web framework
- [PostgreSQL](https://www.postgresql.org/) + [pgvector](https://github.com/pgvector/pgvector) - Vector database
- [Plivo](https://www.plivo.com/) - Telephony infrastructure

---

**Version**: 1.0.0  
**Last Updated**: 2026-05-20