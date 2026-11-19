# 03 — Query Engines: VPL & Keyword Search

Files: `src/vpl_parser.py`, `src/search_engine.py`, `src/duplicates.py`.
`dedupe`/`duplicates` group through `src/duplicates.py` (`find_duplicate_groups`)
— the same function the Duplicates tab calls (one query path; see 04 §1).

## 1. `vpl_parser.py` — the VPL pipeline language

The Search tab routes **every** query through this module (`search_page._to_pipeline`
prefixes bare keywords with `search `). Grammar overview: stages separated by `|`,
first stage must be a primary command (`search`, `where`, `stats`, `sourcetypes`,
`fieldsummary`, `dedupe`, `index …`, or a config command). `tag:"x"` / `tag:x` pairs are
scrubbed out of any search stage by `_extract_tag_filters` (quote-aware) and
re-entered as tag filters, so the query bar accepts `tag:urgent coffee`.

### Errors
`VplError(ValueError)` L38 — raised for *every* parse/translation failure with a
human-readable message (the UI shows `VPL: <msg>`). Also wraps ingestion errors
(`_run_config` L697).

### Field map — `COLS` L84–100
VPL name → `(sql column, value type)`:

| VPL field | SQL column | type |
|---|---|---|
| `ext` | extension | text |
| `name` | name | text |
| `path` | full_path | text |
| `size` | size_bytes | bytes |
| `modified` | modified_at_epoch | epoch |
| `created` | created_at_epoch | epoch |
| `md5` / `sha256` | md5 / sha256 | text |
| `category` | file_category | text |
| `type` | file_type | text |
| `tag` / `tags` | tg.tag | **tag** (`where tag==x` → `EXISTS` subquery (alias `tgf`); `stats … by tags` + the sidebar facet switch `FROM` to `JOIN tags tg`; not sortable, not aggregable) |
| aliases | `date`/`time` → modified_at_epoch; `file`/`filename` → name | |

Literal/unit regexes: `SIZE_RE` L102 (`500kb`, `1mb`, `2gb`, …), `TIME_RE` L103
(`s|m|h|d|w`), `DATE_RE` L104 (`YYYY-MM-DD`), multipliers `UNIT` L105 / `TUNIT` L106.
`DEFAULT_LIMIT = 1000` L108.

### Dynamic fields — `_Ctx` L47 / `_build_ctx(db, query)` L61
Per-query context adds `index → index_name` and `sourcetype → sourcetype`, then each
extraction rule from `IngestionStore.extracted_field_names()` registered as an
inlined expression `json_extract(extracted_json, '$.<name>')` (`add_json` L55 — the
expression is inlined into SQL, never bound as a parameter).
**`kv:` rule (L71–78):** an extraction whose plain name would shadow a built-in is
stored under `kv:<name>`; the parser keeps the `kv:` key only when the stripped name
already collides, skips if the final key exists anyway. So `where kv:size==…` works
while a shadowing bare name does not.

### Stage objects L113–163
`SearchStage(match)` 113 · `WhereStage(sql, params)` 117 · `SortStage(order)` 121 ·
`HeadStage(n)` 125 · `FieldsStage(cols)` 129 · `StatsStage(select, group)` 133 ·
`SourcetypesStage(limit)` 137 · `FieldSummaryStage(limit)` 141 · `DedupeStage(fast, limit)` 150 ·
`IndexesStage` 145 ·
`IndexAddStage(name, path_prefix, exts)` 148 · `IndexRmStage(name)` 152 ·
`SourcetypeAddStage(name, exts, path_contains, content_regex)` 156 ·
`ExtractAddStage(name, regex, sourcetype)` 161.
`_CONFIG_STAGES = (IndexAdd, IndexRm, SourcetypeAdd, ExtractAdd)` L526 — mutate
ingestion config at execute time.

