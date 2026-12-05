"""The deployment kit (docs/deploy.md, ADR 0007): properties that keep the deployed app private and safe."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def read(path: str) -> str:
    return (ROOT / path).read_text()


def test_the_image_always_needs_the_login_and_does_not_run_as_root():
    dockerfile = read("Dockerfile")
    assert "AUTH_REQUIRED=true" in dockerfile          # fails closed without AUTH_PASSWORD_HASH
    assert re.search(r"^USER astraea$", dockerfile, re.M)
    assert '--host 0.0.0.0 --port \\"${PORT}\\"' in dockerfile and "FORWARDED_ALLOW_IPS=*" in dockerfile


def test_secrets_never_reach_the_image_or_git():
    ignored = read(".dockerignore").split()
    for path in (".env", ".env.*", ".git", "venv", "deploy", "tests"):
        assert path in ignored, path
    gitignore = read(".gitignore").splitlines()
    for path in (".env", "deploy/cloudrun.env.yaml", ".taste-skill/"):
        assert path in gitignore, path


def test_the_settings_template_holds_no_secrets():
    template = yaml.safe_load(read("deploy/cloudrun.env.example.yaml"))
    for key in ("DB_PASSWORD", "NASA_API_KEY", "GROQ_API_KEY", "AUTH_PASSWORD_HASH", "AUTH_SESSION_SECRET"):
        assert template[key] == "", key
    assert template["DB_SSLMODE"] == "require"


def test_the_deploy_script_keeps_cost_and_exposure_bounded():
    script = read("scripts/deploy_cloud_run.sh")
    for flag in ("--min-instances 0", "--max-instances 1", "--env-vars-file", "--allow-unauthenticated"):
        assert flag in script, flag
    assert "AUTH_PASSWORD_HASH|AUTH_SESSION_SECRET" in script  # refuses to deploy with empty login values
    assert "^DB_HOST: *\"ep-example-" in script  # nor with the template's example database host


def test_the_scheduled_run_is_off_until_deployed_and_never_prints_the_database_url():
    workflow = yaml.safe_load(read(".github/workflows/scheduled-run.yml"))
    job = workflow["jobs"]["run"]
    assert job["if"] == "vars.DEPLOYED == 'true'"
    assert workflow["permissions"] == {"contents": "read"}
    assert job["env"]["DB_SSLMODE"] == "require" and job["env"]["DB_PASSWORD"] == "${{ secrets.DB_PASSWORD }}"
    steps = "\n".join(str(s.get("run", "")) for s in job["steps"])
    # dbmate can't sign in to Neon; the libpq migrator does, and no database URL is ever built from the secrets
    assert "python -m planetary_defense.infrastructure.migrate --dir db/migrations" in steps
    assert "dbmate" not in steps and "DATABASE_URL" not in steps
    assert "neo-pipeline --start" in steps and "neo-analyst --print --no-notify" in steps


def test_the_neon_copy_never_overwrites_and_never_echoes_the_url():
    script = read("scripts/copy_db_to_neon.sh")
    assert "already has $existing tables" in script and "exit 3" in script
    assert "-e NEON_URL" in script and 'echo "$NEON_URL"' not in script and "set -x" not in script


def test_the_neon_copy_accepts_what_people_paste_and_rejects_the_rest():
    """Neon's Connect dialog offers the bare string and a "psql '...'" snippet; both must work."""
    script = read("scripts/copy_db_to_neon.sh")
    assert 'url="${url#psql }"' in script and "postgres://*|postgresql://*) ;;" in script
    assert "That isn't a connection string" in script and 'export NEON_URL="$url"' in script


def test_old_images_are_cleaned_up_without_risking_the_deploy():
    import json

    policy = json.loads(read("deploy/artifact-cleanup-policy.json"))
    keep = next(rule for rule in policy if rule["action"]["type"] == "Keep")
    assert keep["mostRecentVersions"]["keepCount"] == 2
    script = read("scripts/deploy_cloud_run.sh")
    assert "set-cleanup-policies cloud-run-source-deploy" in script and "--no-dry-run" in script
    assert "if ! gcloud artifacts repositories set-cleanup-policies" in script  # a failure only warns


def test_the_cloud_build_upload_never_includes_secrets_or_local_folders():
    ignored = read(".gcloudignore").splitlines()
    for path in (".env", ".env.*", "deploy/cloudrun.env.yaml", "venv/", ".git", ".claude/", ".taste-skill/"):
        assert path in ignored, path
    assert "#!include:.gitignore" in ignored


def test_telemetry_can_go_to_grafana_cloud_but_is_off_by_default_and_its_token_stays_secret():
    assert re.search(r'pip install "\.\[telemetry\]"', read("Dockerfile"))
    template = yaml.safe_load(read("deploy/cloudrun.env.example.yaml"))
    assert (template["TELEMETRY_ENABLED"], template["TELEMETRY_OTLP_HEADERS"]) == ("false", "")
    job = yaml.safe_load(read(".github/workflows/scheduled-run.yml"))["jobs"]["run"]
    assert job["env"]["TELEMETRY_ENABLED"] == "${{ vars.TELEMETRY_ENABLED || 'false' }}"
    assert job["env"]["TELEMETRY_OTLP_HEADERS"] == "${{ secrets.TELEMETRY_OTLP_HEADERS }}"  # never a variable
    assert any('pip install ".[telemetry]"' in str(s.get("run", "")) for s in job["steps"])


def test_the_grafana_dashboard_picks_its_data_sources_by_name_so_it_imports_anywhere():
    dashboard = read("observability/grafana/astraea.json")
    assert not re.search(r'"uid": "(prometheus|loki|tempo)"', dashboard)  # the local stack's fixed ids
    variables = {v["name"]: v for v in yaml.safe_load(dashboard)["templating"]["list"]}
    assert {name: v["type"] for name, v in variables.items()} == {
        "prometheus": "datasource", "loki": "datasource", "tempo": "datasource"}


def test_the_mcp_endpoint_is_off_by_default_in_the_deployment_template():
    template = yaml.safe_load(read("deploy/cloudrun.env.example.yaml"))
    assert (template["MCP_ENABLED"], template["MCP_TOKEN_SHA256"]) == ("false", "")
