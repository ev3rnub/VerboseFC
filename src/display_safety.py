"""Literal Markdown and spreadsheet-safe CSV for untrusted indexed values."""

import re
import string


def literal_markdown(value) -> str:
    """Escape punctuation and flatten lines before controlled formatting."""
    text = " ".join(str(value).splitlines())
    return re.sub(r"([" + re.escape(string.punctuation) + r"])", r"\\\1", text)


def spreadsheet_cell(value):
    """Neutralize string formulas; preserve numeric values and raw JSON."""
    if not isinstance(value, str):
        return value
    # Spreadsheet importers can ignore whitespace/control characters before
    # deciding whether a cell is a formula.
    start = 0
    while start < len(value) and (
            value[start].isspace() or ord(value[start]) < 33 or value[start] == "\ufeff"):
        start += 1
    probe = value[start:]
    if probe.startswith(("=", "+", "-", "@")) or value.startswith(("\t", "\r", "\n")):
        return "'" + value
    return value


def spreadsheet_csv(df) -> bytes:
    safe = df.apply(lambda column: column.map(spreadsheet_cell))
    safe.columns = [spreadsheet_cell(c) for c in safe.columns]
    return safe.to_csv(index=False).encode("utf-8")
