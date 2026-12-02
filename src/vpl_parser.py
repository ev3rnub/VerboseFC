"""Mini VPL — a small Splunk-like pipeline language for the VerboseFC index.

Grammar (stages joined by '|'):

    search <terms>            full-text terms (FTS5: "phrase", prefix*, AND/OR/NOT)
                              inline `tag:"x"` pairs filter by tag instead of
                              text: `search tag:"urgent"` (or bare `tag:urgent`)
    where <expr>              field filters joined by and/or, parentheses ok
                              fields: ext name path size modified created md5 sha256
                                      tag / tags (per-file tags; `tag==x` matches
                                      files carrying tag x; `tag!=x` excludes them)
                              ops: == != > >= < <= contains
                              values: pdf  "quarterly report"  1mb 500kb 2gb
                                      7d 24h (relative to now)  2025-01-15
    sort -size | sort size desc [,...]
    head N                      first N rows (after the ordering)
    tail N                      last N rows (after the ordering)
    top N [field]               alias for `sort -<field> | head N` (default field: size)
    fields name, size_human, modified_at
    stats count | sum(size) | avg(size) | min(size) | max(size) [as alias] by ext
                              `by tags` groups per tag (a file with two tags
                              counts in both groups)
    bucket <span>               per-bucket counts at a fixed width, e.g. bucket 1h
    timechart count [by ext]    count per time bucket (auto width), optional series split

    A pipeline may mix report stages only with a single head/tail slice; two report
    stages, two window stages (head/tail/top) or sort mixed with a report stage are
    rejected (the loser stage would otherwise be silently ignored).

    Introspection (report commands — summarize the index itself):
    index list                  the index db + top-level roots, with file counts
    sourcetypes [N]             distinct file types/extensions with counts (top N)
    fieldsummary [N]            available fields: distinct values + coverage %
    dedupe [fast] [N]           duplicate groups in the matched set: hash,
                                count, size, paths ('duplicates' is an alias;
                                'fast' groups on first-1MB-hash + size)

    Config (mutate ingestion rules, then re-derive every row):
    sourcetype rm <name>        remove a sourcetype rule (also: remove/delete)
    extract rm <name>           remove a field-extraction rule (also: remove/delete)

Example:
    search "quarterly report" not draft
    | where ext==pdf and size>1mb and modified>7d
    | sort -size | head 20 | fields name, size_human
    search error | dedupe            duplicate groups among matched files
"""

import json
import re
import time
from datetime import datetime
from typing import Dict, List, Optional, Tuple

import pandas as pd

from duplicates import find_duplicate_groups
from ingestion import DEFAULT_INDEX, IngestionStore


class VplError(ValueError):
    """Raised for any parse or translation error, with a human-readable message."""


# --- dynamic field map -------------------------------------------------------
# COLS is the static built-in map. When a pipeline references an ingestion
# field (`index`, `sourcetype`, or an extracted `user`/`kv:user`), the executor
# builds a per-query map that adds those as JSON-extracted SQL expressions.

class _Ctx:
    """Per-query context: the dynamic field map and any JSON params it needs."""

    def __init__(self, db):
        self.db = db
        self.cols: Dict[str, Tuple[str, str]] = dict(COLS)
        self.json_params: list = []

    def add_json(self, name: str, expr: str, vtype: str) -> None:
        """Register an extracted field as a JSON-extract expression under `name`."""
        self.json_params.append(expr)
        self.cols[name] = (f'({expr})', vtype)


def _build_ctx(db, query: str) -> _Ctx:
    """Extend the field map with ingestion fields referenced in `query`."""
    ctx = _Ctx(db)
    ctx.cols['index'] = ('index_name', 'text')
    ctx.cols['sourcetype'] = ('sourcetype', 'text')
    try:
        names = IngestionStore(db).extracted_field_names()
    except Exception:
        names = []
    for n in names:
        # `kv:<name>` is the query name for an extraction whose plain name would
        # shadow a built-in field; register it under the kv: name itself.
        key = n if n.startswith('kv:') and n[3:] in ctx.cols else \
            (n[3:] if n.startswith('kv:') else n)
        if key in ctx.cols:
            continue
        expr = "json_extract(extracted_json, '$." + n.replace("'", "''") + "')"
        ctx.add_json(key, expr, 'text')
    return ctx


# --- field map: VPL name -> (sql column, value type) -----------------------

COLS = {
    'ext': ('extension', 'text'),
    'name': ('name', 'text'),
    'path': ('full_path', 'text'),
    'size': ('size_bytes', 'bytes'),
    'modified': ('modified_at_epoch', 'epoch'),
    'created': ('created_at_epoch', 'epoch'),
    'md5': ('md5', 'text'),
    'sha256': ('sha256', 'text'),
    'category': ('file_category', 'text'),
    'type': ('file_type', 'text'),
    # 'tag' (the query name; 'tags' is its alias) is not a files column: the
    # executor translates tag comparisons into an EXISTS against the tags
    # table, and `stats … by tags` / the sidebar facet switch to an explicit
    # JOIN (alias `tg`). The 'tag' value type is what routes those paths and
    # keeps sort/stats-aggregate from treating it as a plain text column.
    'tag': ('tg.tag', 'tag'),
    'tags': ('tg.tag', 'tag'),
    # aliases
    'date': ('modified_at_epoch', 'epoch'),
    'time': ('modified_at_epoch', 'epoch'),
    'file': ('name', 'text'),
    'filename': ('name', 'text'),
}

SIZE_RE = re.compile(r'^(\d+(?:\.\d+)?)\s*(b|kb|mb|gb|tb)$', re.I)
TIME_RE = re.compile(r'^(\d+(?:\.\d+)?)\s*(s|m|h|d|w)$', re.I)
DATE_RE = re.compile(r'^(\d{4})-(\d{2})-(\d{2})$')
UNIT = {'b': 1, 'kb': 1024, 'mb': 1024**2, 'gb': 1024**3, 'tb': 1024**4}
TUNIT = {'s': 1, 'm': 60, 'h': 3600, 'd': 86400, 'w': 604800}

DEFAULT_LIMIT = 1000


# --- stages -----------------------------------------------------------------

class SearchStage:
    def __init__(self, match: str):
        self.match = match

class WhereStage:
    def __init__(self, sql: str, params: tuple):
        self.sql, self.params = sql, params

class SortStage:
    def __init__(self, order: str):
        self.order = order

class HeadStage:
    def __init__(self, n: int):
        self.n = n

class FieldsStage:
    def __init__(self, cols: List[str]):
        self.cols = cols

class StatsStage:
    def __init__(self, select: str, group: Optional[str]):
        self.select, self.group = select, group

