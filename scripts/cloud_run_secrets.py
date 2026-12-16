"""Keep the deployment's secrets in Google Secret Manager, not in plain Cloud Run settings (docs/deploy.md).

``scripts/deploy_cloud_run.sh`` calls it with the settings file. For every secret setting that has a value it
makes sure the secret ``astraea-<setting>`` exists (stored in europe-west3 only), adds a version only when the
value changed, and lets the app's runtime account read it. Then it writes the settings *without* the secrets
(for ``--env-vars-file``) and prints the ``--set-secrets`` argument (``KEY=astraea-key:latest,...``).

The local file stays the one place you edit: an empty value means "not set", so a secret is only referenced
while the file has a value for it. Settings of the removed password and demo logins (ADR 0014) are dropped, so a
leftover password hash never becomes a plain setting.

Secret values reach gcloud on stdin only: never on a command line, in a log, or on the terminal.

    python scripts/cloud_run_secrets.py deploy/cloudrun.env.yaml OUT.yaml --project P --runtime-account SA
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Final

import yaml

#: Settings that are credentials or would let someone in; everything else stays a plain setting.
SECRET_KEYS: Final = ("DB_PASSWORD", "NASA_API_KEY", "GROQ_API_KEY", "TELEMETRY_OTLP_HEADERS",
                      "AUTH_SESSION_SECRET", "AUTH_GOOGLE_CLIENT_SECRET", "MCP_TOKEN_SHA256")
#: Settings of the password and demo logins that Google sign-in replaced (ADR 0014): never deployed again.
REMOVED_KEYS: Final = frozenset({"AUTH_USERNAME", "AUTH_PASSWORD_HASH", "AUTH_DEMO_USERNAME",
                                 "AUTH_DEMO_PASSWORD_HASH", "AUTH_DEMO_UNTIL", "AUTH_DEMO_ANALYSES_PER_HOUR"})
LOCATION: Final = "europe-west3"  # the secrets stay in Frankfurt, like the app

#: ``run(args, stdin) -> (exit code, stdout)``; gcloud in production, a fake in the tests.
Runner = Callable[[Sequence[str], str | None], tuple[int, str]]


def secret_name(key: str) -> str:
    return "astraea-" + key.lower().replace("_", "-")


def split(settings: Mapping[str, object]) -> tuple[dict[str, str], dict[str, str]]:
    """``(plain settings, secrets with a value)``; a secret setting left empty is simply not set, and removed
    settings are left out."""
    settings = {k: v for k, v in settings.items() if k not in REMOVED_KEYS}
    plain = {k: "" if v is None else str(v) for k, v in settings.items() if k not in SECRET_KEYS}
    secrets = {k: str(v) for k, v in settings.items() if k in SECRET_KEYS and v not in (None, "")}
    return plain, secrets


def sync(secrets: Mapping[str, str], *, project: str, runtime_account: str, run: Runner) -> tuple[str, list[str]]:
    """Make Secret Manager hold these values; ``(the --set-secrets argument, one report line per secret)``."""
    report, refs = [], []
    for key, value in secrets.items():
        name = secret_name(key)
        scope = ["--project", project]
        if run(["gcloud", "secrets", "describe", name, *scope], None)[0] != 0:
            _ok(run(["gcloud", "secrets", "create", name, *scope, "--replication-policy", "user-managed",
                     "--locations", LOCATION, "--labels", "app=astraea"], None), f"create {name}")
            current = None
        else:
            code, out = run(["gcloud", "secrets", "versions", "access", "latest", "--secret", name, *scope], None)
            current = out if code == 0 else None
        if current == value:
            report.append(f"{key}: unchanged")
        else:
            _ok(run(["gcloud", "secrets", "versions", "add", name, *scope, "--data-file=-"], value), f"store {name}")
            report.append(f"{key}: {'new version' if current is not None else 'stored'}")
        _ok(run(["gcloud", "secrets", "add-iam-policy-binding", name, *scope,
                 "--member", f"serviceAccount:{runtime_account}", "--role", "roles/secretmanager.secretAccessor"],
                None), f"let the app read {name}")
        refs.append(f"{key}={name}:latest")
    return ",".join(refs), report


def _ok(result: tuple[int, str], what: str) -> None:
    if result[0] != 0:
        raise SystemExit(f"Could not {what} in Secret Manager (gcloud exit {result[0]}).")


def _gcloud(args: Sequence[str], stdin: str | None) -> tuple[int, str]:  # pragma: no cover - calls Google
    done = subprocess.run(list(args), input=stdin, capture_output=True, text=True, check=False)
    if done.returncode != 0 and "versions access" not in " ".join(args) and "describe" not in args:
        print(done.stderr.strip(), file=sys.stderr)  # gcloud's own error (it never contains the value)
    return done.returncode, done.stdout


def main(argv: Sequence[str] | None = None) -> None:  # pragma: no cover - wiring
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("settings", type=Path)
    parser.add_argument("plain_out", type=Path, help="where to write the settings without the secrets")
    parser.add_argument("--project", required=True)
    parser.add_argument("--runtime-account", required=True, help="the service account the app runs as")
    args = parser.parse_args(argv)
    plain, secrets = split(yaml.safe_load(args.settings.read_text()) or {})
    args.plain_out.write_text(yaml.safe_dump(plain, sort_keys=False))
    refs, report = sync(secrets, project=args.project, runtime_account=args.runtime_account, run=_gcloud)
    for line in report:
        print(f"  secret {line}", file=sys.stderr)
    print(refs)


if __name__ == "__main__":  # pragma: no cover
    main()
