# Repository Guidelines

## Project Structure & Module Organization
- `livekit_agent/`: primary app code (FastAPI token server, DB helpers, worker/bridge modules, static dashboard UI).
- `local_setup/`: local Docker Compose stack (`bolna`, `livekit-server`, `redis`) and runtime `.env`.
- `bolna/`: core orchestration library code used by the platform.
- `auth-service/`: auth-related service assets.
- `activepieces.winds-os.com/` and `chatwoot.winds-os.com/`: self-host deployment configs (compose + nginx templates) for integrations.
- Root docs/scripts: `README.md`, `API.md`, `setup.sh`, and utility scripts.

## Build, Test, and Development Commands
- Start main local stack:
  ```bash
  cd local_setup && docker compose up -d --build
  ```
- Rebuild only app service:
  ```bash
  cd local_setup && docker compose up -d --build bolna
  ```
- Start integration stacks:
  ```bash
  cd activepieces.winds-os.com && docker compose up -d
  cd chatwoot.winds-os.com && docker compose up -d
  ```
- Quick Python syntax check before commit:
  ```bash
  python3 -m py_compile livekit_agent/token_server.py livekit_agent/database.py
  ```
- Run available tests:
  ```bash
  python3 livekit_agent/test_observability.py
  python3 test_websocket.py
  ```

## Coding Style & Naming Conventions
- Python: 4-space indentation, `snake_case` for functions/variables, `PascalCase` for classes.
- JavaScript in `static/dashboard.html`: keep functions small, prefer descriptive `camelCase`.
- Keep naming consistent with existing integration/runtime keys (avoid ad-hoc renames in backend APIs).
- No strict formatter is enforced; match surrounding style and keep diffs focused.

## Testing Guidelines
- Add or update targeted tests/scripts for behavior changes, especially API flow/runtime paths.
- Validate both syntax and runtime-impacting paths (e.g., flow publish/run, integration settings, role access).
- For UI changes, include manual verification notes (view, role, and expected behavior).

## Commit & Pull Request Guidelines
- Commit style in this repo is short, imperative, and specific (example: `Add integrations screen and extend flow access...`).
- One logical change per commit; avoid mixing refactors with behavior changes.
- PRs should include:
  - What changed and why.
  - Any env/config changes (`.env`, nginx, compose).
  - Verification steps/commands run.
  - Screenshots for dashboard/UI updates.

## Security & Configuration Tips
- Do not commit real secrets; use `.env.example` templates.
- Keep generated runtime data out of git (`cache/`, `data/`, local DB files, recordings).
- Confirm domain and proxy mappings before production deploy (`app.hireagent.co`, integration subdomains).