class TailStage:
    """Window stage: keep the LAST n rows of the ordered result (mirror of head)."""
    def __init__(self, n: int):
        self.n = n

class BucketStage:
    """Report stage: per-bucket counts at one fixed span width (group stays None)."""
    def __init__(self, span: str, width: int, limit: int = 500):
        self.span, self.width, self.group, self.limit = span, width, None, limit

class TimechartStage:
    """Report stage: count per time bucket. width None = auto (ladder pick, same
    rule as vpl_timeline); group None or (field name, SQL expr) for a series split."""
    def __init__(self, width, group, limit: int = 500):
        self.width, self.group, self.limit = width, group, limit

class SourcetypesStage:
    def __init__(self, limit: int):
        self.limit = limit

class FieldSummaryStage:
    def __init__(self, limit: int):
        self.limit = limit

class DedupeStage:
    """`dedupe` — group the matched set by content hash (see duplicates.py)."""

    def __init__(self, fast: bool = False, limit: Optional[int] = None):
        self.fast, self.limit = fast, limit

class IndexesStage:
    pass

class IndexAddStage:
    def __init__(self, name: str, path_prefix: str, exts: str):
        self.name, self.path_prefix, self.exts = name, path_prefix, exts

class IndexRmStage:
    def __init__(self, name: str):
        self.name = name

class SourcetypeAddStage:
    def __init__(self, name: str, exts: str, path_contains: str, content_regex: str):
        self.name, self.exts, self.path_contains, self.content_regex = \
            name, exts, path_contains, content_regex

class ExtractAddStage:
    def __init__(self, name: str, regex: str, sourcetype: str):
        self.name, self.regex, self.sourcetype = name, regex, sourcetype

class SourcetypeRmStage:
    def __init__(self, name: str):
        self.name = name

class ExtractRmStage:
    def __init__(self, name: str):
        self.name = name


# --- helpers ----------------------------------------------------------------

def _split_pipes(query: str) -> List[str]:
    """Split on '|' outside quotes.

    A quote (`"` or `'`) opens a run closed only by the next *unescaped*
    matching quote; inside a run '|' is literal. A backslash before a quote
    (`\\"` or `\\'`) marks that quote as literal text — it neither opens
    nor closes a run. If the scan ends inside an unterminated run, raise
    VplError naming the unclosed quote instead of silently swallowing the
    rest of the pipeline.
    """
    parts, cur, quote = [], [], None
    i, n = 0, len(query)
    while i < n:
        ch = query[i]
        # escaped quote: literal character, never a quote boundary
        esc = ch == '\\' and i + 1 < n and query[i + 1] in '"\''
        if esc:
            cur.append(ch)
            cur.append(query[i + 1])
        elif quote:
            cur.append(ch)
            if ch == quote:
                quote = None
        elif ch in '"\'':
            quote = ch
            cur.append(ch)
        elif ch == '|':
            parts.append(''.join(cur))
            cur = []
        else:
            cur.append(ch)
        i += 2 if esc else 1
    if quote:
        raise VplError(f"unclosed {quote} quote - add a closing {quote} "
                       "or escape inner quotes with a backslash")
    parts.append(''.join(cur))
    return [p.strip() for p in parts if p.strip()]


# `tag:"x"` / `tag:x` pairs. The `tag:` key must start a word (nothing word-
# like or a colon directly before it), so `strategy:x` stays FTS text.
_TAG_PAIR_RE = re.compile(
    r"""(?<![\w:])tag:\s*(?:"([^"]*)"|'([^']*)'|([^\s]+))""", re.I)


def _extract_tag_filters(terms: str) -> Tuple[str, List[str]]:
    """Pull `tag:"value"` (or bare `tag:value`) pairs out of search terms.

    Quote-aware like _split_pipes: a quoted run is copied verbatim, so a
    phrase like "quarterly report" is never mangled and a literal
    `tag:urgent` typed inside quotes stays FTS text. Returns (rest, tags)
    where tags keeps input order and `rest` is what the FTS MATCH sees.
    """
    out, tags, i, n = [], [], 0, len(terms)
    while i < n:
        ch = terms[i]
        if ch in '"\'':
            j = terms.find(ch, i + 1)
            j = n if j == -1 else j + 1
            out.append(terms[i:j])
            i = j
            continue
        m = _TAG_PAIR_RE.match(terms, i)
        if m:
            val = (m.group(1) if m.group(1) is not None
                   else m.group(2) if m.group(2) is not None
                   else m.group(3) or '').strip().strip('"\'')
            if val:
                tags.append(val)
            out.append(' ')
            # Match.end() is an index into `terms`, not a length from `i`.
            # `i += m.end()` skips the terms after a tag: that did not start at 0.
            i = m.end()
            continue
        out.append(ch)
        i += 1
    return ' '.join(''.join(out).split()), tags


def _normalize_fts(terms: str) -> str:
    """Uppercase bare AND/OR/NOT outside quotes; keep everything else verbatim."""
    out, i, n = [], 0, len(terms)
    while i < n:
        ch = terms[i]
        if ch in '"\'':
            j = terms.find(ch, i + 1)
            j = n if j == -1 else j + 1
            out.append(terms[i:j])
            i = j
            continue
        m = re.match(r'[A-Za-z]+', terms[i:])
        if m:
            word = m.group(0)
            if word.lower() in ('and', 'or', 'not'):
                out.append(word.upper())
            else:
                out.append(word)
            i += len(word)
            continue
        out.append(ch)
        i += 1
    return ''.join(out).strip()


def _convert_value(raw: str, vtype: str) -> object:
    """Convert a VPL literal to a SQL parameter based on the column type."""
    raw = raw.strip()
    if raw.startswith(('"', "'")) and raw.endswith(('"', "'")) and len(raw) >= 2:
        return raw[1:-1]
    if vtype == 'bytes':
        m = SIZE_RE.match(raw)
        if m:
            return int(float(m.group(1)) * UNIT[m.group(2).lower()])
        if re.fullmatch(r'\d+', raw):
            return int(raw)
        raise VplError(f"'{raw}' is not a size (use e.g. 500kb, 1mb, 2gb or a byte count)")
    if vtype == 'epoch':
        m = TIME_RE.match(raw)
        if m:
            return time.time() - float(m.group(1)) * TUNIT[m.group(2).lower()]
        m = DATE_RE.match(raw)
        if m:
            return datetime(*map(int, m.groups())).timestamp()
        if re.fullmatch(r'\d+(\.\d+)?', raw):
            return float(raw)
        raise VplError(f"'{raw}' is not a time (use e.g. 7d, 24h or 2025-01-15)")
    return raw.lower() if raw else raw


