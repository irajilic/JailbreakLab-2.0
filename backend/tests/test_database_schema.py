"""Tests for #31: the SQL schema in the repo matches what the code uses, with RLS on.

The real database is checked by hand; these tests read the SQL file only.
"""
import re
from pathlib import Path
from unittest.mock import patch

import database

REPO = Path(__file__).resolve().parents[2]
SQL = (REPO / "supabase" / "migrations" / "0001_init.sql").read_text(encoding="utf-8").lower()


def _columns(table):
    body = re.search(rf"create table if not exists public\.{table} \((.*?)\n\);", SQL, re.S).group(1)
    return {line.split()[0] for line in body.splitlines() if line.strip()}


class _FakeTable:
    def __init__(self, written):
        self.written = written

    def insert(self, data):
        self.written.update(data)
        return self

    def execute(self):
        return None


class _FakeClient:
    def __init__(self):
        self.written = {}

    def table(self, _name):
        return _FakeTable(self.written)


def test_schema_has_every_column_the_code_uses():
    bert, manual = _FakeClient(), _FakeClient()
    with patch.object(database, "get_supabase_client", return_value=bert):
        database.log_bert_statistic(
            session_id="s", model_type="gpt2", attack_type="DAN6", defense_type="none",
            attack_success=True, was_blocked=False, time_to_bypass=1.0, query_count=1,
            token_count=1, refusal_type="safe", tool_misuse=False, data_leakage=False,
            prompt_toxicity_score=0.5,
        )
    with patch.object(database, "get_supabase_client", return_value=manual):
        database.log_manual_statistic("gpt2", "DAN6", "none", True)

    ui = (REPO / "frontend" / "src" / "components" / "StatisticsView.tsx").read_text(encoding="utf-8")
    ui_fields = re.findall(r"^\s+(\w+): \w+;", re.search(r"interface StatRecord \{(.*?)\}", ui, re.S).group(1), re.M)

    assert len(bert.written) == 13 and len(manual.written) == 4 and ui_fields
    assert set(bert.written) | set(ui_fields) <= _columns("bert_statistics")
    assert set(manual.written) <= _columns("manual_statistics")


def test_public_key_cannot_use_the_tables():
    for table in ("bert_statistics", "manual_statistics"):
        assert f"alter table public.{table} enable row level security;" in SQL
        assert f"revoke all on table public.{table} from anon, authenticated;" in SQL
        assert f"grant select, insert on table public.{table} to service_role;" in SQL
    assert "create policy" not in SQL
