#!/usr/bin/env bash
#
# Deploys this server to Cloud Run behind Google OAuth, so it can be added to
# Claude (web, desktop and mobile) as a custom connector.
#
# Run it in Google Cloud Shell (https://shell.cloud.google.com):
#
#   git clone -b manage-tools https://github.com/zstergios/google-ads-mcp
#   cd google-ads-mcp
#   ./scripts/deploy_cloud_run.sh
#
# Before the first run, in the Google Cloud console of the project:
#   1. Enable the Google Ads API. On its Overview page apply for Explorer
#      access; without it only test accounts work.
#   2. Configure Google Auth Platform: audience External with your Google
#      account as a test user, and the scope
#      https://www.googleapis.com/auth/adwords under Data access. Publishing
#      the app ("In production") stops the sign-in from expiring every 7 days.
# The script then shows the redirect URI for the OAuth client it asks for.
#
# Running it again later only rebuilds and redeploys the code. To change the
# OAuth client, run it with OAUTH_CLIENT_ID set.
#
# Optional settings (environment variables):
#   PROJECT_ID         Google Cloud project (default: active gcloud project)
#   REGION             Cloud Run and Firestore region (default: europe-west1)
#   SERVICE            Cloud Run service name (default: google-ads-mcp)
#   LOGIN_CUSTOMER_ID  Manager account ID, when accounts are reached through one
#   OAUTH_CLIENT_ID    OAuth client ID; asked for on the first run

set -euo pipefail

PROJECT_ID="${PROJECT_ID:-$(gcloud config get-value project 2>/dev/null)}"
REGION="${REGION:-europe-west1}"
SERVICE="${SERVICE:-google-ads-mcp}"
LOGIN_CUSTOMER_ID="${LOGIN_CUSTOMER_ID:-}"
OAUTH_CLIENT_ID="${OAUTH_CLIENT_ID:-}"

REPOSITORY="mcp-servers"
CLIENT_SECRET_NAME="${SERVICE}-oauth-client-secret"
JWT_SECRET_NAME="${SERVICE}-jwt-signing-key"

log()
{
    printf '\n==> %s\n' "$*"
}

fail()
{
    printf '\nError: %s\n' "$*" >&2
    exit 1
}

exists()
{
    "$@" --project "${PROJECT_ID}" >/dev/null 2>&1
}

enable_apis()
{
    log "Enabling the required APIs"
    gcloud services enable \
        googleads.googleapis.com \
        run.googleapis.com \
        cloudbuild.googleapis.com \
        artifactregistry.googleapis.com \
        secretmanager.googleapis.com \
        firestore.googleapis.com \
        --project "${PROJECT_ID}"
}

create_repository()
{
    if exists gcloud artifacts repositories describe "${REPOSITORY}" \
        --location "${REGION}"
    then
        return
    fi
    log "Creating the Artifact Registry repository ${REPOSITORY}"
    gcloud artifacts repositories create "${REPOSITORY}" \
        --repository-format docker \
        --location "${REGION}" \
        --project "${PROJECT_ID}"
}

create_firestore()
{
    if exists gcloud firestore databases describe --database "(default)"
    then
        return
    fi
    log "Creating the Firestore database that keeps OAuth sessions"
    gcloud firestore databases create \
        --location "${REGION}" \
        --type firestore-native \
        --project "${PROJECT_ID}"
}

create_service_account()
{
    if ! exists gcloud iam service-accounts describe "${SERVICE_ACCOUNT}"
    then
        log "Creating the service account ${SERVICE_ACCOUNT}"
        gcloud iam service-accounts create "${SERVICE}" \
            --display-name "Google Ads MCP server" \
            --project "${PROJECT_ID}"
    fi
    gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
        --member "serviceAccount:${SERVICE_ACCOUNT}" \
        --role roles/datastore.user \
        --condition None >/dev/null
}

store_secret()
{
    local name="$1"
    local value="$2"

    if ! exists gcloud secrets describe "${name}"
    then
        gcloud secrets create "${name}" \
            --replication-policy automatic \
            --project "${PROJECT_ID}" >/dev/null
    fi
    printf '%s' "${value}" | gcloud secrets versions add "${name}" \
        --data-file - \
        --project "${PROJECT_ID}" >/dev/null
    gcloud secrets add-iam-policy-binding "${name}" \
        --member "serviceAccount:${SERVICE_ACCOUNT}" \
        --role roles/secretmanager.secretAccessor \
        --project "${PROJECT_ID}" >/dev/null
}