# --- where expression parser (recursive descent) -----------------------------

_TOK_RE = re.compile(r"""\(|\)|==|!=|>=|<=|=|>|<|"[^"]*"|'[^']*'|[^\s()=!<>|]+""")

_OPS = {'==': '=', '=': '=', '!=': '<>', '>': '>', '>=': '>=', '<': '<', '<=': '<='}


class _WhereParser:
    def __init__(self, text: str, cols: Dict[str, Tuple[str, str]]):
        self.toks = _TOK_RE.findall(text)
        self.i = 0
        self.cols = cols

    def peek(self) -> Optional[str]:
        return self.toks[self.i] if self.i < len(self.toks) else None

    def next(self) -> str:
        if self.i >= len(self.toks):
            raise VplError("where: expression ended unexpectedly")
        t = self.toks[self.i]
        self.i += 1
        return t

    def parse(self) -> Tuple[str, tuple]:
        sql, params = self.parse_or()
        if self.peek() is not None:
            raise VplError(f"where: unexpected token '{self.peek()}'")
        return sql, params

    def parse_or(self):
        sql, params = self.parse_and()
        while (self.peek() or '').lower() == 'or':
            self.next()
            r_sql, r_params = self.parse_and()
            sql, params = f"({sql} OR {r_sql})", params + r_params
        return sql, params

    def parse_and(self):
        sql, params = self.parse_atom()
        while (self.peek() or '').lower() == 'and':
            self.next()
            r_sql, r_params = self.parse_atom()
            sql, params = f"({sql} AND {r_sql})", params + r_params
        return sql, params

    def parse_atom(self):
        tok = self.peek()
        if tok == '(':
            self.next()
            sql, params = self.parse_or()
            if self.next() != ')':
                raise VplError("where: missing ')'")
            return sql, params
        return self.parse_comparison()

    def parse_comparison(self):
        field = self.next().lower()
        if field not in self.cols:
            raise VplError(f"where: unknown field '{field}' "
                           f"(fields: {', '.join(sorted(self.cols))})")
        col, vtype = self.cols[field]
        op = self.next()
        if vtype == 'tag':
            # Tag comparisons never touch a column: == / contains become an
            # EXISTS over the tags table (a file with tag x carries tag x),
            # != becomes its negation. Alias `tgf` avoids capture by the
            # outer join alias `tg` when the pipeline also groups by tags.
            if op.lower() == 'contains':
                val = _convert_value(self.next(), 'text')
                return ("EXISTS (SELECT 1 FROM tags tgf WHERE tgf.file_id = f.id "
                        "AND lower(tgf.tag) LIKE ?)", (f"%{str(val).lower()}%",))
            if op not in _OPS or _OPS[op] not in ('=', '<>'):
                raise VplError(f"where: 'tag' compares with ==, != or contains "
                               f"(got '{op}')")
            val = _convert_value(self.next(), 'text')
            if _OPS[op] == '=':
                return ("EXISTS (SELECT 1 FROM tags tgf WHERE tgf.file_id = f.id "
                        "AND lower(tgf.tag) = ?)", (str(val).lower(),))
            return ("NOT EXISTS (SELECT 1 FROM tags tgf WHERE tgf.file_id = f.id "
                    "AND lower(tgf.tag) = ?)", (str(val).lower(),))
        if op.lower() == 'contains':
            val = _convert_value(self.next(), 'text')
            return f"lower({col}) LIKE ?", (f"%{str(val).lower()}%",)
        if op not in _OPS:
            raise VplError(f"where: unknown operator '{op}' (use == != > >= < <= contains)")
        val = _convert_value(self.next(), vtype)
        if field == 'ext':
            # Index stores '.md'; accept 'md' or '.md' by comparing without the dot.
            return f"ltrim({col}, '.') {_OPS[op]} ?", (str(val).lstrip('.'),)
        if vtype == 'text' and _OPS[op] in ('=', '<>'):
            return f"lower({col}) {_OPS[op]} ?", (val,)
        return f"{col} {_OPS[op]} ?", (val,)


def _parse_where(body: str, cols: Dict[str, Tuple[str, str]] = None) -> WhereStage:
    if not body.strip():
        raise VplError("where: empty expression")
    sql, params = _WhereParser(body, cols or COLS).parse()
    return WhereStage(f"({sql})", tuple(params))


# --- other stage parsers ------------------------------------------------------

def _parse_search(body: str) -> SearchStage:
    match = _normalize_fts(body)
    if not match:
        raise VplError("search: no terms (e.g. search \"quarterly report\" not draft)")
    return SearchStage(match)


def _parse_sort(body: str, cols: Dict[str, Tuple[str, str]] = None) -> SortStage:
    cols = cols or COLS
    parts = [p.strip() for p in body.split(',') if p.strip()]
    if not parts:
        raise VplError("sort: expected e.g. sort -size or sort size desc")
    frags = []
    for p in parts:
        toks = p.split()
        field, direction = toks[0], (toks[1].lower() if len(toks) > 1 else 'asc')
        if field.startswith('-'):
            field, direction = field[1:], 'desc'
        if field not in cols:
            raise VplError(f"sort: unknown field '{field}' (fields: {', '.join(sorted(cols))})")
        if cols[field][1] == 'tag':
            raise VplError(f"sort: '{field}' is a tag field and cannot be sorted on")
        if direction not in ('asc', 'desc'):
            raise VplError(f"sort: '{direction}' is not asc/desc")
        frags.append(f"{cols[field][0]} {direction.upper()}")
    return SortStage(', '.join(frags))


def _parse_head(body: str) -> HeadStage:
    if not re.fullmatch(r'\d+', body.strip()):
        raise VplError(f"head: expected a number, got '{body.strip()}'")
    return HeadStage(int(body.strip()))


def _parse_fields(body: str) -> FieldsStage:
    cols = [c.strip() for c in body.split(',') if c.strip()]
    if not cols:
        raise VplError("fields: expected e.g. fields name, size_human, modified_at")
    return FieldsStage(cols)


def _parse_tail(body: str) -> TailStage:
    if not re.fullmatch(r'\d+', body.strip()):
        raise VplError(f"tail: expected a number, got '{body.strip()}'")
    return TailStage(int(body.strip()))


def _parse_top(body: str, cols: Optional[Dict[str, Tuple[str, str]]] = None) -> List:
    """`top N [field]` — pipeline alias for `sort -<field> | head N`."""
    cols = cols or COLS
    toks = body.split()
    if not toks or not re.fullmatch(r'\d+', toks[0]) or len(toks) > 2:
        raise VplError(f"top: expected 'top N [field]', got '{body.strip()}'")
    field = toks[1].lower() if len(toks) > 1 else 'size'
    if field not in cols:
        raise VplError(f"top: cannot sort by '{field}' (fields: {', '.join(sorted(cols))})")
    return [SortStage(f'{cols[field][0]} DESC'), HeadStage(int(toks[0]))]


