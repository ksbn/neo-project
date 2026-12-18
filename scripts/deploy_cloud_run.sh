#!/bin/bash
# Build and deploy neo-api to Google Cloud Run from this checkout (docs/deploy.md).
#
#   scripts/deploy_cloud_run.sh                 # project from `gcloud config`, region europe-west1
#   REGION=europe-west3 scripts/deploy_cloud_run.sh   # another region
#
# Settings come from deploy/cloudrun.env.yaml (git-ignored; copy deploy/cloudrun.env.example.yaml). The secret
# ones (passwords, keys, hashes) go to Google Secret Manager first (scripts/cloud_run_secrets.py), and Cloud Run
# reads them from there; the rest are plain settings. Run it from the project's venv (it needs PyYAML).
# The service is reachable without Cloud Run's own access control (--allow-unauthenticated) because the app has
# its own sign-in with Google for an allow-list (ADR 0014), which the image makes mandatory (AUTH_REQUIRED=true).
set -euo pipefail
cd "$(dirname "$0")/.."

SERVICE="${SERVICE:-astraea}"
# Belgium: near Neon (Frankfurt) and one of the regions where Cloud Run maps custom domains (docs/deploy.md 11).
REGION="${REGION:-europe-west1}"
ENV_FILE="${ENV_FILE:-deploy/cloudrun.env.yaml}"

command -v gcloud >/dev/null || { echo "Install the Google Cloud CLI first: https://cloud.google.com/sdk/docs/install" >&2; exit 2; }
[ -f "$ENV_FILE" ] || { echo "Missing $ENV_FILE: copy deploy/cloudrun.env.example.yaml and fill it in." >&2; exit 2; }
# Settings the app can't start without (sign-in, ADR 0014; the database): each must be in the file with a value.
REQUIRED="DB_PASSWORD AUTH_SESSION_SECRET AUTH_GOOGLE_CLIENT_ID AUTH_GOOGLE_CLIENT_SECRET AUTH_ADMIN_EMAIL AUTH_PUBLIC_URL"
missing=""
for key in $REQUIRED; do
    grep -qE "^${key}:[[:space:]]*(\"[^\"]+\"|'[^']+'|[^\"'[:space:]#][^[:space:]]*)" "$ENV_FILE" || missing="$missing $key"
done
if [ -n "$missing" ]; then
    echo "$ENV_FILE is missing a value for:$missing (docs/deploy.md section 9). Save the file after editing." >&2
    exit 2
fi
if grep -qE '^DB_HOST: *"ep-example-' "$ENV_FILE"; then
    echo "$ENV_FILE still has the template's example DB_HOST: use your Neon PGHOST (Connect -> Parameters only)." >&2
    exit 2
fi

# One instance at most: the cost stays at zero when idle, and the per-client rate limits live in memory.
# `--source .` uploads this folder, so it must be exactly what CI tested: main, clean, and equal to GitHub's main.
# (Code normally deploys itself after CI, docs/deploy.md section 8; this script is for settings, or without it.)
if [ "$(git rev-parse --abbrev-ref HEAD)" != main ]; then
    echo "Deploy from main only (now on $(git rev-parse --abbrev-ref HEAD)): git switch main && git pull" >&2
    exit 2
fi
if [ -n "$(git status --porcelain)" ]; then
    echo "Uncommitted or untracked files would be uploaded too; commit, stash or remove them first:" >&2
    git status --short >&2
    exit 2
fi
git fetch --quiet origin main
if [ "$(git rev-parse HEAD)" != "$(git rev-parse origin/main)" ]; then
    echo "This checkout differs from GitHub's main; git pull (or push) first." >&2
    exit 2
fi

PROJECT="$(gcloud config get-value project 2>/dev/null)"
python3 -c "import yaml" 2>/dev/null || { echo "Run it from the venv: source venv/bin/activate" >&2; exit 2; }
gcloud services enable secretmanager.googleapis.com --project "$PROJECT" --quiet
RUNTIME_ACCOUNT="$(gcloud run services describe "$SERVICE" --region "$REGION" \
    --format 'value(spec.template.spec.serviceAccountName)' 2>/dev/null || true)"
if [ -z "$RUNTIME_ACCOUNT" ]; then  # a new service runs as the project's default compute account
    RUNTIME_ACCOUNT="$(gcloud projects describe "$PROJECT" --format 'value(projectNumber)')-compute@developer.gserviceaccount.com"
fi
PLAIN_ENV="$(mktemp)"
trap 'rm -f "$PLAIN_ENV"' EXIT
echo "Secrets -> Secret Manager:"
SECRETS="$(python3 scripts/cloud_run_secrets.py "$ENV_FILE" "$PLAIN_ENV" --project "$PROJECT" \
    --runtime-account "$RUNTIME_ACCOUNT")"

gcloud run deploy "$SERVICE" \
    --source . \
    --region "$REGION" \
    --env-vars-file "$PLAIN_ENV" \
    --set-secrets "$SECRETS" \
    --allow-unauthenticated \
    --min-instances 0 \
    --max-instances 1 \
    --cpu 1 \
    --memory 512Mi \
    --timeout 120 \
    --startup-probe "httpGet.path=/livez,periodSeconds=2,timeoutSeconds=2,failureThreshold=15" \
    --liveness-probe "httpGet.path=/livez,periodSeconds=30,timeoutSeconds=5,failureThreshold=3" \
    --quiet

# Each deploy stores a ~330 MB image in Artifact Registry ("cloud-run-source-deploy"), and its free storage is
# small: keep only the last two images (deploy/artifact-cleanup-policy.json; Keep rules win over Delete, and
# Google applies the policy about once a day). Best effort: a failure here never fails the deploy.
if ! gcloud artifacts repositories set-cleanup-policies cloud-run-source-deploy \
        --location "$REGION" --policy deploy/artifact-cleanup-policy.json --no-dry-run --quiet >/dev/null 2>&1; then
    echo "Note: could not set the image cleanup policy; old images may slowly use storage (see docs/deploy.md)." >&2
fi

gcloud run services describe "$SERVICE" --region "$REGION" --format 'value(status.url)'
