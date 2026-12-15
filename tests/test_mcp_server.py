import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from mcp import Client

from backend import mcp_server
from backend.pipeline_skeleton import SCHEMA


class JobCatalogMCPTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "jobs.db"
        with closing(sqlite3.connect(self.database)) as conn:
            conn.executescript(SCHEMA)
            conn.executemany(
                "INSERT INTO companies(id,name,ats_type,board_slug,active) VALUES (?,?,'lever',?,?)",
                [(1, "Example", "example", 1), (2, "Inactive", "inactive", 0)],
            )
            conn.executemany(
                """INSERT INTO jobs(id,company_id,external_id,title,location,url,first_seen_at,last_seen_at,is_active)
                   VALUES (?,?,?,?,?,?,'2026-12-01','2026-12-01',?)""",
                [
                    (1, 1, "a", "Python Intern", "Remote", "https://example.test/apply", 1),
                    (2, 1, "b", "Python Engineer %", None, "javascript:alert(1)", 1),
                    (3, 1, "c", "Python Closed", "Remote", None, 0),
                    (4, 2, "d", "Python Inactive Company", "Remote", None, 1),
                ],
            )
            conn.commit()

        patcher = patch.object(mcp_server, "DATABASE", self.database)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_discovers_tool_and_searches_only_active_listings(self):
        async with Client(mcp_server.mcp) as client:
            tools = (await client.list_tools()).tools
            self.assertEqual([tool.name for tool in tools], ["search_jobs"])
            result = await client.call_tool("search_jobs", {"query": " PYTHON "})
            self.assertFalse(result.is_error)
            self.assertEqual(result.structured_content, {"result": [
                {"title": "Python Engineer %", "company": "Example", "location": None, "url": None},
                {"title": "Python Intern", "company": "Example", "location": "Remote",
                 "url": "https://example.test/apply"},
            ]})

    async def test_literal_search_result_limit_and_invalid_input(self):
        async with Client(mcp_server.mcp) as client:
            for query, limit, expected_count in [("%", 20, 1), ("Example", 1, 1), ("missing", 20, 0)]:
                result = await client.call_tool("search_jobs", {"query": query, "limit": limit})
                self.assertFalse(result.is_error)
                self.assertEqual(len(result.structured_content["result"]), expected_count)
            for arguments in [{"query": " "}, {"query": "Python", "limit": 21}]:
                result = await client.call_tool("search_jobs", arguments)
                self.assertTrue(result.is_error)