def _parse_bucket(body: str) -> BucketStage:
    """`bucket <span>` — per-bucket counts at a fixed width (e.g. `bucket 1h`)."""
    span = body.strip()
    m = TIME_RE.match(span)
    if not m:
        raise VplError(f"bucket: expected a span like 1h, 3d or 90m, got '{span}'")
    return BucketStage(span, int(float(m.group(1)) * TUNIT[m.group(2).lower()]))


_TC_RE = re.compile(r'^(?:count(?:\s+by\s+(\w+))?|by\s+(\w+))$', re.I)


def _parse_timechart(body: str,
                     cols: Optional[Dict[str, Tuple[str, str]]] = None) -> TimechartStage:
    """`timechart count [by <field>]` — count per time bucket (auto width)."""
    body = body.strip()
    m = _TC_RE.match(body)
    if not m:
        raise VplError(f"timechart: expected 'timechart count [by <field>]', got '{body}'")
    cols = cols or COLS
    group = (m.group(1) or m.group(2) or '').lower() or None
    if group and group not in cols:
        raise VplError(f"timechart: cannot group by '{group}' (fields: {', '.join(sorted(cols))})")
    return TimechartStage(None, (group, cols[group][0]) if group else None)


_AGG_RE = re.compile(r'^(count|sum|avg|min|max)\s*(?:\(\s*(\w+)\s*\))?(?:\s+as\s+(\w+))?$', re.I)


def _parse_stats(body: str, cols: Dict[str, Tuple[str, str]] = None) -> StatsStage:
    cols = cols or COLS
    m = re.match(r'^(.*?)(?:\s+by\s+(\w+))?\s*$', body, re.I)
    aggs_txt, group = (m.group(1) or '').strip(), (m.group(2) or '').lower() or None
    if not aggs_txt:
        raise VplError("stats: expected e.g. stats count by ext")
    if group and group not in cols:
        raise VplError(f"stats: cannot group by '{group}' (fields: {', '.join(sorted(cols))})")
    select_frags, seen_alias = [], set()
    for chunk in aggs_txt.split(','):
        am = _AGG_RE.match(chunk.strip())
        if not am:
            raise VplError(f"stats: cannot parse '{chunk.strip()}' "
                           "(use count, sum(size), avg(size), min(size), max(size))")
        func, col, alias = am.group(1).lower(), (am.group(2) or '').lower(), am.group(3)
        if func != 'count':
            if col not in cols:
                raise VplError(f"stats: {func}() needs a numeric field (size, modified, created)")
            if cols[col][1] in ('text', 'tag'):
                raise VplError(f"stats: {func}({col}) — {col} is not numeric")
            sql_col = cols[col][0]
        else:
            sql_col = '*'
        alias = alias or (f"{func}_{col}" if func != 'count' and col else func)
        if alias in seen_alias:
            raise VplError(f"stats: duplicate output column '{alias}'")
        seen_alias.add(alias)
        select_frags.append(f'{func.upper()}({sql_col}) AS "{alias}"')
    if group:
        gcol = cols[group][0]
        select_frags.insert(0, f'{gcol} AS "{group}"')
    return StatsStage(', '.join(select_frags), cols[group][0] if group else None)


# --- introspection stage parsers ----------------------------------------------

def _parse_limit(body: str, cmd: str, default: int = 20) -> int:
    body = body.strip()
    if not body:
        return default
    if not re.fullmatch(r'\d+', body):
        raise VplError(f"{cmd}: expected a number (e.g. {cmd} 10), got '{body}'")
    return int(body)


def _parse_sourcetypes(body: str) -> SourcetypesStage:
    return SourcetypesStage(_parse_limit(body, 'sourcetypes'))


def _parse_fieldsummary(body: str) -> FieldSummaryStage:
    return FieldSummaryStage(_parse_limit(body, 'fieldsummary'))


def _parse_dedupe(body: str) -> DedupeStage:
    """`dedupe` / `dedupe fast` / `dedupe N` / `dedupe fast N`.

    'fast' selects the fast-hash grouping key (first-1MB digest + size), the
    same mode switch the Duplicates tab uses; N caps the number of groups.
    """
    toks = body.split()
    if any(t.lower() == 'fast' for t in toks):
        toks = [t for t in toks if t.lower() != 'fast']
        fast = True
    else:
        fast = False
    if len(toks) > 1 or (len(toks) == 1 and not re.fullmatch(r'\d+', toks[0])):
        raise VplError(f"dedupe: expected 'dedupe [fast] [N]', got '{body.strip()}'")
    limit = int(toks[0]) if toks else None
    return DedupeStage(fast, limit)


def _parse_index(body: str) -> IndexesStage:
    if body.strip().lower() not in ('', 'list'):
        raise VplError(f"index: expected 'index list', got 'index {body.strip()}'")
    return IndexesStage()


def _parse_index_add(body: str) -> IndexAddStage:
    m = re.match(r'^(\S+)\s+(.*)$', body.strip())
    if not m:
        raise VplError("index add: expected 'index add <name> <path> [exts=pdf,log]'")
    name, rest = m.group(1).lower(), m.group(2)
    exts = ''
    em = re.search(r'\bexts?=([^\s]+)', rest)
    if em:
        exts = em.group(1)
        rest = rest[:em.start()] + rest[em.end():]
    path_prefix = rest.strip()
    if not path_prefix:
        raise VplError("index add: needs a path prefix (or exts=…) after the name")
    return IndexAddStage(name, path_prefix, exts)


def _parse_index_rm(body: str) -> IndexRmStage:
    name = body.strip().lower()
    if not name:
        raise VplError("index rm: expected 'index rm <name>'")
    return IndexRmStage(name)


def _parse_sourcetype_add(body: str) -> SourcetypeAddStage:
    m = re.match(r'^(\S+)\s+(.*)$', body.strip())
    if not m:
        raise VplError("sourcetype add: expected "
                       "'sourcetype add <name> exts=log path=/logs/ content=\"regex\"'")
    name, rest = m.group(1).lower(), m.group(2)
    exts = path_contains = content_regex = ''
    em = re.search(r'\bexts?=([^\s]+)', rest)
    if em:
        exts = em.group(1); rest = rest[:em.start()] + rest[em.end():]
    pm = re.search(r'\bpath(?:_contains)?=([^\s]+)', rest)
    if pm:
        path_contains = pm.group(1); rest = rest[:pm.start()] + rest[pm.end():]
    cm = re.search(r'\bcontent(?:_regex)?=("([^"]*)"|\'([^\']*)\'|(\S+))', rest)
    if cm:
        content_regex = cm.group(2) or cm.group(3) or cm.group(4) or ''
        rest = rest[:cm.start()] + rest[cm.end():]
    if not (exts or path_contains or content_regex):
        raise VplError("sourcetype add: needs exts=…, path=… or content=\"regex\"")
    return SourcetypeAddStage(name, exts, path_contains, content_regex)


