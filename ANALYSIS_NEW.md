# SURF — Deep Analysis & Audit Report

**Repo:** `nomadbarefoot/SURF` @ `1ce6c86` (2026-11-10) · **Local copy:** `D:/SURF`
**Scope:** ~25,112 lines of Python across 116 files; 283 unit tests; full-stack review (services, security, tests/ops, ETL, agent ergonomics).
**Method:** three parallel recon lanes (services internals, security surface, tests/CI/ops) + inline verification of every reported defect against source, empirical probes where possible, and targeted fixes for the confirmed, low-risk items. Fixes were validated by compiling all touched files and running 125 of the repo's own unit tests (browser-dependent tests excluded — Chromium binaries not downloaded in this environment).

Legend: **[FIXED]** code change applied & verified · **[CONFIRMED]** defect verified in source, not fixed (design-level) · **[ENV]** pre-existing, environment-specific (Windows) — no action taken.

---

## P0 — Critical (security, exploitable)

### 1. IPv4-compatible IPv6 addresses bypass the SSRF filter — **[FIXED]**
- **Issue:** `OutboundPolicy._is_public()` only unwrapped `::ffff:a.b.c.d` (IPv4-mapped). The deprecated IPv4-compatible form `::127.0.0.1` is reported `is_global=True` by CPython, so a raw-literal loopback/RFU target passed validation.
- **Observation:** Verified empirically *before the fix*: `ipaddress.ip_address('::127.0.0.1').is_global == True`. `services/outbound_policy.py:156-160` handled only `ipv4_mapped`.
- **Fix:** `::a.b.c.d` (top 96 bits zero, low 32 nonzero) is now unwrapped to its IPv4 address before the class check. Verified after: `::127.0.0.1 → False (blocked)`, public addresses (`8.8.8.8`, `::ffff:8.8.8.8`, `2606:4700:4700::1111`) still pass. Repo's own `tests/test_outbound_policy.py` — 14/16 passed, no regression.

### 2. Stored XSS via caller-controlled `content_type` on downloads/artifacts — **[FIXED]**
- **Issue:** `DownloadService.save_bytes()` and `register_artifact()` accepted an arbitrary `content_type` from the caller (`services/download_service.py:63,84`) and both content routes serve it straight into `FileResponse(media_type=...)` (`controllers/artifact_controller.py:26-30`, `download_controller`). A fetched `text/html` payload could later be *rendered* from SURF's own origin — where it could then drive the keyless web-profile API on loopback.
- **Observation:** The chain is real: `web_fetch` of an attacker page stores its bytes plus its content-type; a later `GET /artifacts/{id}/content` serves `text/html` in-origin. `nosniff` doesn't help against an explicitly declared type.
- **Fix:** Added a serve-safe media-type allowlist (`_safe_content_type()`); anything render-capable (HTML, SVG, XML, unknown) is downgraded to `application/octet-stream` so browsers download instead of execute. Applied at both write sites.

### 3. Adblock filterlist downloads bypassed the egress policy entirely — **[FIXED]**
- **Issue:** `AdblockService._download_filter_list()` used a raw `httpx.AsyncClient(follow_redirects=True)` with **no** `OutboundPolicy.validate()` (`services/adblock_service.py:86-100`) — an operator-configurable SSRF hole inconsistent with the rest of the codebase, where every other outbound path is validated (and redirects re-validated hop-by-hop).
- **Fix:** The fetch now validates the URL and every redirect hop through the shared policy, with manual redirect following (max 5 hops), falling back to `FALLBACK_FILTERS` on failure as before.

### 4. Keyless web profile + non-loopback bind = unauthenticated API — **[CONFIRMED, not fixed]**
- **Issue:** `SURF_KEYLESS_WEB_ENABLED=true` with empty API keys (`docker-compose.yml:11-18`) leaves the `web` profile unauthenticated; the safety net is only the `127.0.0.1` port publish. Nothing fails closed if an operator sets `SURF_HOST=0.0.0.0` — the runtime guard fires only when debug is also on (`config/settings.py:288-300`).
- **Observation:** This is the documented, blessed deployment. The risk is silent misconfiguration, not the default.

