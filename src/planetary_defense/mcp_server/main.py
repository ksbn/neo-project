"""``neo-mcp``: ASTRAEA's MCP server over stdio for local agents (Claude Desktop, Claude Code, Cursor, ...).

The client starts it as a subprocess and talks over stdin/stdout, so nothing else may be printed there: logs go
to stderr. It reads the same settings as ``neo-api`` (``.env``: the database, the LLM provider, thresholds).

``neo-mcp --new-token`` prints a token for the HTTP endpoint (/mcp in ``neo-api``) and the digest to configure.
"""

from __future__ import annotations

import argparse
import logging
import sys
from contextlib import AbstractContextManager


def main(argv: list[str] | None = None) -> None:  # pragma: no cover - starts a server or prints a secret
    parser = argparse.ArgumentParser(prog="neo-mcp", description="ASTRAEA's MCP server for LLM agents (stdio).")
    parser.add_argument("--read-only", action="store_true", help="Offer only the read tools.")
    parser.add_argument("--new-token", action="store_true",
                        help="Print a new token for the HTTP endpoint and its MCP_TOKEN_SHA256, then exit.")
    args = parser.parse_args(argv)
    if args.new_token:
        from planetary_defense.mcp_server.http import new_token

        token, digest = new_token()
        print("Give the agent (its MCP client config):\n"
              f"  Authorization: Bearer {token}\n"
              "Put on the server (deploy/cloudrun.env.yaml or .env), with MCP_ENABLED=true:\n"
              f"  MCP_TOKEN_SHA256={digest}\n"
              "The token is shown once; only its digest is stored.")
        return

    import psycopg

    from planetary_defense.config import Settings
    from planetary_defense.domain.errors import ConfigError
    from planetary_defense.infrastructure.db import open_pool, pooled
    from planetary_defense.mcp_server.server import Backend, build_server

    logging.basicConfig(stream=sys.stderr, level="INFO", format="%(asctime)s %(levelname)-8s %(name)s: %(message)s")
    log = logging.getLogger("neo-mcp")
    settings = Settings.load()
    try:
        db = settings.db()
        thresholds = settings.alert_thresholds()
        telemetry_config = settings.telemetry()
    except ConfigError as exc:
        raise SystemExit(f"Configuration error: {exc}") from None

    pool = open_pool(db, application_name="neo-mcp")

    def open_connection() -> AbstractContextManager[psycopg.Connection]:
        return pooled(pool)  # an agent's tool calls come in bursts: reuse the connection, close it when idle

    llm = None
    llm_missing_reason = "no LLM provider is configured"
    try:
        llm_config = settings.llm_config()
    except ConfigError as exc:
        llm_missing_reason = str(exc)
    else:
        if llm_config is not None:
            from planetary_defense.infrastructure.llm import HttpLlmClient

            llm = HttpLlmClient(llm_config)

    providers = None
    if telemetry_config is not None:
        from planetary_defense.infrastructure import telemetry as otel

        providers = otel.setup(telemetry_config, "astraea-mcp")
    server = build_server(Backend(open_connection, thresholds=thresholds, llm=llm,
                                  llm_missing_reason=llm_missing_reason), allow_writes=not args.read_only)
    log.info("ASTRAEA MCP server on stdio (%s)", "read-only" if args.read_only else "read and write")
    try:
        server.run("stdio")
    finally:
        pool.close()
        if providers is not None:
            from planetary_defense.infrastructure import telemetry as otel

            otel.shutdown(providers)
