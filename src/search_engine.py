"""
Search Engine module for Phase 2.

This module is the history + suggestions substrate behind the Search tab.
The natural-language keyword engine it used to host was retired in F2: the
live Search tab routes every query through the VPL pipeline
(``search_page._to_pipeline`` -> ``vpl_parser.parse_vpl``), so the engine's
NL machinery (date/size/path keyword extraction, fuzzy matching against the
indexed vocabulary, proximity ``NEAR()`` handling, the metadata-filter
search) was effectively dead: fuzzy keywords were appended *after* the FTS
query string had been built (so they never influenced results), ``paths``
tokens were parsed but never applied by any filter, and the nested
``SavedSearches`` class created a ``saved_searches`` table that
name-collided with the richer table owned by ``saved_searches.py``.

What remains here:
  * ``SearchHistory`` access (``get_search_history``) — used by the Search
    tab for both recording queries and the "Recent searches" list.
  * The suggestions plumbing (``suggestions_manager``,
    ``get_keyword_suggestions``, ``get_search_suggestions_for_prefix``) —
    fixed in F1, guarded by ``test_ux.py``.
  * A plain whole-word ``search()`` used by history/suggestions tests.
"""

import re
import logging
from typing import Dict, List, Tuple, Any, TYPE_CHECKING
from db import SearchDatabase

if TYPE_CHECKING:
    from enhanced_features import SearchHistory
    from ux_enhancements import SearchSuggestions

logger = logging.getLogger(__name__)