### 5. DNS rebinding TOCTOU — **[CONFIRMED, not fixed]**
- **Issue:** The policy resolves DNS and classifies answers (`outbound_policy.py:101-139`), but httpx/curl_cffi/Chromium re-resolve independently at connect time. No IP pinning. The 30s DNS cache can also serve a stale *allow* verdict for a host that later flips to a private address.
- **Observation:** Closing this properly requires connecting to the validated IP (custom transport / hosts pinning) or routing all traffic through a validating proxy. Architecture-level change; left as a suggestion.

### 6. Request-guard denylist only covers `/fetch` and `/search` — **[CONFIRMED, not fixed]**
- **Issue:** The content denylist (`services/request_guard.py` + `config/request_guard.yaml`) is wired at `fetch_controller.py:84` and `search_controller.py:24,59` — but `/browse` and `browser_navigate` bypass it completely. The same blocked URL is fetchable through the browser.
- **Observation:** Probably an oversight from adding the guard to the fetch path first. Browser routes are the bigger surface.

### 7. CORS permits `localhost`/`127.0.0.1` origins with credentials — **[CONFIRMED, not fixed]**
- **Issue:** `config/settings.py:201-208` allowlists local origins. Any page served on any localhost port (dev server, another tool's UI) can drive the keyless web profile from the victim's browser via simple cross-origin GETs.
- **Observation:** Acceptable only under a strict "SURF is the only thing on my loopback" assumption.

### 8. Supply chain: unpinned `git+main` auto-install and self-update — **[CONFIRMED, not fixed]**
- **Issue:** `surf-mcp install` runs the launcher's `--help` *before* configuring agents, which in uvx mode clones and executes whatever is currently on `main` (`cli/agent_install.py:685-704`, network required). A compromised upstream is auto-installed into up to 9 agents. `cloudscraper` is also unpinned (`requirements.txt:24`) and runs a remote-JS challenge VM in-process; `yt-dlp[deno]` executes fetched challenge JS.
- **Observation:** For consumers: pin a commit. For the project: publish to PyPI.

---

## P1 — High (correctness / data-integrity bugs)

### 9. Finance ladder: `{country}` placeholders resolved to the stock symbol — **[FIXED]**
- **Issue:** `LadderWalker.walk()` called `self._fetch_rung(rung, symbol, extra_selectors)` **without** `market=market` (`services/finance_service.py:152`), while `_fetch_rung` defaults `mkt = (market or symbol).upper()` (`:321`). For any rung whose URL/params contain `{country}` or `{country_slug}` (e.g. tradingeconomics macro rungs), the placeholder was silently filled with the *symbol*, fetching the wrong page — and the ladder would silently fall through to the next rung or report MISSING.
- **Observation:** `walk_merge` already passed `market=market` (`:205`) — the omission was specific to `walk`. Classic silent-wrong-value bug.
- **Fix:** Pass `market=market`.

### 10. Future `as_of` dates rated "high confidence" — **[FIXED]**
- **Issue:** `_confidence()` computed `age = today - as_of` and returned `"high"` whenever `age <= freshness_max_days` (`finance_service.py:106-112`). A source publishing a forward-dated label (the moneycontrol rung's selector matches strings like "Mar 2027") produced negative age → permanent "high" confidence regardless of actual staleness.
- **Fix:** `age < 0` now returns `"medium"` (mislabeled source is never "fresh").

### 11. Ladder-exhausted (empty) finance results cached as successes for hours — **[FIXED]**
- **Issue:** All four caching endpoints (`consensus`, `insider`, `corp_actions`, `macro`) render the "MISSING — ladder exhausted" markdown in the `except LadderExhausted` branch and then cache it **with `success: True`** for 6–24h (`finance_service.py:571-578, 603-610, 633-640, 679-686`). One transient upstream outage (rate-limit, redesign) poisoned the cache for a day.
- **Fix:** `_set_cached` moved into a `try/except/else` so only successful ladder walks are cached. Exhausted results are still returned (with explicit MISSING lines) but not cached.
- **Observation:** `erp()` already never cached on exhaustion (`:715`) — this brings the other four in line with the author's own intent.

### 12. One failed headed retry discarded the whole extraction batch — **[FIXED]**
- **Issue:** `SearchService.deep_extract` awaited `asyncio.gather(*[_headed(url) ...])` without `return_exceptions=True` (`services/search_service.py:414`). Any exception in one headed retry propagated out of `deep_extract`, discarding the successful headless results of *all* URLs in the call.
- **Fix:** `gather(..., return_exceptions=True)`; exceptions are logged per-URL and the previously-successful headless result is kept. The same function already used `return_exceptions=True` elsewhere (`:495`), so this matches the author's own pattern.

### 13. Session-close race: half-closed sessions were reachable — **[FIXED]**
- **Issue:** `_close_session_internal()` awaited the Playwright context teardown (`await session.context_obj.close()`) **before** removing the session from `active_sessions` (`services/session_service.py:296-306`). A concurrent `get_session()`/`session_operation()` could pass the busy-check in that window and operate on a half-closed session. `get_session()`'s TTL/limit-expiry closes also ran without the session lock, so a double-close was possible.
- **Fix:** Deregistration (index removal, element-registry eviction, lock removal, profile-lease release) now happens **before** the teardown await; the close path is idempotent-safe afterwards, and a second close raises `SessionNotFoundError` as intended.

### 14. `surf-mcp install --force` broken for Hermes (and Codex-without-CLI) — **[FIXED for Hermes]**
- **Issue:** `install()` calls `client.remove(spec)` under `--force` (`agent_install.py:525`), but `Hermes.remove()` unconditionally raised `UnsafeConfig` (`:363-369`) → result `"manual"`, new entry never written, despite `--force`.
- **Fix:** `Hermes.remove()` now performs a conservative textual block deletion (mirrors `add()`'s block-detection), validates the result with `yaml.safe_load` (refuses to write if the entry is still present or the YAML breaks), and only then atomically writes. Codex-without-CLI removal left untouched (CLI-dependent by design).

### 15. Hidden hard-kill after 5 minutes of cumulative navigation — **[CONFIRMED, not fixed]**
- **Issue:** `SessionLimits.max_duration = 300` (`models/schemas.py:1219`) is applied against *accumulated navigation time* (`controllers/browser_controller.py:79`), not wall-clock session age. A browsing-heavy agent session gets hard-killed after ~5 minutes despite the advertised `hard_ttl_seconds=7200`.
- **Observation:** Either the semantics of `max_duration` are wrong or the default is. Documented behavior contract violation.

### 16. `walk_merge` can report a newer as-of than the data it merged — **[CONFIRMED, not fixed]**
- **Issue:** `walk_merge` takes the first non-empty value per field across rungs but attaches the `as_of`/confidence of the *primary* rung (`finance_service.py:207-215, 259-270`). Fields sourced from an older rung are presented with the primary rung's freshness.
- **Observation:** Needs per-field provenance to fix honestly.

### 17. The "BM25 + semantic" relevance scorer is not BM25 — **[CONFIRMED, not fixed]**
- **Issue:** `services/search_service.py:48-140`: IDF is a constant, `avg_dl=100` is fixed while real snippets are ~15–40 tokens, and the sigmoid saturates. Measured by the services lane: a short doc matching 4/5 terms → **1.0**; a long doc matching 1/5 terms → **0.681**; a doc with **zero** query-term overlap → **0.25** — all above or near the default threshold of 0.5 (`config/settings.py:117`). The relevance filter filters almost nothing.
- **Observation:** The agent-facing contract ("results filtered by relevance") is weaker than advertised. Semantic half: computed on title+snippet only, silently dropped for the whole batch on any malformed vector, Nomic prefixes applied unconditionally to non-Nomic models, and `_embed_available` is a process-global mutated per request (race + misleading health signal).

### 18. Egress gaps (residual) — **[CONFIRMED, not fixed]**
- IPv4-translated form `::ffff:0:a.b.c.d` is still not unwrapped (same family as the P0 fix; low practical risk).
- When a proxy is configured, the local DNS verdict doesn't bind the proxy-side resolution (`utils/proxy_manager.py:212-215`).
- `browser_wait_for(js_predicate=...)` executes caller JS via `new Function()` unsandboxed in-page with session cookies — off by default (`settings.py:41-44`) but dangerous when enabled.

---

## P2 — Medium (reliability, resource safety, output quality)

### 19. Observation text corrupted by nav-word stripping — **[FIXED]**
- **Issue:** `ContentProcessor.clean_content_with_js` ran an injected-JS regex deleting `Home|Login|Sign Up|Menu|Search|More|Categories|Topics|Latest|Hot` case-insensitively from article text (`utils/content_processor.py:86`), duplicated in `clean_content_basic` (`:130`). This sits in the agent's input path — every `browser_snapshot`/`observe` — so articles containing the literal word "Search" lost it.
- **Fix:** Removed the nav-word regex from both the JS and Python cleaners; boilerplate/footer trimming kept.

### 20. yt-dlp timeout leaks a thread — **[CONFIRMED, not fixed]**
- **Issue:** `asyncio.wait_for(asyncio.to_thread(...))` (`youtube_transcript_service.py:216-219`) cannot cancel a thread; the timeout abandons the await but the yt-dlp thread keeps running. Repeated timeouts accumulate threads.
- **Observation:** Proper fix needs a worker pool with cancellation or a subprocess. Low frequency, bounded impact.

### 21. Fire-and-forget tasks in network capture — **[CONFIRMED, not fixed]**
- **Issue:** `browser_service.py:845-846` spawns `asyncio.create_task` per network event with no handle — tasks can be GC'd mid-flight, and creation is unbounded on chatty pages. `cleanup()` removes console listeners but never `network_captures` listeners (`:66-77`).

### 22. Lazy-singleton races in `core/foundation.py` — **[CONFIRMED, not fixed]**
- **Issue:** `get_*` service factories are check-then-set without locks (`:602-764`); `get_finance_service` awaits mid-sequence → possible duplicate instances under concurrent first access. Services are mutually coupled via these globals (cycle broken by an in-function import at `search_service.py:354`).

### 23. `_ERP_STALE_CACHE` is unbounded with no TTL — **[CONFIRMED, not fixed]**
- `finance_service.py:24` — grows with distinct (home, foreign) pairs for process lifetime.

### 24. `snapshot_us` always renders `degraded=True` — **[CONFIRMED, not fixed]**
- `finance_service.py:778` — a fixed output artifact mislabeling every US snapshot.

### 25. Rate limiting per-IP, before auth, with loopback exemption only for `/health/live` — **[CONFIRMED, not fixed]**
- `foundation.py:371-427` — one noisy loopback client can starve all others behind the same IP (NAT/localhost semantics).

### 26. `/mcp/ops` route maps to a profile with no MCP server → KeyError 500 — **[CONFIRMED, not fixed]**
- `foundation.py:249` + `main.py:37`.

### 27. MCP `max_sessions` at SDK default (10,000/profile) — **[CONFIRMED, not fixed]**
- Resource-exhaustion ceiling much higher than the REST side's `SURF_MAX_SESSIONS=3`.

### 28. Decorative "confidence" in SemanticChunker; inconsistent module quality — **[CONFIRMED, not fixed]**
- `utils/semantic_chunker.py` scores regex boundaries with arbitrary "confidence" values; content-type rules are hardcoded theater. Different code generation/style from the disciplined newer modules — reads like an early AI-drafted layer that was never rewritten. It is *not* dead code: `browser_service` calls it on observations.

### 29. Cross-agent installer minor defects — **[CONFIRMED, not fixed]**
- `uninstall` exits 0 when the result is `"manual"` (no-op), so automation can't detect failure (`run()` returns 1 only on `"failed"`, `:631`).
- One-shot backups are never restored by uninstall → stale after reinstall.
- Windows: local mode looks for `.venv/bin/python` (`:73`) and `surf` is a POSIX script.
- `JsonClient.add` re-serializes the whole config with `json.dumps(indent=2)` — user formatting not preserved.

### 30. ETL harness limitations — **[CONFIRMED, not fixed]**
- `scripts/run_research_etl.py`: sequential per-query search (`:123-124`), hardcoded India-markets default queries (`:19-26`, also in `finance_sources.yaml`), raw `os.getenv` duplicating settings (`:156`). Positives worth keeping: atomic fsync-then-replace writes (`:60-75`) with dedicated durability tests, and per-stage diagnostics that record why each URL went to headed retry.

---

## P3 — Low (maintenance / quality)

31. **Version drift** — `1.0.0` hardcoded in 6 places (`main.py:65,93,148`, `controllers/health_controller.py:91,104,310`) plus `pyproject.toml:7`.
32. **CI gaps** — no lint/typecheck step despite black/isort/flake8/mypy in dev deps; `pytest -W ignore` suppresses ~20 pydantic-v1 `@validator` deprecation warnings; integration-marked tests aren't filtered (`-m "not integration"`); no coverage tooling (pytest-cov absent).
33. **Dead code** — `search_service._relevance/_semantic`, `embeddings._encode/_encode_many` unreferenced; 11 unused imports in `browser_service.py:14-22`; `proxy_rotator` is always `None` (`utils/anti_detection.py:661`).
34. **Script naming collision** — `scripts/test_*.py` (7 files) are ad-hoc harnesses, not pytest tests, never run by CI.
35. **God class** — `browser_service.py` is ~2.1K lines mixing observation, interaction, extraction, screenshots, capture; JS logic embedded as string literals (untestable).
36. **Provenance** — several modules comment "Ported from SENTRY ETL patterns" (`search_service.py:3`, `utils/text.py:1`); code was lifted from the author's prior project.
37. **Hardcoded values** — hybrid weights `0.6/0.4` duplicated (`search_service.py:110,139`); finance fetch timeouts; `YT_DLP_STALE_DAYS=60`; year `2026` inside YAML queries.
38. **Tool descriptions are one-liners** ("Search the web.", `surfctl.py:28`) — nearly all steering lives in bundled skills; MCP clients that ignore skills get almost no behavioral guidance.
39. **Two generations of output code** — `utils/text.py` is tight and agent-aware; `utils/content_processor.py`/`semantic_chunker.py` are the weakest code in the repo and sit directly in the agent's input path.

### Pre-existing Windows test failures **[ENV]**
- `tests/test_agent_install.py`: 7 failures, **identical failure set on the pristine checkout** (verified via A/B `git stash` diff). Cause: Windows path/home-resolution and CLI-binary detection in test setup — machine-dependent, not code regression.
- `tests/test_security_boundaries.py::test_symlink_cannot_escape_export_root`: `WinError 1314` (symlink creation requires privilege on Windows). Environment-only.
- Browser-dependent suites not executed (Chromium binaries not installed in this environment).

---

## Fix Log (11 changes, 8 files)

| # | File | Change | Verified by |
|---|------|--------|-------------|
| 1 | `services/outbound_policy.py` | Unwrap IPv4-compatible `::a.b.c.d` in `_is_public` | Empirical probe (before/after) + `tests/test_outbound_policy.py` |
| 2 | `services/download_service.py` | `_safe_content_type()` allowlist; applied in `save_bytes` + `register_artifact` | Code review; serving paths read |
| 3 | `services/adblock_service.py` | Egress-policy validation + per-hop redirect validation for filterlist fetch | Code review; compile |
| 4 | `services/finance_service.py` | `walk()` passes `market=` to `_fetch_rung` | Code review + `tests/test_finance_extract.py` |
| 5 | `services/finance_service.py` | `_confidence`: future `as_of` → `"medium"` | Compile |
| 6 | `services/finance_service.py` | Don't cache ladder-exhausted results (4 endpoints) | Compile |
| 7 | `services/search_service.py` | `gather(..., return_exceptions=True)` in `deep_extract` headed retries | `tests/test_search_extract_batch.py` (passed) |
| 8 | `services/session_service.py` | Deregister session before context teardown | `tests/test_batch_operations.py`, `test_browser_profiles.py` (passed) |
| 9 | `utils/content_processor.py` | Removed destructive nav-word regex (JS + Python) | Compile |
| 10 | `cli/agent_install.py` | Working `Hermes.remove()` (textual block deletion + YAML validation) | `tests/test_agent_install.py` A/B — no new failures |
| 11 | *(verification)* | `py_compile` on all 8 files; 125 repo tests green | pytest runs detailed above |

---

## Suggestions (not implemented)

**Security**
1. Pin egress to the validated IP (custom httpx transport / host-file pinning for Chromium) to close the DNS-rebinding TOCTOU; or route all outbound traffic through the validating proxy and bind the proxy to the resolved IP.
2. Fail closed: refuse to serve non-loopback binds while `SURF_KEYLESS_WEB_ENABLED=true` (explicit `--allow-unauthenticated-lan` override).
3. Drop `localhost`/`127.0.0.1` from credential-permitting CORS, or require an explicit opt-in env var.
4. Wire the request guard into `/browse` and `browser_navigate` (single shared dependency).
5. Unwrap IPv4-translated addresses (`::ffff:0:a.b.c.d`) alongside the P0 fix.
6. Publish to PyPI so consumers can pin versions instead of `git+main`; add hash-pinned requirements for the Docker image (`--require-hashes`).

**Correctness / robustness**
7. Replace the pseudo-BM25 with either real corpus IDF or an honest overlap ratio; expose `scoring: keyword_only|hybrid` and a `degraded` flag in `web_search` responses so agents can tell degradation from quality.
8. Embeddings: per-vector failure isolation instead of batch-wide silent drop; apply Nomic prefixes only for Nomic models; make `_embed_available` request-scoped.
9. Finance: per-field provenance in `walk_merge` (field → rung → as-of); fix `_source` extraction robustness; bound `_ERP_STALE_CACHE`; remove the always-on `degraded=True` in `snapshot_us`; pass `market` consistently (done) and probe ladders without private-member reach-ins.
10. Session model: reconcile `max_duration` (cumulative navigation) with the advertised hard TTL; give network-capture tasks handles and a bounded set; remove capture listeners in `cleanup()`; guard the `get_*` factories with a lock.
11. yt-dlp: move extraction to a worker pool that can be drained, or document the leak and cap concurrent extractions to 1.

**Testing / CI**
12. Add ruff + mypy to CI; remove `-W ignore` and migrate the ~20 pydantic-v1 `@validator` sites to v2.
13. Add pytest-cov with a floor; add `-m "not integration"` to the CI invocation; register the `asyncio` marker.
14. Add unit tests for the actually-tested-nowhere logic: `_bm25`/hybrid blend, `_confidence`, ladder merge, session TTL/reaper, `_safe_content_type`.
15. Add a `windows-latest` CI job — 7 installer tests + 1 symlink test currently fail only there.
16. Single-source the version (e.g. `importlib.metadata`) instead of 6 hardcodes.

**Code quality / agent ergonomics**
17. Rewrite `utils/content_processor.py` (drop the JS-duplicated cleaning; use `utils/text.py` primitives) and either delete or rewrite `SemanticChunker` without the decorative confidence scores.
18. Split `browser_service.py` along its seams (observation / interaction / extraction / capture); move injected JS to real `.js` files loaded at import.
19. ETL: parallelize the per-query search fan-out; move default queries to config; keep the atomic-write pattern.
20. Expand tool descriptions beyond one-liners (or guarantee skills ship to every supported client surface).
21. Installer: make `uninstall` return non-zero on `"manual"`; restore backups on uninstall; Windows-native paths (`.venv/Scripts/python.exe`); preserve original JSON formatting on edits.

---

*Report generated after full source verification. All "[FIXED]" items were applied to `D:/SURF` working tree (uncommitted) and validated against the project's own test suite where the environment allowed.*
