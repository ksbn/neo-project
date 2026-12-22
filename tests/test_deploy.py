"""The deployment kit (docs/deploy.md, ADR 0014): properties that keep the deployed app private and safe."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def read(path: str) -> str:
    return (ROOT / path).read_text()


def test_the_image_always_needs_sign_in_and_does_not_run_as_root():
    dockerfile = read("Dockerfile")
    assert "AUTH_REQUIRED=true" in dockerfile          # fails closed without the Google sign-in settings
    assert re.search(r"^USER astraea$", dockerfile, re.M)
    assert '--host 0.0.0.0 --port \\"${PORT}\\"' in dockerfile and "FORWARDED_HOPS=1" in dockerfile


def test_secrets_never_reach_the_image_or_git():
    ignored = read(".dockerignore").split()
    for path in (".env", ".env.*", ".git", "venv", "deploy", "tests"):
        assert path in ignored, path
    gitignore = read(".gitignore").splitlines()
    for path in (".env", "deploy/cloudrun.env.yaml", ".taste-skill/"):
        assert path in gitignore, path


def test_the_settings_template_holds_no_secrets():
    template = yaml.safe_load(read("deploy/cloudrun.env.example.yaml"))
    for key in ("DB_PASSWORD", "NASA_API_KEY", "GROQ_API_KEY", "AUTH_SESSION_SECRET", "AUTH_GOOGLE_CLIENT_SECRET",
                "AUTH_ADMIN_EMAIL"):
        assert template[key] == "", key
    assert not any(key == "AUTH_PASSWORD_HASH" or key.startswith("AUTH_DEMO_") for key in template)  # ADR 0014
    assert template["DB_SSLMODE"] == "require"


def test_the_deploy_script_keeps_cost_and_exposure_bounded():
    script = read("scripts/deploy_cloud_run.sh")
    for flag in ("--min-instances 0", "--max-instances 1", "--env-vars-file", "--allow-unauthenticated"):
        assert flag in script, flag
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
    assert '"--extra", "telemetry"' in read("Dockerfile")
    template = yaml.safe_load(read("deploy/cloudrun.env.example.yaml"))
    assert (template["TELEMETRY_ENABLED"], template["TELEMETRY_OTLP_HEADERS"]) == ("false", "")
    job = yaml.safe_load(read(".github/workflows/scheduled-run.yml"))["jobs"]["run"]
    assert job["env"]["TELEMETRY_ENABLED"] == "${{ vars.TELEMETRY_ENABLED || 'false' }}"
    assert job["env"]["TELEMETRY_OTLP_HEADERS"] == "${{ secrets.TELEMETRY_OTLP_HEADERS }}"  # never a variable
    assert any("scripts/install_locked.sh telemetry" in str(s.get("run", "")) for s in job["steps"])


def test_the_grafana_dashboard_picks_its_data_sources_by_name_so_it_imports_anywhere():
    dashboard = read("observability/grafana/astraea.json")
    assert not re.search(r'"uid": "(prometheus|loki|tempo)"', dashboard)  # the local stack's fixed ids
    variables = {v["name"]: v for v in yaml.safe_load(dashboard)["templating"]["list"]}
    assert {name: v["type"] for name, v in variables.items()} == {
        "prometheus": "datasource", "loki": "datasource", "tempo": "datasource"}


def prometheus_names(source: str) -> set[str]:
    """The names our instruments get in Prometheus (OTLP translation: dots to underscores, a unit suffix,
    _total on counters, _bucket/_sum/_count on histograms)."""
    names: set[str] = set()
    pattern = r'create_(counter|histogram|observable_gauge|observable_counter)\(\s*"([a-z._]+)", unit="([^"]*)"'
    for kind, name, unit in re.findall(pattern, source):
        base = name.replace(".", "_") + {"s": "_seconds", "By": "_bytes"}.get(unit, "")
        names |= ({base + "_total"} if kind.endswith("counter") else
                  {base + s for s in ("_bucket", "_sum", "_count")} if kind == "histogram" else {base})
    return names


def test_every_metric_on_the_dashboard_is_one_the_code_records():
    dashboard = json.loads(read("observability/grafana/astraea.json"))
    queried = {m for p in dashboard["panels"] for t in p.get("targets", [])
               for m in re.findall(r"\b((?:astraea|process)_[a-z_]+)", t.get("expr") or "")}
    recorded = prometheus_names(read("src/planetary_defense/application/metrics.py"))
    assert "astraea_data_last_success_timestamp_seconds" in queried
    assert queried <= recorded, queried - recorded


def test_the_dashboard_panels_have_unique_ids_and_do_not_overlap():
    panels = json.loads(read("observability/grafana/astraea.json"))["panels"]
    ids = [p["id"] for p in panels]
    assert len(ids) == len(set(ids))
    cells: set[tuple[int, int]] = set()
    for p in panels:
        g = p["gridPos"]
        mine = {(x, y) for x in range(g["x"], g["x"] + g["w"]) for y in range(g["y"], g["y"] + g["h"])}
        assert g["x"] + g["w"] <= 24 and not mine & cells, p["title"]
        cells |= mine


def test_the_mcp_endpoint_is_off_by_default_in_the_deployment_template():
    template = yaml.safe_load(read("deploy/cloudrun.env.example.yaml"))
    assert (template["MCP_ENABLED"], template["MCP_TOKEN_SHA256"]) == ("false", "")


# --------------------------------------------------------------------------- the build and CI (production readiness)

WORKFLOWS = (".github/workflows/ci.yml", ".github/workflows/scheduled-run.yml", ".github/workflows/deploy.yml")


def uses(workflow: dict) -> list[str]:
    return [step["uses"] for job in workflow["jobs"].values() for step in job.get("steps", []) if "uses" in step]


def test_the_image_installs_exactly_the_locked_hash_checked_versions_from_pinned_bases():
    dockerfile = read("Dockerfile")
    bases = re.findall(r"^FROM (\S+)", dockerfile, re.M)
    assert len(bases) == 2 and all(re.search(r"@sha256:[0-9a-f]{64}$", b) for b in bases), bases
    assert "COPY pyproject.toml uv.lock ./" in dockerfile and '"--frozen"' in dockerfile
    assert "pip install --require-hashes -r /tmp/requirements.txt" in dockerfile
    assert "pip install --no-deps ." in dockerfile  # nothing resolved at build time
    assert "pip uninstall --yes pip" in dockerfile  # no installer, and none of its vendored libraries, at runtime
    assert "uv.lock" not in read(".dockerignore").split() and "uv.lock" not in read(".gcloudignore").split()


def test_workflows_pin_actions_by_commit_and_hold_only_read_access():
    for path in WORKFLOWS:
        workflow = yaml.safe_load(read(path))
        expected = {"contents": "read"} | ({"id-token": "write"} if path.endswith("deploy.yml") else {})
        assert workflow["permissions"] == expected, path
        for action in uses(workflow):
            assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", action), f"{path}: {action} is not pinned by SHA"
    env = yaml.safe_load(read(WORKFLOWS[0]))["env"]
    for image in ("DBMATE_IMAGE", "TRIVY_IMAGE"):
        assert re.search(r"@sha256:[0-9a-f]{64}$", env[image]), image


def test_ci_tests_the_lock_the_image_and_fails_without_a_database():
    jobs = yaml.safe_load(read(WORKFLOWS[0]))["jobs"]
    assert set(jobs) == {"checks", "audit", "migrations", "tests", "image", "deploy"}
    runs = {name: "\n".join(str(s.get("run", "")) for s in job.get("steps", [])) for name, job in jobs.items()}
    assert "uv lock --check" in runs["checks"] and "scripts/install_locked.sh dev" in runs["checks"]
    assert "pip-audit" in runs["audit"] and "--require-hashes" in runs["audit"]
    assert jobs["tests"]["env"]["TESTS_REQUIRE_DB"] == "1" and "--cov-fail-under=" in runs["tests"]
    assert "scripts/smoke_image.sh" in runs["image"] and "--exit-code 1" in runs["image"]
    database = jobs["tests"]["services"]["postgres"]["image"]
    assert re.fullmatch(r"postgres:18@sha256:[0-9a-f]{64}", database), database  # Neon's major version
    for name in ("migrations", "image"):
        assert jobs[name]["services"]["postgres"]["image"] == database, name


def test_dependabot_updates_everything_that_is_pinned():
    ecosystems = {u["package-ecosystem"] for u in yaml.safe_load(read(".github/dependabot.yml"))["updates"]}
    assert ecosystems == {"uv", "github-actions", "docker", "docker-compose"}


def test_the_local_stack_is_pinned_and_matches_ci():
    compose = yaml.safe_load(read("docker-compose.yml"))["services"]
    images = {name: service["image"] for name, service in compose.items()}
    assert all("@sha256:" in image for image in images.values()), images
    ci = yaml.safe_load(read(".github/workflows/ci.yml"))
    ci_postgres = ci["jobs"]["tests"]["services"]["postgres"]["image"]
    assert images["db"] == ci_postgres and images["db"].startswith("postgres:18@")  # local = CI = Neon's major
    assert images["migrate"] == ci["env"]["DBMATE_IMAGE"]


def test_ci_scans_for_secrets_and_deploy_gets_only_the_database_secrets():
    ci = yaml.safe_load(read(".github/workflows/ci.yml"))
    checks = ci["jobs"]["checks"]["steps"]
    assert checks[0]["with"]["fetch-depth"] == 0 and "gitleaks" in checks[1]["name"]
    assert "--redact" in checks[1]["run"] and "@sha256:" in ci["env"]["GITLEAKS_IMAGE"]
    assert set(ci["jobs"]["deploy"]["secrets"]) == {"DB_HOST", "DB_NAME", "DB_USER", "DB_PASSWORD"}
    deploy = yaml.safe_load(read(".github/workflows/deploy.yml"))
    assert set(deploy[True]["workflow_call"]["secrets"]) == {"DB_HOST", "DB_NAME", "DB_USER", "DB_PASSWORD"}


def test_cloud_run_probes_the_process_not_the_database():
    script = read("scripts/deploy_cloud_run.sh")
    # /livez: a suspended or slow Neon must not restart the container (and /healthz is reserved on Cloud Run)
    assert '--startup-probe "httpGet.path=/livez' in script and '--liveness-probe "httpGet.path=/livez' in script
    assert "healthz" not in script


def test_production_deploys_only_tested_commits_through_a_no_traffic_smoke_test():
    ci = yaml.safe_load(read(".github/workflows/ci.yml"))
    call = ci["jobs"]["deploy"]
    assert call["uses"] == "./.github/workflows/deploy.yml"
    assert set(call["needs"]) == {"checks", "audit", "migrations", "tests", "image"}
    assert call["if"] == "github.event_name == 'push' && github.ref == 'refs/heads/main'"
    assert call["permissions"] == {"contents": "read", "id-token": "write"}  # only this job may sign in to Google

    deploy = yaml.safe_load(read(".github/workflows/deploy.yml"))
    job = deploy["jobs"]["deploy"]
    assert job["if"] == "vars.CD_ENABLED == 'true' && github.ref == 'refs/heads/main'"
    assert deploy["concurrency"]["cancel-in-progress"] is False
    steps = [str(s.get("run", "")) + str(s.get("uses", "")) for s in job["steps"]]
    order = [next(i for i, s in enumerate(steps) if marker in s) for marker in (
        "planetary_defense.infrastructure.migrate", "google-github-actions/auth", "docker push",
        "--no-traffic", "scripts/smoke_url.sh", "--to-latest")]
    assert order == sorted(order), "migrate, sign in, push, deploy with no traffic, smoke-test, then traffic"
    auth = next(s for s in job["steps"] if "google-github-actions/auth" in s.get("uses", ""))
    assert set(auth["with"]) == {"workload_identity_provider", "service_account"}  # federation, never a key


def test_the_manual_deploy_uploads_only_a_clean_checkout_of_main():
    script = read("scripts/deploy_cloud_run.sh")
    guard = script.index("git status --porcelain")
    assert script.index('!= main ]') < guard < script.index("origin/main") < script.index("gcloud run deploy")


def test_the_setup_lets_only_this_repositorys_main_branch_deploy():
    setup = read("scripts/setup_github_deploy.sh")
    assert "assertion.repository == '${REPO}' && assertion.ref == 'refs/heads/main'" in setup
    assert "REPO=ksbn/neo-project" in setup
    assert "keys create" not in setup  # no service account key, ever
    assert "scripts/setup_github_deploy.sh" in read("docs/deploy.md")


FILLED = {"DB_PASSWORD": '"pg"', "AUTH_SESSION_SECRET": '"' + "s" * 48 + '"',
          "AUTH_GOOGLE_CLIENT_ID": '"x.apps.googleusercontent.com"', "AUTH_GOOGLE_CLIENT_SECRET": "gcs",
          "AUTH_ADMIN_EMAIL": "'admin@example.org'", "AUTH_PUBLIC_URL": '"https://astraea.example.run.app"'}


def run_deploy(tmp_path: Path, settings: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """The deploy script up to its settings checks, with this settings file and a stand-in gcloud."""
    env_file = tmp_path / "cloudrun.env.yaml"
    env_file.write_text("".join(f"{k}: {v}\n" for k, v in settings.items()) + 'DB_HOST: "ep-example-x"\n')
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gcloud").write_text("#!/bin/sh\nexit 0\n")
    (bin_dir / "gcloud").chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "ENV_FILE": str(env_file)}
    return subprocess.run(["bash", str(ROOT / "scripts/deploy_cloud_run.sh")], capture_output=True, text=True,
                          env=env, timeout=30)


@pytest.mark.parametrize("change", [{"AUTH_GOOGLE_CLIENT_ID": None}, {"AUTH_GOOGLE_CLIENT_SECRET": '""'},
                                    {"AUTH_ADMIN_EMAIL": "''"}, {"DB_PASSWORD": ""}, {"AUTH_PUBLIC_URL": "# later"}])
def test_the_deploy_script_refuses_a_missing_or_empty_sign_in_setting(tmp_path, change):
    key = next(iter(change))
    settings = {k: v for k, v in {**FILLED, **change}.items() if v is not None}
    result = run_deploy(tmp_path, settings)
    assert result.returncode == 2 and f"missing a value for: {key}" in result.stderr


def test_with_every_sign_in_setting_the_deploy_script_moves_on_to_the_next_check(tmp_path):
    result = run_deploy(tmp_path, FILLED)
    assert result.returncode == 2 and "example DB_HOST" in result.stderr  # past the sign-in check