### Pipe splitting — `_split_pipes` L168
Char scan with a single quote state; `'` or `"` opens, the same *unescaped* char
closes; `|` splits only outside quotes. A backslash before a quote (`\"`, `\'`)
marks it literal — it never opens or closes a quote run, so escaped quotes and
any `|` inside a quoted run stay literal. An unterminated quote raises
`VplError` naming the unclosed quote (the UI shows `VPL: <message>`) instead of
swallowing the rest of the query. Empty segments dropped.

### FTS normalization — `_normalize_fts` L188
Quoted runs copied verbatim; each alphabetic run: `and`/`or`/`not` (any case) →
uppercased; everything else unchanged (digits, `*` prefixes, parentheses, FTS5
syntax preserved). `_parse_search` L323 errors on empty terms. The normalized string
is wrapped as `(<match>)` and bound as the FTS5 `MATCH ?` argument — users get
`"phrase"`, `prefix*`, `AND/OR/NOT`, `-term`.

### Value conversion — `_convert_value(raw, vtype)` L213
1. Matching quotes stripped.
2. `bytes`: `SIZE_RE` → `n * UNIT`; bare digits → int; else VplError.
3. `epoch`: `TIME_RE` → `time.time() − n*TUNIT` (**relative = "older than"**:
   `7d`, `24h`, `2w`); `DATE_RE` → local midnight; bare number → raw epoch float;
   else VplError.
4. text: lowercased.

### Where grammar — `_WhereParser` L245 (recursive descent)
- Tokenizer `_TOK_RE` L240; operators `_OPS` L242: `==`/`=` → `=`, `!=` → `<>`,
  `> >= < <=` direct; `contains` handled as a word token.
- Precedence: `or` < `and` < atom; parentheses supported; joins parenthesized.
- `parse_comparison` L293: field must exist in the (extended) cols map, else
  `where: unknown field '<f>' (fields: …)`.
  - `contains` → `lower(col) LIKE '%value%'`.
  - `ext` comparisons strip leading dots both sides via `ltrim(col,'.')` (L307–308) —
    `ext==pdf` and `ext==.pdf` both work.
  - text equality (`=`/`<>`) is `lower(col) <op> ?` (case-insensitive); other
    comparisons raw.
- `_parse_where(body, cols)` L314 wraps SQL as `(<sql>)`, params tuple.

### Other stage parsers
- `sort` L330: comma list, `-field` or `field desc` for descending, default asc;
  unknown field / bad direction → VplError.
- `head` L349: digits only.
- `fields` L355: comma list; validated at execution.
- `stats` L365 with `_AGG_RE` L362: `^(count|sum|avg|min|max)(\(col\))?( as alias)?$`;
  body `… [by <field>]` (the **last** `by` wins; group must be a known field).
  `count` → `COUNT(*)`; other aggregates need a known **non-text** column
  (`size`, `modified`, `created`). Default alias `<func>_<col>`; duplicates rejected.
  Group column placed **first** in the select list.
- `sourcetypes [N]` L410 / `fieldsummary [N]` L414 via `_parse_limit` L401 (default 20).
- `dedupe [fast] [N]` L429 (`duplicates` alias) — `fast` switches to the fast-hash
  key `(hash, size_bytes)`; N caps the number of groups (default `DEFAULT_LIMIT`).
  Groups via `duplicates.find_duplicate_groups`; result columns `hash, count,
  size, paths` (JSON-encoded list) — one row per group, not per file.
- `index` L418: only `''`/`list` for the report form; dispatch L484 →
  `IndexesStage | add | rm|remove|delete`.
- `index add <name> <path-prefix> [exts=a,b]` L424 — name lowercased, `exts=`/`ext=`
  removed anywhere from the remainder.
- `index rm <name>` L440.
- `sourcetype add <name> [exts=…] [path=…] [content="regex"]` — at least one
  matcher; `content=` accepts double/single-quoted or bare values.
  ⚠️ the regex is matched against the `file_type` display string, not file content
  (see 04-data-layer.md).
- `sourcetype rm <name>` / `extract rm <name>` (also `remove`/`delete`) — remove
  the named rule, then `reindex_all()` re-derives index/sourcetype/extracted_json.
  `_dispatch_sourcetype`: `add` | `rm|remove|delete` | empty or numeric arg
  (report form, so `sourcetype 5` ≡ `sourcetypes 5`); any other sub → VplError
  (the old silent fall-through to the sourcetypes report was the F5 defect).
