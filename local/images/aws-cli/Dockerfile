FROM amazon/aws-cli:latest
# Recent AWS SDKs send flexible checksums (CRC64NVME) by default, which this MinIO
# rejects on multipart uploads (InvalidRequestParameter). Only checksum when required.
ENV AWS_REQUEST_CHECKSUM_CALCULATION=when_required \
    AWS_RESPONSE_CHECKSUM_VALIDATION=when_required
ENTRYPOINT []
