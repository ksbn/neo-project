#!/usr/bin/env bash
# One-time setup for automatic deploys (docs/deploy.md section 8, ADR 0011), run by a project Owner:
#
#   gcloud auth login && gcloud config set project YOUR_PROJECT && scripts/setup_github_deploy.sh
#
# Creates a GitHub sign-in that only this repository's main branch can use (Workload Identity Federation, no key)
# and a deploy account that may only deploy Cloud Run revisions, push to the one image repository, and act as the
# app's runtime account. Safe to run again: existing parts are skipped. Prints the GitHub variables to add.
set -euo pipefail

PROJECT_ID="$(gcloud config get-value project 2>/dev/null)"
PROJECT_NUMBER="$(gcloud projects describe "$PROJECT_ID" --format 'value(projectNumber)')"
REGION="${REGION:-europe-west1}"  # where the image repository is (the app's region); run again after moving
REPO=ksbn/neo-project
DEPLOYER="github-deployer@${PROJECT_ID}.iam.gserviceaccount.com"
RUNTIME="${PROJECT_NUMBER}-compute@developer.gserviceaccount.com"

echo "== Project ${PROJECT_ID} (${PROJECT_NUMBER})"

echo "== 1/6 Enable the sign-in APIs"
gcloud services enable iamcredentials.googleapis.com sts.googleapis.com

echo "== 2/6 Identity pool for GitHub"
if gcloud iam workload-identity-pools describe github --location global >/dev/null 2>&1; then
    echo "   exists, skipped"
else
    gcloud iam workload-identity-pools create github --location global --display-name "GitHub Actions"
fi

echo "== 3/6 GitHub provider (only ${REPO}, branch main)"
if gcloud iam workload-identity-pools providers describe github --location global \
        --workload-identity-pool github >/dev/null 2>&1; then
    echo "   exists, skipped"
else
    gcloud iam workload-identity-pools providers create-oidc github --location global \
        --workload-identity-pool github \
        --issuer-uri https://token.actions.githubusercontent.com \
        --attribute-mapping "google.subject=assertion.sub,attribute.repository=assertion.repository,attribute.ref=assertion.ref" \
        --attribute-condition "assertion.repository == '${REPO}' && assertion.ref == 'refs/heads/main'"
fi

echo "== 4/6 Deploy account"
if gcloud iam service-accounts describe "$DEPLOYER" >/dev/null 2>&1; then
    echo "   exists, skipped"
else
    gcloud iam service-accounts create github-deployer --display-name "GitHub deploys"
    sleep 10  # a new account takes a few seconds before roles can be granted to it
fi

echo "== 5/6 What the deploy account may do"
gcloud projects add-iam-policy-binding "$PROJECT_ID" \
    --member "serviceAccount:${DEPLOYER}" --role roles/run.developer --condition None >/dev/null
echo "   deploy Cloud Run revisions"
gcloud artifacts repositories add-iam-policy-binding cloud-run-source-deploy --location "$REGION" \
    --member "serviceAccount:${DEPLOYER}" --role roles/artifactregistry.writer >/dev/null
echo "   push images to cloud-run-source-deploy"
gcloud iam service-accounts add-iam-policy-binding "$RUNTIME" \
    --member "serviceAccount:${DEPLOYER}" --role roles/iam.serviceAccountUser >/dev/null
echo "   run the app as its runtime account"

echo "== 6/6 Only GitHub workflows from ${REPO} may use the deploy account"
gcloud iam service-accounts add-iam-policy-binding "$DEPLOYER" --role roles/iam.workloadIdentityUser \
    --member "principalSet://iam.googleapis.com/projects/${PROJECT_NUMBER}/locations/global/workloadIdentityPools/github/attribute.repository/${REPO}" \
    >/dev/null
echo "   done"

echo
echo "Done. Add these as GitHub repository VARIABLES (not secrets), plus CD_ENABLED=true:"
echo "GCP_PROJECT_ID=${PROJECT_ID}"
echo "GCP_WIF_PROVIDER=projects/${PROJECT_NUMBER}/locations/global/workloadIdentityPools/github/providers/github"
echo "GCP_DEPLOY_SA=${DEPLOYER}"
