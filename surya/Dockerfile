ARG RUNTIME_BASE=mice-security-pr50-runtime@sha256:5c8b7501f3f08e55d5d4fbcb9748501b6ae8c6c99406d9e21bbc67ada56895ed
FROM ${RUNTIME_BASE} AS dependencies
USER root
RUN rm -rf /app/.venv && uv venv --python /usr/local/bin/python /app/.venv
COPY surya/requirements.lock /tmp/requirements.lock
COPY surya/requirements.document.lock /tmp/requirements.document.lock
RUN --mount=type=cache,id=mice-uv-python312,target=/root/.cache/uv,sharing=locked \
    uv pip install --python /app/.venv/bin/python --only-binary :all: --require-hashes -r /tmp/requirements.lock \
    && uv pip install --python /app/.venv/bin/python -r /tmp/requirements.document.lock \
    && uv pip check --python /app/.venv/bin/python

FROM ${RUNTIME_BASE}
USER root
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get dist-upgrade -y \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends libgomp1 libseccomp2 libcurl4t64 \
    && rm -rf /var/lib/apt/lists/* /app/.venv
COPY --from=dependencies /app/.venv /app/.venv
# Local contexts contain only verified upstream release binaries and pinned weights.
COPY --from=surya_backend / /opt/llama/
COPY --from=surya_models / /opt/surya-models/
COPY surya/models.lock.json /opt/surya-models/models.lock.json
COPY surya/verify_models.py /app/verify_models.py
COPY app /app/app
ENV PATH=/opt/llama:/app/.venv/bin:/usr/local/bin:/usr/bin:/bin \
    HF_HUB_OFFLINE=1 HF_DATASETS_OFFLINE=1 TRANSFORMERS_OFFLINE=1 \
    OCR_BACKEND=surya TORCH_DEVICE=cpu DISABLE_TQDM=true \
    SURYA_INFERENCE_BACKEND=llamacpp LLAMA_CPP_NGL=0 LLAMA_CPP_NO_MMPROJ_OFFLOAD=true \
    SURYA_INFERENCE_PARALLEL=1 SURYA_INFERENCE_TIMEOUT_SECONDS=600 \
    LLAMA_CPP_BINARY=/opt/llama/llama-server \
    SURYA_GGUF_LOCAL_MODEL_PATH=/opt/surya-models/surya-2.5.gguf \
    SURYA_GGUF_LOCAL_MMPROJ_PATH=/opt/surya-models/surya-2.5-mmproj.gguf
RUN cd /opt/surya-models && sha256sum -c SHA256SUMS \
    && python /app/verify_models.py \
    && llama-server --version && python -c 'from surya import RecognitionPredictor, SuryaInferenceManager'
RUN install -d -o 10001 -g 10001 -m 0770 /run/surya
USER mice
CMD ["python", "-m", "app.parser_service"]