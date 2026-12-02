# 06 — Testing, Environment & Known Quirks

## 1. Environment & running

- **Python:** `pyproject.toml` requires ≥3.13; `requirements.txt` pins
  streamlit ≥1.50 <2, pandas, plotly, watchdog, send2trash, and the document
  parsers (PyPDF2, python-docx, openpyxl, python-pptx, beautifulsoup4, py7zr).
- **Run:** `streamlit run src/verboseFC.py` (or `cd src && streamlit run
  verboseFC.py`). `.streamlit/config.toml`: `address="127.0.0.1"`,
  `headless=true`, usage stats off — the app is localhost-only with no auth;
  do not change the address without adding auth.
- **Entry point:** `main()` in `src/verboseFC.py` L315.
- **Index DB:** `~/.verbosefc/verbosefc_index.db` (Persistent Index on — default)
  or `<tempdir>/verboseFC_<pid>.db` (off). Deleting the file wipes the index;
  saved searches, schedules, ingestion rules and watch alerts live in the same
  file (but survive `clear_all()`).
- **Headless scheduled searches (no app running):**
  `*/5 * * * * cd ~/dev_archive/Verbose_fc/src && python scheduled_runner.py`
  — runs every due saved search against the persistent DB.

## 2. Test suite

Twelve test files in `src/`, all **dual-mode**: each suite's checks live in a
`main()` reached through a `def run(): ...` wrapper + `if __name__ ==
"__main__"` guard, and a `test_script()` wrapper calls the same `run()` — so
every file runs BOTH as a plain script (`cd src && python test_vpl.py` —
unchanged behavior; failures raise or `sys.exit(1)`) AND under
`python -m pytest src/` (collected via the wrapper). The root `conftest.py`
keeps same-dir imports working (adds `src/` to `sys.path`) and repairs the
multiprocessing main-module state that the Streamlit `AppTest` suite
(`test_gutter.py`) leaves behind — without that heal, a single-process
`pytest src/` run poisons `ScanController`'s hash `ProcessPoolExecutor` for
every suite that follows (spawn workers re-import the deleted temp
`test_gutter` app script as `__main__` and die with `BrokenProcessPool`).

One-command runners, from the repo root: `bash run_tests.sh` (each file as a
plain script in a fresh interpreter, fail-fast) or `bash run_tests.sh
--pytest` (one `python -m pytest src/` process; needs pytest). `PYTHON=<exe>`
overrides the interpreter pick.

| File | Covers |
|---|---|
| `test_walk.py` (37 L) | `ScanController` walk semantics: `.Trash`/`$RECYCLE.BIN` pruned; `max_depth=3` yields exactly `keep/ok.txt` + `keep/sub/deep.txt`; `max_depth=1` yields nothing for a no-root-files fixture. |
| `test_vpl.py` | VPL parser/executor over shared fixture `make_db()` (imported by other tests): `search` (phrase, `not`, OR), `where` on ext/size (`3mb`)/relative time (`7d`)/`contains`, `sort -size`, `head`/`tail` (file rows and report-row slicing), `top N [field]` alias (≡ `sort -<field> | head N`), `bucket <span>` + `timechart count [by ext]` (ladder bucketing against hand-computed bounds; timechart ≡ `bucket 1d` on the fixture), `stats count by ext`, `stats sum(size) as total`, `fields`, `date`/`file` aliases, `vpl_count`/`vpl_field_counts`/`vpl_timeline` (bucket width %60), `add_time_range`, `sourcetypes` (incl. scoped), `fieldsummary 3`, `index list`, `dedupe`/`duplicates` group queries (full-hash + fast mode, scoped and unscoped), `sourcetype rm`/`extract rm` (add→rm round-trips, including the duplicate-add case — one rm clears every row with that name), tag round-trips (F11: `tag:` filter, mid-stage `tag:` keeps FTS terms on both sides, `stats count by tags`, fieldsummary facet), quote-aware pipe splitting (F4) and a trailing battery of 23 `VplError` cases (unknown command/field/size/span, orphan `head`/`tail`, two report stages stacked, two window stages stacked, `sort`/`top` after a report stage, bad dedupe mode, `tag` sort/sum). |
| `test_ingestion.py` | `IngestionStore` + VPL integration: derived defaults (`default` / category sourcetype); index rules (prefix+exts, dup rejection, `default` rejection); sourcetype matchers, priority tie → first-added wins; field extraction (first capture group wins; no-group and bad-name rejection; reserved name → `kv:size`); `stats count by index/sourcetype`; `fieldsummary` coverage; config commands (`index add/rm`, `sourcetype add/rm`, `extract add/rm`) + error cases; delete-rule re-derive (duplicate-name rules cleared in one rm); `index_stats`/`extracted_field_stats`. |
| `test_tags.py` | `SearchDatabase` tag CRUD (add/remove/for/search_by_tag: UNIQUE no-op re-add, case-folded storage+lookup, no orphan tags onto missing files) + cascade honesty: `delete_file`/`delete_file_by_path` (the `file_actions` purge path — `move_files_out` + by-path purge) and `clear_all` all leave zero `tags` rows pointing at gone `files` rows. |

