"""Test doubles: a scripted LLM and a fake gspread spreadsheet (no network, no keys)."""
import asyncio
import copy
from typing import Any, Dict, List

from core.llm import ToolCall


class ScriptedLLM:
    """Plays back replies. Each reply is a list of str (spoken tokens), ToolCall-args tuples or ("sleep", s)."""

    def __init__(self, *replies: List[Any]):
        self.replies = list(replies)
        self.calls: List[Dict[str, Any]] = []

    async def stream_chat(self, messages, tools=None):
        self.calls.append({"messages": copy.deepcopy(messages), "tools": [t["name"] for t in tools or []]})
        reply = self.replies.pop(0) if self.replies else ["OK."]
        for i, item in enumerate(reply):
            if isinstance(item, tuple) and item[0] == "sleep":
                await asyncio.sleep(item[1])
            elif isinstance(item, tuple):
                yield ToolCall(f"call_{len(self.calls)}_{i}", item[0], item[1])
            else:
                yield item


class FakeWorksheet:
    def __init__(self, title: str):
        self.title, self.rows, self.id = title, [], abs(hash(title)) % 1000

    def row_values(self, n):
        return list(self.rows[n - 1]) if len(self.rows) >= n else []

    def col_values(self, n):
        return [r[n - 1] if len(r) >= n else "" for r in self.rows]

    def update(self, values, rng):
        assert rng == "A1"
        for i, row in enumerate(values):
            if i < len(self.rows):
                self.rows[i] = list(row)
            else:
                self.rows.append(list(row))

    def append_row(self, row, value_input_option=None):
        self.rows.append(list(row))

    def update_cell(self, r, c, v):
        row = self.rows[r - 1]
        row.extend([""] * (c - len(row)))
        row[c - 1] = v

    def get_all_records(self, numericise_ignore=None):
        header = self.rows[0]
        return [dict(zip(header, r + [""] * (len(header) - len(r)))) for r in self.rows[1:]]


class FakeSpreadsheet:
    def __init__(self):
        self.sheets: Dict[str, FakeWorksheet] = {}
        self.writes = 0
        self.batch_requests: List[Dict[str, Any]] = []

    def batch_update(self, body):
        self.batch_requests.append(body)

    def worksheet(self, title):
        if title not in self.sheets:
            raise KeyError(title)
        return self.sheets[title]

    def worksheets(self):
        return list(self.sheets.values())

    def add_worksheet(self, title, rows, cols):
        self.sheets[title] = FakeWorksheet(title)
        return self.sheets[title]
