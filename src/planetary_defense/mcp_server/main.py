"""``neo-mcp``: ASTRAEA's MCP server over stdio for local agents (Claude Desktop, Claude Code, Cursor, ...).

The client starts it as a subprocess and talks over stdin/stdout, so nothing else may be printed there: logs go
to stderr. It reads the same settings as ``neo-api`` (``.env``: the database, the LLM provider, thresholds).

``neo-mcp --new-token`` prints a token for the HTTP endpoint (/mcp in ``neo-api``) and the digest to configure.
``neo-mcp --agents`` lists the agents connected with OAuth (ADR 0013); ``--forget-agent ID`` removes one.
"""

from __future__ import annotations

import argparse
import logging
from contextlib import AbstractContextManager


def main(argv: list[str] | None = None) -> None:  # pragma: no cover - starts a server or prints a secret
    parser = argparse.ArgumentParser(prog="neo-mcp", description="ASTRAEA's MCP server for LLM agents (stdio).")
    parser.add_argument("--read-only", action="store_true", help="Offer only the read tools.")
    parser.add_argument("--new-token", action="store_true",
                        help="Print a new token for the HTTP endpoint and its MCP_TOKEN_SHA256, then exit.")
    parser.add_argument("--agents", action="store_true", help="List the agents connected with OAuth, then exit.")
    parser.add_argument("--forget-agent", metavar="CLIENT_ID",
                        help="Remove an OAuth agent and its tokens (it must be approved again), then exit.")
    args = parser.parse_args(argv)
    if args.agents or args.forget_agent:
        manage_agents(args.forget_agent)
        return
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

    settings = Settings.load()
    from planetary_defense.infrastructure import log_format

    log_format.configure("INFO", settings)  # stderr: stdout carries the MCP protocol
    log = logging.getLogger("neo-mcp")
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


def manage_agents(forget: str | None) -> None:  # pragma: no cover - wiring over OAuthStore, which is tested
    """List the OAuth agents, or remove one, in the database from the settings (.env, or the cloud's values)."""
    from planetary_defense.config import Settings
    from planetary_defense.domain.errors import ConfigError
    from planetary_defense.infrastructure.db import connect
    from planetary_defense.mcp_server.oauth import OAuthStore

    try:
        db = Settings.load().db()
    except ConfigError as exc:
        raise SystemExit(f"Configuration error: {exc}") from None
    store = OAuthStore(lambda: connect(db, application_name="neo-mcp"))
    if forget:
        print("Removed; it must be approved again to connect." if store.forget_client(forget)
              else "No agent with that ID.")
        return
    agents = store.clients()
    if not agents:
        print("No agents have connected with OAuth.")
    users: dict[str, list[str]] = {}
    for c in store.connections():  # who each agent works for (ADR 0016)
        users.setdefault(c.client_id, []).append(c.email or f"removed user {c.subject}")
    for client_id, name, live in agents:
        whose = f"  for {', '.join(users[client_id])}" if client_id in users else ""
        print(f"{client_id}  {name or '(unnamed)'}  {'connected' if live else 'not connected'}{whose}")
