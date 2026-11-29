## Environment Configuration & Zero-Literals Policy

### 1. Core Principle: No Environment-Defining Literals in Tracked Code
- As a matter of policy, environment-defining values — including model identifiers (`*_MODEL`, `*_MODEL_NAME`, `*_MODEL_TAG`), service endpoints and hostnames (`*_URL`, `*_API_BASE`, `*_HOST`), credentials and tokens (`*_KEY`, `*_TOKEN`, `*_PASSWORD`), and statutory user-agent identities (`SEC_EDGAR_USER_AGENT`) — MUST NOT be hardcoded as literal fallback defaults in tracked Python source files or in `.env.example`.
- All such values must live exclusively in the local, untracked `.env` file (or runtime environment).

### 2. Lazy Fail-Fast Resolution (`require_env`)
- Code must resolve protected environment variables **lazily at runtime** (when a client, model, or connection is initialized) rather than hardcoding fallback strings.
- If a required environment variable is missing or empty, fail fast with a clear error naming the missing key (e.g., `RuntimeError` / `EmbedderUnavailableError` / `RerankerUnavailableError`).

### 3. No Tracked `.env.example`
- Do NOT commit `.env` or `.env.example` to git. Environment configuration is provisioned out-of-band in the local untracked `.env` file.

### 4. Automated Enforcement
- `tests/test_env_policy_invariants.py` enforces this policy across all tracked Python packages (and asserts `.env.example` does not exist) on every `pytest` run and via `.git/hooks/pre-commit`.