- `extract add <name> "regex(with (group))" [sourcetype=text]` — the only
  parser with backslash escapes (`\"` unescaped).

### `parse_vpl(query, db=None) -> list` L529
Empty → VplError. Field map = `_build_ctx(db, query).cols` **only when `db` is
given** (without a db, `index`/`sourcetype`/extracted fields are unknown fields).
Each segment: first word = command, unknown → VplError with command list. `where`,
`sort`, `stats` receive the cols map. Pipeline must contain ≥1 primary stage
(`SearchStage, WhereStage, StatsStage, SourcetypesStage, FieldSummaryStage,
DedupeStage, IndexesStage` or any config stage).

### SQL translation & execution
`VplResult(df, summary, total)` L582.

`_build_base(stages, ctx)` L587: all search matches AND-joined `(m1) AND (m2)`;
all where SQLs AND-joined (default `1=1`), params in stage order.
With a search stage: `FROM files f JOIN content ON f.id = content.file_id WHERE
content MATCH ? AND <wheres>` (FTS expr is `params[0]`); without: `FROM files f WHERE <wheres>`.

`add_time_range(stages, min_epoch, max_epoch)` L606 appends a `WhereStage` on
`modified_at_epoch` — no-op for config pipelines.
`vpl_count(db, stages)` L624 · `vpl_field_counts(db, stages, field, limit=12)` L632
(`GROUP BY <col> ORDER BY n DESC`, unknown field → VplError).

**Timeline:** `_TIMELINE_LADDER` L645 = 1m,5m,15m,1h,3h,6h,1d,3d,7d,30d.
`vpl_timeline(db, stages, max_buckets=40)` L648: MIN/MAX of modified; bucket width =
first ladder value with `span/width ≤ 40` (else 30d); then
`SELECT (CAST(modified_at_epoch/? AS INTEGER)*?) AS b, COUNT(*) GROUP BY b` →
`[(bucket_epoch, count)]`.

**Reports:**
- `_run_index_list(db)` L683 — row 0 = the DB path with file count / with-content /
  total size; then top-20 pseudo-index roots (first two path components of file
  paths) by file count. Columns `index, files, with_content, total_size`.
- `fieldsummary N` L777 — over `_SUMMARY_FIELDS` L669 (13 columns): per field
  `distinct` + `coverage %`.
- `sourcetypes` L770 — `GROUP BY extension, file_type ORDER BY count DESC LIMIT ?`.
- `stats` L792 — `SELECT <select> {base} GROUP BY <group> ORDER BY 2 DESC LIMIT 500`
  (group col first in select ⇒ `ORDER BY 2` sorts by the first aggregate).
- `dedupe [fast] [N]` L800 — `duplicates.find_duplicate_groups(db, scope=(base,
  params), fast_hash, limit)`: ONE query path with the Duplicates tab (04 §1).
  With search/where stages the grouped set is scoped to their FROM/WHERE
  fragment (plus the time-range where); a bare `dedupe` groups the whole index.
  `fast` keys on (hash, size); result rows are GROUPS (`hash, count, size,
  paths` — JSON list) and `total` is the group count, not a file count.
- Config commands → `_run_config` L706: applies each stage to `IngestionStore`,
  then `reindex_all()`; `IngestionError` → `VplError`. Result df column `action`.

### `run_vpl(db, stages, default_limit=1000)` L742 — execution order
1. Any config stage → `_run_config` short-circuit (L747).
2. Stage selection L752–759: all search/where stages; **last** sort/fields/stats/
   sourcetypes/fieldsummary/dedupe; `head = min(all heads)`; **first** IndexesStage.
3. `index list` branch L764.
4. Report branches (sourcetypes / fieldsummary / stats / dedupe) above; else file
   rows L816-818: default `ORDER BY bm25(content) ASC` when searches exist (best
   relevance first), else `modified_at_epoch DESC`; `SELECT f.* {base} ORDER BY
   <order> LIMIT head`.
