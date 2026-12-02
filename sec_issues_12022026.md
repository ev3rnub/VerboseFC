# Security code review — 2026-12-02

## Scope and threat model

Reviewed the production Python modules, Streamlit configuration, dependency declarations, and relevant tests: filesystem actions, scanning/watchers, SQLite/VPL, ingestion/regexes, scheduling, rendering/exports, document extraction, and updates.

The configured server address is **loopback-only**; CORS/XSRF protections are not explicitly disabled. This is a trusted, single-user file manager with no application authentication or filesystem sandbox. Reading arbitrary user-selected paths and explicit Open/Trash actions are intended capabilities, not automatically vulnerabilities. Network deployment would require authentication and authorization; localhost binding does not isolate other users on the same machine.

Severity reflects impact **with the stated prerequisites**, not unauthenticated internet exploitability. High = executable-integrity/arbitrary-write risk; Medium = conditional confidentiality/integrity loss or denial of service; Low = limited injection/privacy exposure.

## Findings

### SEC-01 — High: backup destination symlinks permit writes outside the selected folder

**Locations:** `src/file_actions.py:173-193`.

- **Prerequisite/impact:** An attacker can modify a shared/untrusted backup destination. Directory components and final destinations are followed as symlinks; the predictable timestamp fallback is opened without exclusive creation. The app can overwrite another file writable by its user, then delete the source.
- **Evidence:** A temporary `backup/docs` symlink redirected a backup into a sibling directory. A preplanted timestamp-fallback symlink then caused a harmless victim file to be overwritten. Independently, same-second collisions overwrite earlier backups even without an attacker.
- **Remediation:** Use a trusted private destination, directory-relative no-follow operations, and atomically reserved exclusive filenames. Reject symlink components and verify the copied file before unlinking the source; a resolve/check alone does not prevent races.

### SEC-02 — High, conditional: release verification excludes executable files that installation accepts

**Locations:** `src/update_check.py:64-78`; `src/update_apply.py:207,283-291,309`.

- **Prerequisite/impact:** An attacker can alter the delivered bundle but not the trusted marker, and the user installs a newer update in a non-git distribution. Unchecked packages/other executable payloads can run as the app user after relaunch despite verification. An ordinary network attacker cannot do this through the default validated HTTPS transport.
- **Evidence:** Adding `src/update_check/__init__.py` with a harmless constant did not change the trusted fingerprint. Installation succeeded; a fresh interpreter imported that unchecked package instead of verified `update_check.py`. The installed fingerprint still matched.
- **Remediation:** Authenticate a complete canonical runtime manifest, reject unexpected executable paths, and install exactly the authenticated payload. A checksum from a fully compromised release origin is not independent publisher authentication.

### SEC-03 — Medium: crafted spreadsheets bypass extraction resource limits

**Locations:** `src/content_extractor.py:153-166`; `src/indexer.py:183-184,345`.

- **Prerequisite/impact:** An attacker supplies an XLSX that the user scans with content indexing enabled. Sparse worksheet dimensions can force huge padded iteration and string accumulation in application threads, exhausting CPU/memory despite the compressed-input size cap.
- **Evidence:** With openpyxl 3.1.5, a valid 4,843-byte XLSX containing only two populated cells and dimension `A1:XFD100` produced **1,638,423 characters**, exceeding `MAX_CONTENT_CHARS=500,000`. No exhaustion-scale workbook was used.
- **Remediation:** Enforce row/cell, decompressed-byte, and cumulative output budgets during parsing; close workbooks and isolate document parsers in killable, resource-limited processes. Other document branches also lack a common enforced output/deadline boundary.

### SEC-04 — Medium, conditional: updater ZIP expansion is unbounded before verification

**Locations:** `src/update_apply.py:125-126,137-178,283`.

- **Prerequisite/impact:** A malicious bundle reaches an explicit update attempt, such as through a compromised separately configured bundle mirror. The download cap limits compressed bytes only; disk/CPU exhaustion occurs before the fingerprint gate.
- **Evidence:** A 4,309-byte ZIP passed a 32,768-byte download cap and expanded to 4,194,312 bytes. Larger expansion has no configured limit; large-scale disk exhaustion was not attempted.
- **Remediation:** Enforce member-count, per-member, and aggregate expanded-byte budgets, checking metadata and actual streamed bytes. Abort and clean staging before exceeding limits.

### SEC-05 — Medium, conditional: index permissions can expose private source content

**Locations:** `src/db.py:57-69`; `src/verboseFC.py:403-406`.

- **Prerequisite/impact:** Another local user can traverse the index's parent directories. Creation uses ambient permissions rather than owner-only storage, exposing plaintext extracted content, filenames, and queries even when sources are private.
- **Evidence:** Under umask `022`, indexing a mode-`0600` source created a mode-`0644` SQLite database containing its plaintext. New persistent directories similarly default to `0755`. This does **not** prove another user can traverse this machine's home or macOS per-user temporary directory.
- **Remediation:** Create/validate an owner-only `0700` index directory and `0600` database/sidecars; protect existing indexes too. Replace PID-based temporary database names with securely allocated private locations, reject pre-existing symlinks, and clean temporary indexes on shutdown.

### SEC-06 — Medium: extraction regexes permit content-triggered catastrophic backtracking

**Locations:** `src/ingestion.py:136-141,238,356`; `src/ingestion_page.py:232-243`.