def _parse_extract_add(body: str) -> ExtractAddStage:
    m = re.match(r'^(\S+)\s+("((?:[^"\\]|\\.)*)"|\'((?:[^\'\\]|\\.)*)\')'
                 r'(?:\s+sourcetype=(\S+))?\s*$', body.strip())
    if not m:
        raise VplError('extract add: expected '
                       'extract add <name> "regex(with (group))" [sourcetype=text]')
    name = m.group(1).lower()
    regex = (m.group(3) if m.group(3) is not None else m.group(4)) or ''
    regex = regex.replace('\\"', '"').replace("\\'", "'")
    sourcetype = (m.group(5) or '').lower()
    return ExtractAddStage(name, regex, sourcetype)


def _parse_sourcetype_rm(body: str) -> SourcetypeRmStage:
    name = body.strip().lower()
    if not name:
        raise VplError("sourcetype rm: expected 'sourcetype rm <name>'")
    return SourcetypeRmStage(name)


def _parse_extract_rm(body: str) -> ExtractRmStage:
    name = body.strip().lower()
    if not name:
        raise VplError("extract rm: expected 'extract rm <name>'")
    return ExtractRmStage(name)


# --- pipeline parse -----------------------------------------------------------

def _dispatch_index(body: str):
    sub = body.strip().split(None, 1)
    cmd = (sub[0].lower() if sub else '')
    rest = sub[1] if len(sub) > 1 else ''
    if cmd in ('', 'list'):
        return _parse_index(body)
    if cmd == 'add':
        return _parse_index_add(rest)
    if cmd in ('rm', 'remove', 'delete'):
        return _parse_index_rm(rest)
    raise VplError(f"index: unknown subcommand '{cmd}' (list | add | rm)")


def _dispatch_sourcetype(body: str):
    sub = body.strip().split(None, 1)
    cmd = (sub[0].lower() if sub else '')
    rest = sub[1] if len(sub) > 1 else ''
    if cmd == 'add':
        return _parse_sourcetype_add(rest)
    if cmd in ('rm', 'remove', 'delete'):
        return _parse_sourcetype_rm(rest)
    # `sourcetype [N]` and `sourcetype <digits>` mean the sourcetype report
    # (same as the plural `sourcetypes`); anything else is an unknown sub.
    if cmd == '' or cmd.isdigit():
        return _parse_sourcetypes(body)
    raise VplError(f"sourcetype: unknown subcommand '{cmd}' "
                   "(add | rm | <N> for the sourcetype report)")


def _dispatch_extract(body: str):
    sub = body.strip().split(None, 1)
    cmd = (sub[0].lower() if sub else '')
    rest = sub[1] if len(sub) > 1 else ''
    if cmd == 'add':
        return _parse_extract_add(rest)
    if cmd in ('rm', 'remove', 'delete'):
        return _parse_extract_rm(rest)
    raise VplError("extract: expected 'extract add <name> \"regex\" "
                   "[sourcetype=…]' or 'extract rm <name>'")


_STAGE_PARSERS = {
    'search': _parse_search, 'where': _parse_where, 'sort': _parse_sort,
    'head': _parse_head, 'tail': _parse_tail, 'top': _parse_top,
    'fields': _parse_fields, 'stats': _parse_stats,
    'bucket': _parse_bucket, 'timechart': _parse_timechart,
    'sourcetypes': _parse_sourcetypes, 'fieldsummary': _parse_fieldsummary,
    'dedupe': _parse_dedupe, 'duplicates': _parse_dedupe,
    'index': _dispatch_index, 'indexes': _dispatch_index,
    'sourcetype': _dispatch_sourcetype,
    'extract': _dispatch_extract,
}

# Commands that mutate ingestion config (run at execute time, not query time).
_CONFIG_STAGES = (IndexAddStage, IndexRmStage, SourcetypeAddStage, SourcetypeRmStage,
                  ExtractAddStage, ExtractRmStage)

# Stages that summarize the index instead of listing files: at most ONE per
# pipeline (run_vpl lets the last report stage win, so stacking them silently
# would half-apply the first — better to raise at parse time).
_REPORT_STAGES = (StatsStage, SourcetypesStage, FieldSummaryStage, IndexesStage,
                  BucketStage, TimechartStage)


def parse_vpl(query: str, db=None) -> list:
    if not query or not query.strip():
        raise VplError("empty query")
    cols = _build_ctx(db, query).cols if db is not None else COLS
    stages = []
    for raw in _split_pipes(query):
        cmd, _, body = raw.partition(' ')
        cmd = cmd.lower()
        parser = _STAGE_PARSERS.get(cmd)
        if parser is None:
            raise VplError(f"unknown command '{cmd}' "
                           f"(commands: {', '.join(_STAGE_PARSERS)})")
        if cmd == 'search':
            # `tag:"x"` pairs are tag filters wearing a search stage's
            # clothes: pull them out, keep the rest as FTS text, and let the
            # executor AND the tag filters in (a file must carry the tag
            # *and* match the text).
            rest, tags = _extract_tag_filters(body)
            if rest.strip():
                stages.append(_parse_search(rest))
            for t in tags:
                stages.append(_parse_where(f'tag == "{t}"', cols))
            continue
        parsed = (parser(body, cols) if cmd in ('where', 'sort', 'stats', 'top', 'timechart')
                  else parser(body))
        stages.extend(parsed if isinstance(parsed, list) else [parsed])

    reports = [s for s in stages if isinstance(s, _REPORT_STAGES)]
    if len(reports) > 1:
        names = ' | '.join(type(s).__name__[:-5].lower() for s in reports)
        raise VplError(f"pipeline has {len(reports)} report stages ({names}): only the "
                       "last one would win silently — use exactly one of stats / "
                       "timechart / bucket / sourcetypes / fieldsummary / index list")
    if any(isinstance(s, SortStage) for s in stages) and reports:
        raise VplError("sort (or the top alias, which expands to sort + head) does not "
                       "apply after a report stage — keep one 'head N'/'tail N' after "
                       "the report if you want to slice its rows")
    windows = [s for s in stages if isinstance(s, (HeadStage, TailStage))]
    if len(windows) > 1:
        raise VplError("pipeline has more than one window stage (head/tail/top): "
                       "only one may apply — use at most one")
    if not any(isinstance(s, (SearchStage, WhereStage, StatsStage, SourcetypesStage,
                              FieldSummaryStage, DedupeStage, IndexesStage, BucketStage,
                              TimechartStage, _CONFIG_STAGES))
               for s in stages):
        raise VplError("pipeline needs at least a search, where, or report command "
                       "(index list / sourcetypes / fieldsummary / dedupe / bucket / timechart)")
    return stages