5. Extracted fields surfaced as DataFrame columns L822-833 (`SELECT id,
   extracted_json WHERE id IN (…)`; keys added unless the column already exists).
6. `total` L834 = `len(df)`; re-counted via `vpl_count`-style query only when the
   head cap was hit.
7. `fields` applied last L840: unknown *and unbuildable* names → VplError; names
   buildable in `ctx.cols` but absent from the result (e.g. `ext` vs `extension`)
   are **silently dropped**; output order follows the request.
8. `summary` L847 = ` | `-joined per-stage renderings.

### Gotchas
- Multiple search/where stages AND-combine; only the **last** sort/fields/stats/
  report stage counts; smallest `head` wins.
- No filesystem re-scan after config commands — `reindex_all()` rewrites derived
  columns only.

## 2. `search_engine.py` — `SearchEngine` (history + suggestions substrate)

The live Search tab uses this class mainly for **history**; the query itself goes
through VPL. The natural-language keyword path that used to live here
(`parse_query`, `build_fts_query`, `build_metadata_filter`, the fuzzy-matching
helpers, the `NEAR()` proximity helpers, the metadata-only search fallback and
the nested `SavedSearches` class) was **retired in F2** — it was effectively
dead: fuzzy keywords were appended *after* `build_fts_query` (info-only, never
affected results), `paths` tokens fed no filter, and `SavedSearches` created a
`saved_searches` table that name-collided with the richer one owned by
`saved_searches.py` (whichever module inited first won).

### `search(query, limit=100, offset=0) -> (results, total, query_info)`
Tokenizes the query into its whole words (3+ chars), joins them with spaces
(FTS5 implicit AND) and runs one `db.search_files` MATCH; `file_id` stays
UNINDEXED, so numeric words cannot match an id (guarded by
`test_regressions.py`). A failing MATCH degrades to `(results=[], total=0)`
and is logged, not swallowed. `query_info` = `{raw_query, keywords}` — the
parsed-filter dict is gone. Date/size/file-type words act as literal text
only; range/type filtering belongs to VPL (`where size>1mb`, `ext==…`).

### Accessors & vocabulary
Lazily exposes `SearchHistory` (`get_search_history`) and `SearchSuggestions`
(`suggestions_manager`) only — the `SavedSearches` class/accessor and the
never-called `SearchFeedback` accessor (`get_search_feedback`) were removed
with the engine. `DATE_WORDS`/`SIZE_WORDS`/`FILE_TYPE_WORDS` are completion
vocabulary for `get_keyword_suggestions`, not query filters.

### Result row shape
`dict(row)` of `files` (+ `rank` on the FTS path): `id, name, full_path, size_bytes,
size_human, md5, sha256, extension, file_type, file_category, created_at,
modified_at, accessed_at, content_available, content_preview,
created_at_epoch, modified_at_epoch, accessed_at_epoch` — plus `index_name,
sourcetype, extracted_json` after `ingestion.py` has run its `ALTER`s.

### Suggestions & feedback
- `get_keyword_suggestions(prefix, limit=10)` returns static keyword
  completions (dates/sizes/file types). Fixed (task F1): this method and the
  lazy manager accessor `suggestions_manager()` were both named
  `get_search_suggestions` (the shadowing pair made the accessor unreachable
  and the `TypeError` inside `get_search_suggestions_for_prefix` invisible);
  they are now distinct names and all three dynamic sources — indexed
  content, search history, and counted popular terms — are reachable.
  Branch failures are logged via the `search_engine` module logger.
- `highlight_terms(text, terms, max_length=200)` — removed in F2 (was dead:
  unused by the UI; `search_page` does its own `re.sub` bolding).
- `create_search_engine(db)` factory.

### Scope corrections (for other docs)
- Timeline bucketing and field counts live in **`vpl_parser.py`**, not here.
- CSV export is a Streamlit-UI concern (`search_page.py` L254, L269), not an engine feature.
