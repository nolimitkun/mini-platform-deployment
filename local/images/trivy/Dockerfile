FROM aquasec/trivy:latest
COPY ca.crt /usr/local/share/ca-certificates/onboarding-local-ca.crt
RUN cat /usr/local/share/ca-certificates/onboarding-local-ca.crt >> /etc/ssl/certs/ca-certificates.crt
