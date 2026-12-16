"""scripts/cloud_run_secrets.py: secrets go to Secret Manager, only on stdin, and only when they changed."""

from __future__ import annotations

import importlib.util
from collections.abc import Sequence
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("cloud_run_secrets", ROOT / "scripts" / "cloud_run_secrets.py")
assert _spec and _spec.loader
secrets_script = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(secrets_script)

PROJECT, ACCOUNT = "astraea-test", "123-compute@developer.gserviceaccount.com"


class FakeSecretManager:
    """Answers the gcloud calls the script makes and records them."""

    def __init__(self, stored: dict[str, list[str]] | None = None) -> None:
        self.stored = stored or {}  # secret name -> versions
        self.calls: list[tuple[list[str], str | None]] = []

    def __call__(self, args: Sequence[str], stdin: str | None) -> tuple[int, str]:
        args = list(args)
        self.calls.append((args, stdin))
        verb = args[2:4]
        if verb[0] == "describe":
            return (0 if args[3] in self.stored else 1), ""
        if verb[0] == "create":
            self.stored[args[3]] = []
            return 0, ""
        if verb == ["versions", "access"]:
            versions = self.stored.get(args[args.index("--secret") + 1], [])
            return (0, versions[-1]) if versions else (1, "")
        if verb == ["versions", "add"]:
            self.stored[args[4]].append(stdin or "")
            return 0, ""
        if verb[0] == "add-iam-policy-binding":
            return 0, ""
        raise AssertionError(f"unexpected gcloud call: {args}")


SETTINGS = {"DB_HOST": "ep-x.eu-central-1.aws.neon.tech", "DB_PASSWORD": "pg-secret-value", "DB_SSLMODE": "require",
            "AUTH_GOOGLE_CLIENT_SECRET": "gcs-value-123", "AUTH_SESSION_SECRET": "s" * 48,
            "AUTH_GOOGLE_CLIENT_ID": "x.apps.googleusercontent.com", "MCP_TOKEN_SHA256": "",
            "TELEMETRY_ENABLED": "false", "MCP_ENABLED": "false"}


def test_secrets_are_split_from_plain_settings_and_empty_means_not_set():
    plain, secrets = secrets_script.split(SETTINGS)
    assert set(secrets) == {"DB_PASSWORD", "AUTH_GOOGLE_CLIENT_SECRET", "AUTH_SESSION_SECRET"}
    assert "MCP_TOKEN_SHA256" not in plain and "DB_PASSWORD" not in plain  # never a plain setting
    assert plain["DB_HOST"] == SETTINGS["DB_HOST"] and plain["TELEMETRY_ENABLED"] == "false"
    assert plain["AUTH_GOOGLE_CLIENT_ID"] == "x.apps.googleusercontent.com"  # an ID, not a credential
    assert secrets_script.secret_name("AUTH_GOOGLE_CLIENT_SECRET") == "astraea-auth-google-client-secret"


def test_settings_of_the_removed_logins_are_never_deployed():
    old = {**SETTINGS, "AUTH_USERNAME": "operator", "AUTH_PASSWORD_HASH": "scrypt:16384:8:1:abc:def",
           "AUTH_DEMO_PASSWORD_HASH": "scrypt:1:2:3:4:5", "AUTH_DEMO_UNTIL": "01/03/2027"}
    plain, secrets = secrets_script.split(old)
    assert not {k for k in {*plain, *secrets} if k == "AUTH_USERNAME" or "PASSWORD_HASH" in k or "DEMO" in k}


def test_a_first_sync_creates_each_secret_in_frankfurt_and_lets_only_the_app_read_it():
    gcloud = FakeSecretManager()
    _, secrets = secrets_script.split(SETTINGS)
    refs, report = secrets_script.sync(secrets, project=PROJECT, runtime_account=ACCOUNT, run=gcloud)

    assert refs == ("DB_PASSWORD=astraea-db-password:latest,"
                    "AUTH_GOOGLE_CLIENT_SECRET=astraea-auth-google-client-secret:latest,"
                    "AUTH_SESSION_SECRET=astraea-auth-session-secret:latest")
    assert gcloud.stored["astraea-db-password"] == ["pg-secret-value"]
    assert report == ["DB_PASSWORD: stored", "AUTH_GOOGLE_CLIENT_SECRET: stored", "AUTH_SESSION_SECRET: stored"]
    creates = [args for args, _ in gcloud.calls if args[2] == "create"]
    assert all(["--locations", "europe-west3"] == a[a.index("--locations"):a.index("--locations") + 2]
               for a in creates)
    grants = [args for args, _ in gcloud.calls if args[2] == "add-iam-policy-binding"]
    assert len(grants) == 3 and all(f"serviceAccount:{ACCOUNT}" in a and "roles/secretmanager.secretAccessor" in a
                                    for a in grants)


def test_values_travel_on_stdin_only():
    gcloud = FakeSecretManager()
    _, secrets = secrets_script.split(SETTINGS)
    secrets_script.sync(secrets, project=PROJECT, runtime_account=ACCOUNT, run=gcloud)
    for args, stdin in gcloud.calls:
        for value in secrets.values():
            assert value not in " ".join(args)
        assert stdin is None or "--data-file=-" in args


def test_a_new_version_only_when_the_value_changed():
    gcloud = FakeSecretManager({"astraea-db-password": ["pg-secret-value"],
                                "astraea-auth-google-client-secret": ["old-client-secret"],
                                "astraea-auth-session-secret": ["s" * 48]})
    _, secrets = secrets_script.split(SETTINGS)
    _, report = secrets_script.sync(secrets, project=PROJECT, runtime_account=ACCOUNT, run=gcloud)

    assert report == ["DB_PASSWORD: unchanged", "AUTH_GOOGLE_CLIENT_SECRET: new version",
                      "AUTH_SESSION_SECRET: unchanged"]
    assert gcloud.stored["astraea-auth-google-client-secret"] == ["old-client-secret", "gcs-value-123"]
    assert gcloud.stored["astraea-db-password"] == ["pg-secret-value"]


def test_a_failing_gcloud_call_stops_the_deploy():
    def refuse(args: Sequence[str], stdin: str | None) -> tuple[int, str]:
        return (1, "") if args[2] in ("describe", "create") else (0, "")

    with pytest.raises(SystemExit, match="Could not create astraea-db-password"):
        secrets_script.sync({"DB_PASSWORD": "x"}, project=PROJECT, runtime_account=ACCOUNT, run=refuse)


def test_every_credential_in_the_template_is_a_secret():
    template = yaml.safe_load((ROOT / "deploy" / "cloudrun.env.example.yaml").read_text())
    credentials = {k for k in template if k.endswith(("PASSWORD", "_KEY", "_SECRET", "_HASH", "_HEADERS", "SHA256"))}
    assert credentials == set(secrets_script.SECRET_KEYS)


def test_the_deploy_script_sends_only_plain_settings_as_environment_variables():
    script = (ROOT / "scripts" / "deploy_cloud_run.sh").read_text()
    assert '--env-vars-file "$PLAIN_ENV"' in script and '--set-secrets "$SECRETS"' in script
    assert '--env-vars-file "$ENV_FILE"' not in script