| `test_saved.py` (67 L) | `SavedSearchStore`/`time_range_bounds`: range mapping incl. custom `YYYY-MM-DD..YYYY-MM-DD`; save/list with invalid-VPL rejection at save time; `run_saved` count; `set_schedule` + `run_due` interval math; `recent_runs`/`unseen_runs`; broken query recorded in `scheduled_runs.error` instead of raising; `delete` cascades runs. |
| `test_gutter.py` (79 L) | Streamlit `AppTest` headless test of the search-bar line-number gutter in `search_page.render_search_tab` (absent at `q_area_h==44`, `<div class="vfc-gutter">1</div>` expanded, `1<br>2<br>3` for 3-line query, query text never mutated, disappears on collapse; `FakeDB`/`FakeStore`). |
| `test_integration.py` (121 L) | End-to-end smoke: `ScanController` + `FileIndexer.index_files(skip_unchanged=True)` single walk (4 files, one sha256 duplicate group, md5 disabled → empty); re-scan `skipped=4/indexed=0`; fast hashing (`fast_limit=1024`); cancel mid-scan → partial results + status `cancelled`; pause/resume completes 600 files; `add_alert`/`acknowledge_all_alerts`; `FolderWatcher` fires a `created` event; `backup_move` mirrors relative path and deletes the original. |
| `test_regressions.py` | The 11/05 fixes + F-wave additions, numbered `check()` sections (exit 1 on failure): numeric query can't match `file_id` (UNINDEXED); legacy FTS table rebuilt in place (rows kept, false positive gone); content size cap enforced (`content_available==0`, `content_skipped==1`); archive member count cap (`MAX_ARCHIVE_ENTRIES`) + per-member read cap (`ARCHIVE_MEMBER_READ_BYTES`); single-file text read bounded at `MAX_CONTENT_CHARS` even with `max_content_size=0`; `duplicate_mover_targets` refuses to move everything without a valid keeper; `get_all_files_meta` omits `content_preview`; match-centred previews + CSV/JSON export parity (F12); HTML/XML routed through BeautifulSoup before the plain-text path (F3: a successful parse returns stripped text, including empty for script-only and style-only pages; raw source only on read/parse failure); legacy-shaped file migrated on reopen (F7: reserved tables dropped, `category`→`query_type` renamed, rows kept) and `db_stats` renders on old and new files. |
| `test_fileops.py` (164 L) | `file_actions.move_files_out` batch mover: mirrored backup paths, missing files reported instead of moved, one unreadable file does not abort the batch, empty backup destination refuses to move, Trash action guarded where send2trash is available; plus `db.delete_file_by_path` — the index-row purge the File List applies to moved files; plus `file_actions.picker_options` — the cap + whole-index filter behind the File List pickers (default cap with count note, small lists untouched, matches past the capped prefix, case-insensitivity, over-cap notes, selected paths kept as options). |
Twelve files total: the engine suites listed above plus `test_ux.py`
(suggestions/feedback regression guards) and the two harness coverage suites
for F-wave features — `test_dupe_checker.py` (F9 `duplicates.py`: group keys,
full-vs-fast mode, md5 fallback, scoped-singleton exclusion, cross-copy drift
present/missing/new) and `test_watch_loop.py` (F10 `WatchIndexLoop`: happy
path — created/modified/deleted/moved, skip-unchanged rule, debounce re-arm —
and burst path — scan-active deferral, queue overflow/drain, alert-only
folder). `bash run_tests.sh` runs every file with one command.