- **Prerequisite/impact:** A trusted user has installed a vulnerable extraction regex; an attacker supplies matching adversarial content that later undergoes re-derivation, or the user tests that regex against indexed content. Compile-only validation provides no execution bound; Python backtracking can monopolize CPU and stall the app.
- **Evidence:** In isolated database child processes, `(a+)+$` took about 0.015 seconds on 19 bytes, 0.239 seconds on 23 bytes, and exceeded a hard two-second timeout on 27 bytes.
- **Remediation:** Use a linear-time regex engine where compatible, or killable isolated workers with strict deadlines/input budgets. Bound both the regex tester and persisted rules; a thread timeout alone cannot stop a running match.

### SEC-07 — Medium: special files can indefinitely block hashing and scan completion

**Locations:** `src/scan_runner.py:42,224-227,244`; `src/indexer.py:78`.

- **Prerequisite/impact:** Someone can place a FIFO or similar special file in a scanned directory on POSIX. The scanner accepts every filename and opens it as a normal file; FIFO open/read can block indefinitely. Completion and cancellation depend on blocked futures returning.
- **Evidence:** Hashing a temporary FIFO with no writer remained blocked until an isolated child was terminated after one second. No persistent blocked process was left running.
- **Remediation:** Reject non-regular files using descriptor-level checks and an explicit symlink policy; prevent check/open races and bound worker lifetimes.

### SEC-08 — Medium: removing a watched folder fails to revoke monitoring

**Locations:** `src/watcher.py:108-124`; `src/verboseFC.py:1151,1204-1211`.

- **Prerequisite/impact:** A user removes a watched folder expecting collection to stop. The code passes an event handler instead of the returned `ObservedWatch` to `unschedule()`, suppresses the exception, and hides the folder while its emitter remains active.
- **Evidence:** `unwatch()` returned success and listed no paths, but the real observer still had one active emitter. The UI also deletes the folder's Auto-index setting; remaining events then default to indexing enabled, including previously alert-only folders.
- **Remediation:** Retain and unschedule the actual watch object, verify revocation, discard queued events for removed roots, and default unknown/removed roots to indexing disabled.

### SEC-09 — Medium, conditional: CSV exports preserve attacker-controlled spreadsheet formulas

**Locations:** `src/search_page.py:373-381`; `src/verboseFC.py:613`.

- **Prerequisite/impact:** An attacker controls a filename or exported field; the user opens the CSV in a spreadsheet that interprets formula-leading cells. Formula evaluation and potentially external links depend on spreadsheet policy and user prompts.
- **Evidence:** A synthetic filename `=1+1` was exported unchanged by `_export_payloads()`. CSV quoting does not neutralize formulas. No spreadsheet execution or external request was attempted.
- **Remediation:** Offer spreadsheet-safe CSV that neutralizes formula-leading string cells, including relevant control/whitespace prefixes; retain JSON for lossless raw export and document the distinction.

### SEC-10 — Low: untrusted previews are interpreted as Markdown

**Locations:** `src/search_page.py:315-342,450-454,519`.

- **Prerequisite/impact:** An attacker supplies indexed text or names displayed in results. Markdown can inject deceptive links or image references into the application UI; supported external images may reveal viewing activity/browser network metadata. This is not a demonstrated JavaScript XSS or server-side SSRF.
- **Evidence/limit:** `_match_snippet()` preserved a synthetic Markdown image reference unchanged, which is passed to Markdown-capable `st.caption()`. Browser network behavior was not verified because browser/display validation was unavailable.
- **Remediation:** Render untrusted text literally or escape Markdown before controlled highlighting; disallow remote images and sanitize links.

## Related integrity/privacy risks

The earlier `issues_12022026.md` also documents two relevant confirmed failures: fast hashes survive a “full” rescan and can label distinct files as full duplicates; empty/metadata-only reindexing retains obsolete searchable text. Before destructive deduplication, verify fresh full content and keeper existence; do not trust prefix/stale digests, including MD5-only matches, against adversarial files. Purge superseded FTS text transactionally.

## Defenses checked and review limits

- Full baseline: `bash run_tests.sh --pytest` — **14 passed in 24.79 seconds**. Security fixtures used temporary synthetic data, bounded ZIP/XLSX sizes, and hard timeouts; no real sensitive files were read or altered.
- Query probes rejected CTE-wrapped DELETE/UPDATE, stacked statements, and malicious field/sort/aggregation fragments. Values are generally parameterized and query identifiers allowlisted; no reachable SQL injection was established.
- Open/Reveal use argument lists, not shell interpolation. Explicit user-requested opening of an untrusted executable remains unsafe by nature; do not run the app with elevated privileges.
- Updater tests exercise traversal/symlink rejection; default update URLs use HTTPS without observed certificate-validation bypasses. Configured HTTP/local mirrors are trusted deployment choices, not independently classified vulnerabilities.
- No application authentication means **do not expose this service to untrusted network clients** without an authenticated gateway and authorization/session isolation. Preserve XSRF/CORS protections.
- Dependency floors are broad and there is no hash-locked dependency set. Use reproducible locks and routine advisory scanning. **No dependency CVE/advisory audit was performed**; Bandit/pip-audit were unavailable, so no unsupported CVE claims are made.
- PDF/DOCX/PPTX/7z paths received static review only; optional parser availability was incomplete. No exhaustive fuzzing, Windows validation, live network penetration test, or working browser attack validation was performed.

This is a source-level security assessment with targeted validation, not a guarantee that every vulnerability has been found. Only this report was added; no fixes were applied.