# --- execution ----------------------------------------------------------------

class VplResult:
    def __init__(self, df: pd.DataFrame, summary: str, total: int):
        self.df, self.summary, self.total = df, summary, total


def _build_base(stages: list, ctx: _Ctx = None, tag_join: bool = False):
    """Shared FROM/WHERE fragment for a pipeline's search+where stages.

    tag_join adds `JOIN tags tg` — used when a query groups by the `tags`
    field (rows are then per (file, tag) pair, which is what `stats … by
    tags` counts). Tag *filters* need no join: they arrive as self-contained
    EXISTS subqueries (alias `tgf`) inside the where SQL.
    """
    searches = [s.match for s in stages if isinstance(s, SearchStage)]
    wheres = [s for s in stages if isinstance(s, WhereStage)]
    where_sql = ' AND '.join(w.sql for w in wheres) or '1=1'
    params: list = [p for w in wheres for p in w.params]
    # JSON-extracted field expressions are inlined into the SQL (not bound as
    # placeholders), so they never contribute params.
    joins = ' JOIN content ON f.id = content.file_id' if searches else ''
    if tag_join:
        joins += ' JOIN tags tg ON tg.file_id = f.id'
    if searches:
        match = ' AND '.join(f"({m})" for m in searches)
        base = f"FROM files f{joins} WHERE content MATCH ? AND " + where_sql
        params.insert(0, match)
    else:
        base = "FROM files f" + joins + " WHERE " + where_sql
    return base, tuple(params)


def add_time_range(stages: list, min_epoch, max_epoch) -> list:
    """Append a modified-time range (from the time picker) to a pipeline.
    Config pipelines (index add/rm, sourcetype add/rm, extract add/rm) ignore it."""
    if any(isinstance(s, _CONFIG_STAGES) for s in stages):
        return stages
    out = list(stages)
    conds, params = [], []
    if min_epoch is not None:
        conds.append('modified_at_epoch >= ?')
        params.append(min_epoch)
    if max_epoch is not None:
        conds.append('modified_at_epoch <= ?')
        params.append(max_epoch)
    if conds:
        out.append(WhereStage('(' + ' AND '.join(conds) + ')', tuple(params)))
    return out


def vpl_count(db, stages: list) -> int:
    """Total number of files matched by the pipeline's filters."""
    base, params = _build_base(stages)
    cur = db._get_connection().cursor()
    cur.execute(f'SELECT COUNT(*) AS n {base}', params)
    return cur.fetchone()['n']


def vpl_field_counts(db, stages: list, field: str, limit: int = 12) -> list:
    """Top values of a VPL field within the matched set: [(value, count), ...]."""
    ctx = _build_ctx(db, '')
    if field not in ctx.cols:
        raise VplError(f"field counts: unknown field '{field}'")
    col, vtype = ctx.cols[field]
    # The `tags` facet lists individual tags, not tag sets: with the tags
    # join every (file, tag) pair is one row, so a file tagged twice feeds
    # two buckets and the sidebar offers one drill-down per tag.
    base, params = _build_base(stages, ctx, tag_join=(vtype == 'tag'))
    cur = db._get_connection().cursor()
    cur.execute(f'SELECT {col} AS v, COUNT(*) AS n {base} '
                f'GROUP BY {col} ORDER BY n DESC LIMIT ?', params + (limit,))
    return [(r['v'], r['n']) for r in cur.fetchall()]


_TIMELINE_LADDER = [60, 300, 900, 3600, 10800, 21600, 86400, 259200, 604800, 2592000]


def _pick_bucket_width(span: float, max_buckets: int = 40) -> float:
    """Ladder rule: first width for which span/width fits in max_buckets buckets."""
    for cand in _TIMELINE_LADDER:
        if span / cand <= max_buckets:
            return cand
    return _TIMELINE_LADDER[-1]


def _auto_bucket_width(cur, base: str, params: tuple, max_buckets: int = 40):
    """Bucket width (seconds) covering the matched set's modified-time span,
    or None when the set is empty. Same ladder rule as vpl_timeline."""
    cur.execute(f'SELECT MIN(modified_at_epoch) AS lo, MAX(modified_at_epoch) AS hi {base}',
                params)
    row = cur.fetchone()
    lo, hi = row['lo'], row['hi']
    if lo is None or hi is None:
        return None
    return _pick_bucket_width(max(1.0, hi - lo), max_buckets)


def vpl_timeline(db, stages: list, max_buckets: int = 40) -> list:
    """Match counts bucketed by modified time: [(bucket_epoch, count), ...]."""
    base, params = _build_base(stages)
    cur = db._get_connection().cursor()
    w = _auto_bucket_width(cur, base, params, max_buckets)
    if w is None:
        return []
    cur.execute(f'SELECT (CAST(modified_at_epoch / ? AS INTEGER) * ?) AS b, COUNT(*) AS n '
                f'{base} GROUP BY b ORDER BY b', (w, w) + params)
    return [(r['b'], r['n']) for r in cur.fetchall()]


_SUMMARY_FIELDS = ['name', 'full_path', 'extension', 'file_type', 'file_category',
                   'size_bytes', 'md5', 'sha256', 'created_at', 'modified_at',
                   'content_available', 'index_name', 'sourcetype', 'tags']

# `tags` has no column to count: as a per-file scalar subquery it is the
# file's tag list (NULL when untagged), so `distinct` reads as distinct tag
# sets and `coverage` as the share of files carrying at least one tag.
_SUMMARY_EXPRS = {'tags': "(SELECT group_concat(tg.tag, ',') FROM tags tg "
                         "WHERE tg.file_id = f.id)"}


