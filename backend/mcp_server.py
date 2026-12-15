"""Local MCP tools for the shared job catalog."""

import asyncio
import logging
import sqlite3
from contextlib import closing
from contextvars import ContextVar
from pathlib import Path
from typing import Annotated

import httpx2
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import Field

from backend.store import safe_url

DATABASE = Path(__file__).resolve().parents[1] / "data" / "jobs.db"
MAX_RESULTS = 20
MAX_HTTP_BODY = 16 * 1024
REQUEST_DATABASE: ContextVar[Path | None] = ContextVar("mcp_database", default=None)
LOGGER = logging.getLogger(__name__)
mcp = MCPServer("StudentConnect")


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
def search_jobs(
    query: Annotated[str, Field(min_length=1, max_length=200, strict=True)],
    limit: Annotated[int, Field(ge=1, le=MAX_RESULTS, strict=True)] = MAX_RESULTS,
) -> list[dict[str, str | None]]:
    """Find active saved jobs by a literal phrase in the title, company, or location."""
    term = query.strip()
    if not term or "\x00" in term:
        raise ToolError("Enter a non-empty job search phrase without null characters.")

    try:
        database = REQUEST_DATABASE.get() or DATABASE
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=2)) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """SELECT j.title, c.name AS company, j.location, j.url
                   FROM jobs j JOIN companies c ON c.id=j.company_id
                   WHERE j.is_active=1 AND c.active=1
                     AND (instr(lower(j.title), lower(?)) > 0
                       OR instr(lower(c.name), lower(?)) > 0
                       OR instr(lower(j.location), lower(?)) > 0)
                   ORDER BY j.first_seen_at DESC, j.id DESC
                   LIMIT ?""",
                (term, term, term, limit),
            ).fetchall()
    except sqlite3.DatabaseError as error:
        LOGGER.error("MCP job catalog query failed (%s)", getattr(error, "sqlite_errorname", type(error).__name__))
        raise ToolError("The local job catalog is unavailable.") from error

    results = []
    for row in rows:
        try:
            url = safe_url(row["url"])
        except ValueError:
            LOGGER.warning("MCP job result contains a malformed URL")
            url = None
        results.append(dict(title=row["title"], company=row["company"], location=row["location"], url=url))
    return results


def handle_http(database: Path, origin: str, method: str, headers: dict[str, str], body: bytes) -> httpx2.Response:
    """Run one stateless SDK request inside the Flask WSGI worker."""
    async def dispatch() -> httpx2.Response:
        token = REQUEST_DATABASE.set(database.resolve())
        try:
            app = mcp.streamable_http_app(
                stateless_http=True,
                json_response=True,
                max_request_body_size=MAX_HTTP_BODY,
                transport_security=TransportSecuritySettings(
                    enable_dns_rebinding_protection=True,
                    allowed_hosts=[origin.split("://", 1)[1]],
                    allowed_origins=[origin],
                ),
            )
            async with asyncio.timeout(10), app.router.lifespan_context(app):
                async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=origin) as client:
                    return await client.request(method, "/mcp", headers=headers, content=body)
        finally:
            REQUEST_DATABASE.reset(token)

    return asyncio.run(dispatch())


if __name__ == "__main__":
    mcp.run(transport="stdio")
