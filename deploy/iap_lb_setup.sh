#!/usr/bin/env bash
# LoanCare on Cloud Run behind HTTPS LB + IAP (Mastech-login access),
# compliant with org policy run.allowedIngress = internal-and-cloud-load-balancing.
# Usage: bash deploy/iap_lb_setup.sh
set -euo pipefail

PROJECT=ctoteam
REGION=asia-south1
SERVICE=loancare-demo
NAME=loancare
DOMAIN_MEMBER="domain:mastechdigital.com"   # who may log in via IAP

echo "== 1. Switch Cloud Run ingress to internal-and-cloud-load-balancing =="
gcloud run services update "$SERVICE" --project "$PROJECT" --region "$REGION" \
  --ingress internal-and-cloud-load-balancing --quiet

echo "== 2. Reserve global static IP =="
gcloud compute addresses create "$NAME-ip" --global --project "$PROJECT" --quiet 2>/dev/null || true
IP=$(gcloud compute addresses describe "$NAME-ip" --global --project "$PROJECT" --format='value(address)')
HOST="${IP}.nip.io"
echo "   IP: $IP   Host: $HOST"

echo "== 3. Self-signed certificate for $HOST (demo; swap for managed cert + real domain later) =="
if ! gcloud compute ssl-certificates describe "$NAME-cert" --global --project "$PROJECT" >/dev/null 2>&1; then
  TMP=$(mktemp -d)
  openssl req -x509 -newkey rsa:2048 -nodes -days 365 \
    -keyout "$TMP/key.pem" -out "$TMP/cert.pem" -subj "//CN=$HOST" \
    -addext "subjectAltName=DNS:$HOST"
  gcloud compute ssl-certificates create "$NAME-cert" --global --project "$PROJECT" \
    --certificate "$TMP/cert.pem" --private-key "$TMP/key.pem"
  rm -rf "$TMP"
fi

echo "== 4. Serverless NEG -> backend service =="
gcloud compute network-endpoint-groups create "$NAME-neg" --project "$PROJECT" \
  --region "$REGION" --network-endpoint-type=serverless \
  --cloud-run-service="$SERVICE" --quiet 2>/dev/null || true
gcloud compute backend-services create "$NAME-bes" --global --project "$PROJECT" \
  --load-balancing-scheme=EXTERNAL_MANAGED --quiet 2>/dev/null || true
gcloud compute backend-services add-backend "$NAME-bes" --global --project "$PROJECT" \
  --network-endpoint-group="$NAME-neg" \
  --network-endpoint-group-region="$REGION" --quiet 2>/dev/null || true

echo "== 5. URL map + HTTPS proxy + forwarding rule =="
gcloud compute url-maps create "$NAME-um" --project "$PROJECT" \
  --default-service "$NAME-bes" --quiet 2>/dev/null || true
gcloud compute target-https-proxies create "$NAME-proxy" --project "$PROJECT" \
  --url-map "$NAME-um" --ssl-certificates "$NAME-cert" --quiet 2>/dev/null || true
gcloud compute forwarding-rules create "$NAME-fr" --global --project "$PROJECT" \
  --load-balancing-scheme=EXTERNAL_MANAGED --address "$NAME-ip" \
  --target-https-proxy "$NAME-proxy" --ports 443 --quiet 2>/dev/null || true

echo "== 6. Enable IAP (Google-managed OAuth) on the backend service =="
gcloud compute backend-services update "$NAME-bes" --global --project "$PROJECT" --iap=enabled

echo "== 7. Allow IAP service agent to invoke the Cloud Run service =="
PROJECT_NUMBER=$(gcloud projects describe "$PROJECT" --format='value(projectNumber)')
gcloud run services add-iam-policy-binding "$SERVICE" --project "$PROJECT" --region "$REGION" \
  --member="serviceAccount:service-${PROJECT_NUMBER}@gcp-sa-iap.iam.gserviceaccount.com" \
  --role=roles/run.invoker --quiet

echo "== 8. Grant Mastech users IAP access =="
gcloud iap web add-iam-policy-binding --project "$PROJECT" \
  --resource-type=backend-services --service="$NAME-bes" \
  --member="$DOMAIN_MEMBER" --role=roles/iap.httpsResourceAccessor --quiet

echo ""
echo "DONE. Open:  https://$HOST"
echo "Login: any @mastechdigital.com Google account (IAP)."
echo "Note: self-signed cert -> browser shows one warning; click Advanced > Proceed."
echo "LB propagation can take 5-10 minutes after first setup."