def _human_bytes(n) -> str:
    n = float(n or 0)
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if n < 1024 or unit == 'TB':
            return f"{int(n)} {unit}" if unit == 'B' else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def _run_index_list(db) -> pd.DataFrame:
    """`index list`: the index db itself + top-level path roots as pseudo-indexes."""
    cur = db._get_connection().cursor()
    cur.execute('SELECT COUNT(*) AS n, SUM(size_bytes) AS sz, '
                'SUM(content_available) AS c FROM files')
    r = cur.fetchone()
    rows = [{'index': db.db_path, 'files': r['n'], 'with_content': r['c'] or 0,
             'total_size': _human_bytes(r['sz'])}]
    cur.execute('SELECT full_path, size_bytes FROM files')
    roots: Dict[str, List[int]] = {}
    for fr in cur.fetchall():
        p = fr['full_path'] or ''
        parts = [x for x in p.split('/') if x]
        root = ('/' + '/'.join(parts[:2])) if p.startswith('/') else (parts[0] if parts else '(unknown)')
        agg = roots.setdefault(root, [0, 0])
        agg[0] += 1
        agg[1] += fr['size_bytes'] or 0
    for root, (n, sz) in sorted(roots.items(), key=lambda kv: -kv[1][0])[:20]:
        rows.append({'index': root, 'files': n, 'with_content': None,
                     'total_size': _human_bytes(sz)})
    return pd.DataFrame(rows)


def _run_config(db, cfg: list) -> VplResult:
    """Apply ingestion config commands, recompute derived columns, report."""
    from ingestion import IngestionError, IngestionStore
    store = IngestionStore(db)
    actions = []
    try:
        for s in cfg:
            if isinstance(s, IndexAddStage):
                store.add_index(s.name, s.path_prefix, s.exts)
                actions.append(f"index add {s.name} ({s.path_prefix})")
            elif isinstance(s, IndexRmStage):
                store.delete_index(_index_id(store, s.name))
                actions.append(f"index rm {s.name}")
            elif isinstance(s, SourcetypeAddStage):
                store.add_sourcetype(s.name, s.exts, s.path_contains, s.content_regex)
                actions.append(f"sourcetype add {s.name}")
            elif isinstance(s, SourcetypeRmStage):
                # Name-based: clear EVERY rule row with this name (the table
                # has no unique constraint; deleting only the first row left
                # duplicate rules active).
                if not store.delete_sourcetype_by_name(s.name):
                    raise VplError(f"sourcetype rm: no sourcetype named '{s.name}'")
                actions.append(f"sourcetype rm {s.name}")
            elif isinstance(s, ExtractAddStage):
                store.add_field(s.name, s.regex, s.sourcetype)
                actions.append(f"extract add {s.name}")
            elif isinstance(s, ExtractRmStage):
                if not store.delete_field_by_name(s.name):
                    raise VplError(f"extract rm: no extraction named '{s.name}'")
                actions.append(f"extract rm {s.name}")
        stats = store.reindex_all()
    except IngestionError as e:
        raise VplError(str(e))
    df = pd.DataFrame([{'action': a} for a in actions])
    summary = (f"applied {len(actions)} change(s); recomputed "
               f"{stats['updated']} file(s) — {stats['indexes']} index(es), "
               f"{stats['sourcetypes']} sourcetype(s), {stats['fields']} field rule(s)")
    return VplResult(df, summary, len(df))


def _index_id(store, name: str) -> int:
    for i in store.list_indexes():
        if i['name'] == name:
            return i['id']
    raise VplError(f"index rm: no index named '{name}'")


def _slice_window(df: pd.DataFrame, win) -> pd.DataFrame:
    """head keeps the first n rows, tail the last n (of the ordered result)."""
    if win is None or len(df) <= win.n:
        return df
    keep = df.head(win.n) if isinstance(win, HeadStage) else df.tail(win.n)
    return keep.reset_index(drop=True)


