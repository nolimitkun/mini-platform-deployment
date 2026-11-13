FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir "boto3==1.43.110"
COPY ca.crt /usr/local/share/ca-certificates/onboarding-local-ca.crt
RUN update-ca-certificates
# urllib uses the system store via ssl defaults; make it explicit for certifi-based clients too
ENV SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt \
    AWS_REQUEST_CHECKSUM_CALCULATION=when_required \
    AWS_RESPONSE_CHECKSUM_VALIDATION=when_required