class SearchEngine:
    """
    History + suggestions substrate over SearchDatabase.

    Uses SQLite FTS5 for full-text search via ``SearchDatabase.search_files``.
    """

    # Completion vocabulary for ``get_keyword_suggestions`` ONLY. These words
    # are suggestion seeds; they carry no query-side semantics any more (the
    # NL parser that used to interpret them was retired — VPL's
    # ``where size>…``/``ext==`` stages cover real filtering).
    DATE_WORDS = (
        'today', 'yesterday', 'last week', 'last month',
        'this week', 'this month', 'this year',
    )

    SIZE_WORDS = ('large', 'small', 'medium')

    FILE_TYPE_WORDS = (
        'pdf', 'word', 'excel', 'powerpoint', 'text', 'markdown',
        'image', 'video', 'audio', 'code', 'document', 'archive',
    )

    def __init__(self, db: SearchDatabase):
        """
        Initialize the search engine.

        Args:
            db: SearchDatabase instance for querying
        """
        self.db = db
        self._search_history = None
        self._search_suggestions = None

    def get_search_history(self) -> 'SearchHistory':
        """Get or create search history manager."""
        if self._search_history is None:
            from enhanced_features import SearchHistory
            self._search_history = SearchHistory(self.db)
        return self._search_history

    def suggestions_manager(self) -> 'SearchSuggestions':
        """Get or create search suggestions manager.

        Renamed from ``get_search_suggestions`` in F1: the second,
        shadowing definition below (then ``get_keyword_suggestions``) used to
        win at class-definition time, making this accessor unreachable.
        """
        if self._search_suggestions is None:
            from ux_enhancements import SearchSuggestions
            self._search_suggestions = SearchSuggestions(self.db)
        return self._search_suggestions

    def search(self,
               query: str,
               limit: int = 100,
               offset: int = 0) -> Tuple[List[Dict], int, Dict[str, Any]]:
        """
        Execute a plain whole-word full-text search and track its use.

        Every word of the query (words of three characters or more) is
        ANDed into one FTS5 MATCH against the ``content`` index — the
        ``file_id`` column is UNINDEXED by design, so numeric words can
        never match a file id (see test_regressions.py). There is no NL
        parsing layer any more: date/size/path keywords match as literal
        words only; filtering semantics belong to the VPL pipeline.

        Args:
            query: search query, plain or VPL-ish text
            limit: Maximum results
            offset: Result offset for pagination

        Returns:
            Tuple of (results, total_count, query_info) where query_info
            carries the raw query and its counted keywords.
        """
        keywords = re.findall(r'\b\w{3,}\b', query.lower())
        fts_query = ' '.join(keywords)

        results: List[Dict] = []
        total = 0
        if fts_query:
            try:
                results, total = self.db.search_files(fts_query, limit, offset)
            except Exception:
                # A malformed query must degrade to "no matches", never to a
                # crash — but it is logged, so bad queries stay visible.
                logger.warning('FTS search failed for %r', query, exc_info=True)

        # Track the search in history and count its keywords as popular
        # terms. Best-effort: tracking must never fail the search itself,
        # but failures are logged instead of swallowed so defects stay
        # visible.
        try:
            history = self.get_search_history()
            history.add(query, total)
        except Exception:
            logger.warning('search history tracking failed for %r', query,
                           exc_info=True)

        try:
            sugg_mgr = self.suggestions_manager()
            for keyword in keywords:
                sugg_mgr.add_popular_term(keyword)
        except Exception:
            logger.warning('popular-term tracking failed for %r', query,
                           exc_info=True)

        # Return results (pagination already applied by DB)
        return results, total, {'raw_query': query, 'keywords': keywords}

    def get_keyword_suggestions(self,
                               prefix: str,
                               limit: int = 10) -> List[Dict[str, str]]:
        """
        Get static keyword-completion suggestions (date/size/file-type
        words) for a prefix.

        Renamed from ``get_search_suggestions`` in F1 — it previously
        shadowed the lazy ``suggestions_manager`` accessor of the same name.
        Dynamic suggestions live in ``get_search_suggestions_for_prefix``.

        Args:
            prefix: Partial search query
            limit: Maximum suggestions

        Returns:
            List of suggestion dicts with text and type
        """
        suggestions = []
        prefix_lower = prefix.lower()

        # Suggest from date words
        for keyword in self.DATE_WORDS:
            if keyword.startswith(prefix_lower):
                suggestions.append({
                    'text': keyword,
                    'type': 'date',
                    'description': f'Search files from {keyword}'
                })

        # Suggest from size words
        for keyword in self.SIZE_WORDS:
            if keyword.startswith(prefix_lower):
                suggestions.append({
                    'text': keyword,
                    'type': 'size',
                    'description': f'Search {keyword} files'
                })

        # Suggest from file-type words
        for alias in self.FILE_TYPE_WORDS:
            if alias.startswith(prefix_lower):
                suggestions.append({
                    'text': alias,
                    'type': 'file_type',
                    'description': f'Search {alias} files'
                })

        return suggestions[:limit]

    def get_search_suggestions_for_prefix(self, prefix: str) -> List[Dict[str, str]]:
        """
        Get dynamic search suggestions for a prefix from three sources:
        indexed content, search history, and counted popular terms.
        Static keyword completions live in ``get_keyword_suggestions``.

        Args:
            prefix: Partial search query

        Returns:
            List of suggestion dicts with text and type
        """
        suggestions = []
        prefix_lower = prefix.lower()

        # Get from indexed content
        try:
            sugg_mgr = self.suggestions_manager()
            content_suggestions = sugg_mgr.get_from_indexed_content(prefix)
            suggestions.extend(content_suggestions)
        except Exception:
            logger.warning('indexed-content suggestions failed for %r', prefix,
                           exc_info=True)

        # Get from search history
        try:
            history = self.get_search_history()
            history_suggestions = history.get_recent(10)
            for item in history_suggestions:
                if item['query'].lower().startswith(prefix_lower):
                    suggestions.append({
                        'text': item['query'],
                        'type': 'history',
                        'category': 'query'
                    })
        except Exception:
            logger.warning('search-history suggestions failed for %r', prefix,
                           exc_info=True)
        # Popular terms: the Search tab's VPL path and search() both call
        # add_popular_term. The prefix is filtered in SQL before LIMIT, so a
        # term outside the global top-10 is still found.
        try:
            sugg_mgr = self.suggestions_manager()
            popular = sugg_mgr.get_popular_terms_by_prefix(prefix, 10)
            suggestions.extend({
                'text': row['term'],
                'type': 'popular',
                'category': row['category']
            } for row in popular)
        except Exception:
            logger.warning('popular-term suggestions failed for %r', prefix,
                           exc_info=True)

        # Remove duplicates
        seen = set()
        unique = []
        for s in suggestions:
            if s['text'] not in seen:
                seen.add(s['text'])
                unique.append(s)

        return unique[:10]


# Convenience function
def create_search_engine(db: SearchDatabase) -> SearchEngine:
    """Create a search engine instance."""
    return SearchEngine(db)
