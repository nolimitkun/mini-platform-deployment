FROM python:3.12-slim
# Latest huggingface_hub on purpose: checks whether `huggingface-cli` still exists.
# awscli: download-model copies an already-published revision from the internal store.
RUN pip install --no-cache-dir "huggingface_hub[hf_xet]" awscli
# Recent AWS SDKs send flexible checksums by default, which this MinIO rejects.
ENV AWS_REQUEST_CHECKSUM_CALCULATION=when_required \
    AWS_RESPONSE_CHECKSUM_VALIDATION=when_required
