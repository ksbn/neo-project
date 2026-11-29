#!/bin/bash
# Build and deploy neo-api to Google Cloud Run from this checkout (docs/deploy.md).
#
#   scripts/deploy_cloud_run.sh                 # project from `gcloud config`, region europe-west3
#   REGION=europe-west1 scripts/deploy_cloud_run.sh
#
# Settings come from deploy/cloudrun.env.yaml (git-ignored; copy deploy/cloudrun.env.example.yaml).
# The service is reachable without Google sign-in (--allow-unauthenticated) because the app has its own
# operator login, which the image makes mandatory (AUTH_REQUIRED=true).
set -euo pipefail
cd "$(dirname "$0")/.."

SERVICE="${SERVICE:-astraea}"
REGION="${REGION:-europe-west3}"   # Frankfurt, next to Neon's aws-eu-central-1
ENV_FILE="deploy/cloudrun.env.yaml"

command -v gcloud >/dev/null || { echo "Install the Google Cloud CLI first: https://cloud.google.com/sdk/docs/install" >&2; exit 2; }
[ -f "$ENV_FILE" ] || { echo "Missing $ENV_FILE: copy deploy/cloudrun.env.example.yaml and fill it in." >&2; exit 2; }
if grep -qE '^(DB_PASSWORD|AUTH_PASSWORD_HASH|AUTH_SESSION_SECRET): *""' "$ENV_FILE"; then
    echo "$ENV_FILE still has empty DB_PASSWORD / AUTH_PASSWORD_HASH / AUTH_SESSION_SECRET." >&2
    exit 2
fi

# One instance at most: the cost stays at zero when idle, and the per-client rate limits live in memory.
gcloud run deploy "$SERVICE" \
    --source . \
    --region "$REGION" \
    --env-vars-file "$ENV_FILE" \
    --allow-unauthenticated \
    --min-instances 0 \
    --max-instances 1 \
    --cpu 1 \
    --memory 512Mi \
    --timeout 120 \
    --quiet

gcloud run services describe "$SERVICE" --region "$REGION" --format 'value(status.url)'
