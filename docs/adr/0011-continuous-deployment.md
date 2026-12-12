# ADR 0011: Continuous deployment from GitHub Actions to Cloud Run

* Status: Accepted
* Date: 2026-12-11
* Contract change: none. New workflow `deploy.yml` (called by CI on `main`), new script `scripts/smoke_url.sh`,
  new repository variables `CD_ENABLED`, `GCP_PROJECT_ID`, `GCP_WIF_PROVIDER`, `GCP_DEPLOY_SA` (and optional
  `GCP_REGION`, `CLOUD_RUN_SERVICE`).

## Context

Deploys ran from the operator's laptop: `scripts/deploy_cloud_run.sh` uploads the working tree with
`gcloud run deploy --source .`. So code that never went through CI, or was never committed, could go live, and
the operator had to remember to migrate Neon first. Nothing checked the new revision before it took traffic.

## Decision

**CI deploys `main` once all its jobs pass** (`ci.yml` calls `deploy.yml`):

1. apply new migrations to Neon (the migrator holds an advisory lock, so it never overlaps the scheduled job);
2. build the image from the commit and push it to Artifact Registry, tagged with the commit SHA;
3. deploy it as a new revision with **no traffic**, under a tag that gives it its own URL;
4. run `scripts/smoke_url.sh` against that URL (`/livez`, `/readyz`, the login page, `401` from the API);
5. only then move all traffic to it, and remove the tag.

A failure at any step leaves traffic on the running revision. Rolling back is moving traffic to the previous
revision, in the console or with one `gcloud run services update-traffic` command.

**Only the image changes.** Settings and secrets stay as the service has them; `scripts/deploy_cloud_run.sh`
remains the way to change them, and now refuses to run from anything but a clean checkout equal to `origin/main`.

**No Google key in GitHub.** GitHub's short-lived OIDC token is exchanged through Workload Identity Federation.
The provider accepts tokens only from this repository's `main` branch, and the deploy account may deploy Cloud Run
revisions, push to the one image repository, and act as the app's runtime account; nothing else.

**Off until configured**: the workflow does nothing unless `CD_ENABLED` is `"true"`.

## Alternatives considered

* **Keep deploying by hand**: no gate between CI and production, and the migration order depends on memory.
* **A service account JSON key as a GitHub secret**: long-lived and copyable; Google itself recommends federation.
* **Cloud Build triggers**: a second CI system with its own configuration; the checks already live in GitHub.
* **Gradual rollout (10% → 100%)**: with one operator and `max-instances 1`, a no-traffic smoke test catches the
  same failures with less machinery.

## Consequences

* Every production change is a commit on `main` that passed CI; the revision carries a `commit` label.
* Migrations must stay backward compatible (old code keeps working on the migrated database), as before.
* The image is rebuilt in the deploy job from the same commit and lock file CI tested; the Debian security
  updates applied during the build may be a few hours newer than the scanned image.
* The runtime secrets moved to Secret Manager in ADR 0012; the image-only deploys keep their references.