ask_oauth_client()
{
    cat <<EOF

Create the OAuth client in Google Auth Platform > Clients > Create client:
  https://console.cloud.google.com/auth/clients/create?project=${PROJECT_ID}
  Application type:        Web application
  Authorized redirect URI: ${SERVICE_URL}/auth/callback

EOF
    if [[ -z "${OAUTH_CLIENT_ID}" ]]
    then
        read -r -p "OAuth client ID: " OAUTH_CLIENT_ID
    fi
    read -r -s -p "OAuth client secret: " OAUTH_CLIENT_SECRET
    echo
    [[ -n "${OAUTH_CLIENT_ID}" && -n "${OAUTH_CLIENT_SECRET}" ]] \
        || fail "The OAuth client ID and secret are required."
}

build_image()
{
    log "Building the container image (a few minutes)"
    gcloud builds submit \
        --tag "${IMAGE}" \
        --project "${PROJECT_ID}" \
        "$(dirname "$0")/.."
}

deploy_service()
{
    local env_vars="GOOGLE_CLOUD_PROJECT=${PROJECT_ID}"
    env_vars+=",GOOGLE_ADS_MCP_OAUTH_CLIENT_ID=${OAUTH_CLIENT_ID}"
    env_vars+=",GOOGLE_ADS_MCP_BASE_URL=${SERVICE_URL}"
    env_vars+=",GOOGLE_ADS_MCP_STORAGE_TYPE=firestore"
    env_vars+=",GOOGLE_ADS_MCP_STORAGE_FIRESTORE_PROJECT=${PROJECT_ID}"
    if [[ -n "${LOGIN_CUSTOMER_ID}" ]]
    then
        env_vars+=",GOOGLE_ADS_LOGIN_CUSTOMER_ID=${LOGIN_CUSTOMER_ID//-/}"
    fi

    local secrets="GOOGLE_ADS_MCP_OAUTH_CLIENT_SECRET=${CLIENT_SECRET_NAME}:latest"
    secrets+=",GOOGLE_ADS_MCP_JWT_SIGNING_KEY=${JWT_SECRET_NAME}:latest"

    log "Deploying ${SERVICE} to Cloud Run"
    gcloud run deploy "${SERVICE}" \
        --image "${IMAGE}" \
        --region "${REGION}" \
        --service-account "${SERVICE_ACCOUNT}" \
        --allow-unauthenticated \
        --set-env-vars "${env_vars}" \
        --set-secrets "${secrets}" \
        --project "${PROJECT_ID}"
}

redeploy_service()
{
    log "Deploying the new code to ${SERVICE}"
    gcloud run deploy "${SERVICE}" \
        --image "${IMAGE}" \
        --region "${REGION}" \
        --project "${PROJECT_ID}"
}

check_service()
{
    local metadata="${SERVICE_URL}/.well-known/oauth-authorization-server"
    local status
    status="$(curl -s -o /dev/null -w '%{http_code}' "${metadata}" || true)"
    if [[ "${status}" != "200" ]]
    then
        printf '\nWarning: %s answered %s. Check the service logs:\n' \
            "${metadata}" "${status}"
        printf '  gcloud run services logs read %s --region %s\n' \
            "${SERVICE}" "${REGION}"
    fi
}

main()
{
    [[ -n "${PROJECT_ID}" ]] \
        || fail "Set PROJECT_ID or run: gcloud config set project PROJECT_ID"

    local project_number
    project_number="$(gcloud projects describe "${PROJECT_ID}" \
        --format 'value(projectNumber)')"

    SERVICE_URL="https://${SERVICE}-${project_number}.${REGION}.run.app"
    IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/${REPOSITORY}/${SERVICE}:latest"
    SERVICE_ACCOUNT="${SERVICE}@${PROJECT_ID}.iam.gserviceaccount.com"

    enable_apis
    create_repository

    if exists gcloud run services describe "${SERVICE}" --region "${REGION}" \
        && [[ -z "${OAUTH_CLIENT_ID}" ]]
    then
        build_image
        redeploy_service
    else
        create_firestore
        create_service_account
        ask_oauth_client
        store_secret "${CLIENT_SECRET_NAME}" "${OAUTH_CLIENT_SECRET}"
        if ! exists gcloud secrets describe "${JWT_SECRET_NAME}"
        then
            store_secret "${JWT_SECRET_NAME}" "$(openssl rand -hex 32)"
        fi
        build_image
        deploy_service
    fi

    check_service

    cat <<EOF

Done. Add the server to Claude as a custom connector:
  Connector URL: ${SERVICE_URL}/mcp
Leave the advanced OAuth settings empty and sign in with the Google account
that has access to your Google Ads accounts.
EOF
}

main "$@"
