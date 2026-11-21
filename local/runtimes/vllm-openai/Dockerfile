# The vLLM runtime, rebuilt with the security fixes released after upstream's image:
# OS packages from the Ubuntu archive, and Python packages the image scan flags.
# The pipeline mirrors and scans it like any runtime (-p vllm-image=...).
ARG VLLM_VERSION
FROM docker.io/vllm/vllm-openai:${VLLM_VERSION}
# The day of the build (build-runtime.sh): a new day runs the upgrades below again
# instead of reusing a cached layer with the packages of an older day.
ARG PATCHED_ON
RUN echo "patched on ${PATCHED_ON}" \
 && apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get upgrade -y --no-install-recommends \
 && apt-get clean && rm -rf /var/lib/apt/lists/*
# Every installed copy, wherever pip finds it (system and the image's own uv).
# pip too: it vendors its own certifi (pip/_vendor), which the scan reads from its SBOM.
ARG PY_UPGRADES="pip certifi uv pillow"
RUN python3 -m pip install --no-cache-dir --upgrade --break-system-packages ${PY_UPGRADES}
