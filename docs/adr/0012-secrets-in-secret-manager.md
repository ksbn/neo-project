# ADR 0012: The deployment's secrets in Google Secret Manager

* Status: Accepted
* Date: 2026-12-12
* Contract change: none. `scripts/deploy_cloud_run.sh` now calls `scripts/cloud_run_secrets.py`; the settings
  file and the way it is edited stay the same.

## Context

Cloud Run received every setting, secrets included, as plain environment variables (`--env-vars-file`). Anyone
with view access to the Google project could read the database password, the Groq and NASA keys, the session
secret and the password hashes in the console, in every revision.

## Decision

* **Secret settings go to Secret Manager**, one secret per setting, `astraea-<setting>` (e.g.
  `astraea-db-password`), replicated only in `europe-west3`, labelled `app=astraea`. Cloud Run references them as
  `KEY=astraea-key:latest` (`--set-secrets`); the rest stays plain (`--env-vars-file`, from a filtered copy).
* **The local file stays the single place to edit.** The script adds a version only when the value differs from
  the latest one, and grants the app's runtime account `secretAccessor` on each secret (nothing else). An empty
  value means "not set": the secret is no longer referenced, so emptying the demo hash ends the demo as before.
* **Values never leave stdin**: they reach gcloud as `--data-file=-`, never on a command line or in the output.
* **Which settings are secrets** is one list (`SECRET_KEYS`); a test checks it covers every credential in the
  settings template.

## Alternatives considered

* **Secrets only in Secret Manager, edited in the console**: two places to keep in sync, and the console is
  slower to use than a file the operator already has.
* **Mounting secrets as files**: the app reads environment variables everywhere; no benefit here.
* **Pinned versions instead of `latest`**: pinning makes each change a two-step edit; `latest` with a new
  revision per change (the script always deploys one) gives the same control.

## Consequences

* The automatic deploys (ADR 0011) change only the image, so they keep the secret references as they are; the
  deploy account needs no access to the secrets.
* Revisions made before this still hold the plain values until deleted (docs/deploy.md section 10).
* The scheduled job keeps its own copies in GitHub secrets; those are not visible to project viewers.