Since the update-check feature the count is **fourteen**: `test_update_check.py`
covers `update_check.py` (fingerprint reaction, marker fetch from path/URL/
timeout, `check_update` statuses, the once-per-process daemon-thread state);
`test_update_apply.py` covers `update_apply.py` (safe-extract guards — traversal,
symlink and mixed archives abort whole extracts; fetch caps and shape refusals;
the marker↔bundle pairing gate in both directions; the git-clone refusal; the
staging cleanup policy including the died-swap exception; and the UI-side worker
state — never two workers, results land in the snapshot, Clear retires stale
results). It runs entirely offline: fake bundles arrive as `file://` URLs, and
`STAGING_ROOT`/`BUNDLE_URL`/`REMOTE_URL` are patched per run, so the suite
touches neither GitHub nor the real `~/verbosefc_updates`. The manual CLI
equivalent (from `src/`): `python update_apply.py --status | --fetch |
--fetch-apply`. Its last-check cousin: `test_update_check.py` fails the whole
suite when `src/RELEASE.json` goes STALE — changed shipped code without a
bumped marker is caught by the next test run: `python src/update_check.py
--bump` rewrites the marker; run it whenever a commit changes shipped `src/`
files (the marker declares what the bundle must be verified against, so a
stale marker blocks everyone's Update button, not just the tests).

When changing engine code, at minimum run `test_vpl.py`, `test_ingestion.py`,
`test_saved.py`, `test_regressions.py`, `test_integration.py` and `test_fileops.py`
(the last four touch real filesystems in temp dirs; `test_integration.py` also
exercises watchdog).

## 3. Known quirks, dead code & documented defects

Flag these when modifying code — several look like bugs but are current,
intended-to-survive behavior (regression-tested where noted).

### Engine semantics (intentional)
- Sourcetype `content_regex` matches the **`file_type` display string**, not file
  content (`ingestion.py` L313). Use `extract add` for content matching.
- Field-extraction rule's `sourcetype` filter compares against
  `files.file_category`, not the assigned sourcetype (`ingestion.py` L329).
- `SearchHistory.add(query_type=…)` wrote into the `category` column — fixed
  11/19: the column is `query_type` now (renamed in place on older DBs).
- `SchedulerThread.run` sleeps `interval` **twice** → ~40 s effective cadence
  (`saved_searches.py` L198–199).
- `fields` stage silently drops names that exist in `ctx.cols` but not in the
  result frame (e.g. `ext` vs `extension`) — `vpl_parser.py` L793.
- No WAL; all writers share `PRAGMA busy_timeout=10000` (`db.py` L71).
- `clear_all()` deliberately leaves `watch_alerts`, `saved_searches`,
  `scheduled_runs`, `ingest_*` untouched (`db.py` L552).

### Dead / unreachable code (candidates for cleanup, harmless today)
- ~~`content_extractor.py`: BeautifulSoup branch for `.html/.htm/.xml`~~ —
  FIXED 2026-11-19 (F3): markup suffixes dispatch before `TEXT_EXTENSIONS`.
  A successful parse returns the stripped text, including empty; raw source
  is only the read/parse-failure fallback.
- `search_engine.py`: retired (F2) — the whole NL keyword path was deleted:
  `parse_query`/`build_fts_query`/`build_metadata_filter`, fuzzy matching,
  proximity `NEAR()` handling, the metadata-only fallback (`search_files_by_metadata`
  removed from `db.py` too) and the nested `SavedSearches` class (its
  `saved_searches` table name-collided with `saved_searches.py`'s). `search()`
  is now a plain whole-word FTS MATCH. The F1 rename stands
  (`suggestions_manager()` + `get_keyword_suggestions()`). Since t_3e896ff8
  the popular-terms branch filters in SQL (`get_popular_terms_by_prefix`)
  and the VPL path (`search_page._execute` → `_count_search_terms`) records
  typed search terms. `search()` itself stays test-only.
- `verboseFC.py`: `export_results_csv`/`export_results_json` and
  `show_pdf_preview`/`show_file_preview` — deleted in F12 (never called). The
  events tab's inline `str(prev)[:600]` + per-term `re.sub` dump is gone too:
  previews now go through `search_page._page_previews`/`_match_snippet`, centred
  on the search-stage term list `_execute` stores (not where-clause field names),
  and CSV/JSON exports through `_export_payloads` into `st.download_button`.
- `AsyncIndexer.cancel_indexing` (cancelled a never-assigned attribute) and the
  unused `scan_runner.FULL/FAST/NONE` constants were deleted in F2.
- ~~`index_state` / `index_versions` / `search_cache` tables: created and cleared
  but never written~~ — **removed** in F7: the schema no longer creates them and
  `_drop_reserved_tables` drops them from older index files on open (nothing ever
  wrote them).

### UI-layer notes (see 02-ui-layer.md)
- Tab variables `main_tab5`/`main_tab6` now match display position (5th =
  Database, 6th = Watch) after F15 renamed the inverted pair.
- `_is_report(query)` checks *any* report stage, not the last stage.
- The Events-tab CSV buttons use unique keys `ev_csv` (report) and
  `ev_csv_results` (files) — branches are mutually exclusive anyway.
- `_test_regex` (ingestion_page) tests the regex against indexed
  `full_content` — NOT `file_type` (unlike the content_regex quirk above) —
  through the public `db.read_query()` helper, not `db._get_connection()`.
- Scan completion handler is guarded by `ScanController.claim_finished()`
  (one-shot, lock-protected), replacing the ad-hoc `controller._handled`
  attribute previously set from UI code (`verboseFC.py`).

## 4. Conventions observed in the codebase

- Schema ownership is centralized in `db.py::_initialize_schema`; module-local
  `_init_tables` only *extends* (ingestion columns, saved-search tables) and
  re-declares with `IF NOT EXISTS` so import order never matters.
- Long-running work always goes through events (`threading.Event`) +
  lock-protected snapshots polled by the UI; never block the ScriptRunner thread.
- UI never mutates file contents; destructive actions are gated by confirm
  checkbox + keeper guard + trash/backup semantics (05-services.md).
- All VPL failures funnel through `VplError` with user-facing messages.