def run_vpl(db, stages: list, default_limit: int = DEFAULT_LIMIT) -> VplResult:
    """Translate the parsed pipeline to SQL and run it against the index."""
    # Config commands (index add/rm, sourcetype add/rm, extract add/rm) mutate
    # the ingestion settings, then recompute derived columns and report.
    cfg = [s for s in stages if isinstance(s, _CONFIG_STAGES)]
    if cfg:
        return _run_config(db, cfg)

    ctx = _build_ctx(db, '')
    searches = [s.match for s in stages if isinstance(s, SearchStage)]
    sort = next((s for s in reversed(stages) if isinstance(s, SortStage)), None)
    # parse_vpl rejects two window stages and window/sort/report mixes, so this
    # pick never has to choose between competing slices (no silent half-apply).
    win = next((s for s in reversed(stages) if isinstance(s, (HeadStage, TailStage))), None)
    head = win.n if isinstance(win, HeadStage) else default_limit
    win_tag = '' if win is None else f" | {type(win).__name__[:-5].lower()} {win.n}"
    fields = next((s for s in reversed(stages) if isinstance(s, FieldsStage)), None)
    stats = next((s for s in reversed(stages) if isinstance(s, StatsStage)), None)
    styp = next((s for s in reversed(stages) if isinstance(s, SourcetypesStage)), None)
    fsum = next((s for s in reversed(stages) if isinstance(s, FieldSummaryStage)), None)
    dedupe = next((s for s in reversed(stages) if isinstance(s, DedupeStage)), None)
    idx = next((s for s in stages if isinstance(s, IndexesStage)), None)
    bucket = next((s for s in reversed(stages) if isinstance(s, BucketStage)), None)
    tchart = next((s for s in reversed(stages) if isinstance(s, TimechartStage)), None)

    conn = db._get_connection()
    cur = conn.cursor()

    if idx:
        df = _slice_window(_run_index_list(db), win)
        return VplResult(df, 'index list' + win_tag, len(df))

    base, params = _build_base(stages, ctx)

    if styp:
        cur.execute(f'SELECT extension, file_type, COUNT(*) AS count {base} '
                    f'GROUP BY extension, file_type ORDER BY count DESC LIMIT ?',
                    tuple(params) + (styp.limit,))
        df = _slice_window(pd.DataFrame([dict(r) for r in cur.fetchall()]), win)
        return VplResult(df, f'sourcetypes top {styp.limit}' + win_tag, len(df))

    if fsum:
        cols = _SUMMARY_FIELDS[:fsum.limit]
        frags = ['COUNT(*) AS total']
        for i, c in enumerate(cols):
            expr = _SUMMARY_EXPRS.get(c, c)
            frags.append(f'COUNT(DISTINCT {expr}) AS d{i}')
            frags.append(f'COUNT({expr}) AS c{i}')
        cur.execute(f'SELECT {", ".join(frags)} {base}', tuple(params))
        row = cur.fetchone()
        total = row['total'] or 0
        rows = [{'field': c, 'distinct': row[f'd{i}'],
                 'coverage': (f"{round(row[f'c{i}'] * 100 / total)}%" if total else '0%')}
                for i, c in enumerate(cols)]
        df = _slice_window(pd.DataFrame(rows), win)
        return VplResult(df, 'fieldsummary' + win_tag, len(df))

    if bucket is not None or tchart is not None:
        # Time-bucket reports (`bucket <span>`, `timechart count [by <field>]`):
        # the user-callable form of the internal vpl_timeline bucketing — one row
        # per time bucket (and, with `by`, per bucket+series), oldest bucket first.
        # timechart picks its width from the ladder automatically; both cap output
        # at stage.limit rows (default 500, mirroring stats).
        t_w = tchart.width if tchart is not None else bucket.width
        if tchart is not None and tchart.width is None:
            t_w = _auto_bucket_width(cur, base, params)
            if t_w is None:                      # empty match set → no buckets
                return VplResult(pd.DataFrame(), 'timechart: count (empty result)', 0)
        t_limit = tchart.limit if tchart is not None else bucket.limit
        group = tchart.group if tchart is not None else None
        if group:
            gfield, gexpr = group
            sql = (f'SELECT (CAST(modified_at_epoch / ? AS INTEGER) * ?) AS _bucket, '
                   f'{gexpr} AS _series, COUNT(*) AS _count {base} '
                   f'GROUP BY _bucket, _series ORDER BY _bucket, _count DESC LIMIT ?')
            cur.execute(sql, (t_w, t_w) + params + (t_limit,))
            df = pd.DataFrame([{'bucket': r['_bucket'], 'series': r['_series'],
                                'count': r['_count']} for r in cur.fetchall()],
                              columns=['bucket', 'series', 'count'])
            label = f'timechart: count by {gfield}'
        else:
            sql = (f'SELECT (CAST(modified_at_epoch / ? AS INTEGER) * ?) AS _bucket, '
                   f'COUNT(*) AS _count {base} GROUP BY _bucket ORDER BY _bucket LIMIT ?')
            cur.execute(sql, (t_w, t_w) + params + (t_limit,))
            df = pd.DataFrame([{'bucket': r['_bucket'], 'count': r['_count']}
                               for r in cur.fetchall()],
                              columns=['bucket', 'count'])
            label = (f'bucket {bucket.span}' if bucket is not None else 'timechart: count')
        df = _slice_window(df, win)
        return VplResult(df, label + win_tag, len(df))

    if stats:
        # Grouping by tags counts (file, tag) pairs — one row per tag, so a
        # file tagged twice lands in two buckets. That's per-tag accounting,
        # which is what `count by tags` is for; `count by ext` stays per-file.
        if stats.group == 'tg.tag':
            base, params = _build_base(stages, ctx, tag_join=True)
        sql = f'SELECT {stats.select} {base}'
        if stats.group:
            sql += f' GROUP BY {stats.group} ORDER BY 2 DESC LIMIT 500'
        cur.execute(sql, tuple(params))
        df = _slice_window(pd.DataFrame([dict(r) for r in cur.fetchall()]), win)
        return VplResult(df, f"stats: {stats.select}" + win_tag, len(df))

    if dedupe:
        # F9: one query path with the Duplicates tab — both group through
        # duplicates.find_duplicate_groups. Here the pipeline's own
        # FROM/WHERE fragment (search + where stages, plus any time-range
        # where) scopes the grouped set; a bare `dedupe` groups the whole
        # index, like the Duplicates tab. `fast` keys on (first-1MB hash,
        # size) instead of the full digest.
        groups = find_duplicate_groups(
            db, scope=(base, params), fast_hash=dedupe.fast,
            limit=dedupe.limit if dedupe.limit is not None else DEFAULT_LIMIT)
        df = pd.DataFrame([{'hash': g['hash'], 'count': g['count'],
                            'size': g['size'], 'paths': json.dumps(g['paths']),
                            'mode': g['mode']}
                           for g in groups])
        candidates = sum(g['mode'] != 'full' for g in groups)
        return VplResult(df, f"dedupe{' (fast)' if dedupe.fast else ''}: "
                             f"{len(groups)} group(s), {candidates} prefix/legacy candidate(s); "
                             "fresh full verification required before moving", len(df))

    order = sort.order if sort else ('bm25(content) ASC' if searches else 'modified_at_epoch DESC')
    if isinstance(win, TailStage):
        # tail N = the LAST n rows of the ordered set: count the matches, then
        # read the window [total-n, total) straight from SQL. total stays the
        # full match count (shown < total), same display semantics as head.
        cur.execute(f'SELECT COUNT(*) AS n {base}', tuple(params))
        total = cur.fetchone()['n']
        sql = f'SELECT f.* {base} ORDER BY {order} LIMIT ? OFFSET ?'
        cur.execute(sql, tuple(params) + (win.n, max(0, total - win.n)))
    else:
        sql = f'SELECT f.* {base} ORDER BY {order} LIMIT ?'
        cur.execute(sql, tuple(params) + (head,))
        total = None
    df = pd.DataFrame([dict(r) for r in cur.fetchall()])

    # Surface extracted fields as real columns (json_extract of extracted_json).
    json_cols = [name for name in ctx.cols
                 if name not in COLS and name not in ('index', 'sourcetype')]
    if json_cols and not df.empty:
        ids = df['id'].tolist()
        marks = ', '.join('?' * len(ids))
        cur.execute(f'SELECT id, extracted_json FROM files WHERE id IN ({marks})', ids)
        by_id = {r['id']: (json.loads(r['extracted_json']) if r['extracted_json'] else {})
                 for r in cur.fetchall()}
        for name in json_cols:
            if name not in df.columns:
                df[name] = [by_id.get(i, {}).get(name) for i in ids]

    if total is None:
        total = len(df)
        if len(df) >= head:  # cheap total count only when we hit the cap
            count_sql = f'SELECT COUNT(*) AS n {base}'
            cur.execute(count_sql, tuple(params))
            total = cur.fetchone()['n']

    if fields:
        missing = [c for c in fields.cols if c not in df.columns and c not in ctx.cols]
        if missing and not df.empty:
            raise VplError(f"fields: unknown column(s) {missing} "
                           f"(available: {', '.join(df.columns)})")
        df = df[[c for c in fields.cols if c in df.columns]]

    summary = ' | '.join(
        s.match if isinstance(s, SearchStage) else
        'where …' if isinstance(s, WhereStage) else
        s.order if isinstance(s, SortStage) else
        f'head {s.n}' if isinstance(s, HeadStage) else
        f'tail {s.n}' if isinstance(s, TailStage) else
        'fields ' + ', '.join(s.cols) if isinstance(s, FieldsStage) else ''
        for s in stages)
    return VplResult(df, summary, total)
