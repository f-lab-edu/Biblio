# ── Builder ──────────────────────────────────────────────
FROM python:3.12-slim AS builder

ENV POETRY_VIRTUALENVS_IN_PROJECT=true \
    POETRY_NO_INTERACTION=1

RUN pip install --no-cache-dir poetry

WORKDIR /app

COPY pyproject.toml poetry.lock ./
RUN poetry install --only main --no-root

# torch 빌드 종류. 기본값 cpu는 poetry.lock의 CPU 전용 torch를 그대로 쓴다(운영 배포).
# cu126처럼 CUDA 종류를 주면 같은 버전의 torch를 그 CUDA 빌드로 다시 설치한다(로컬 GPU 실행용, docker-compose.gpu.yml).
ARG TORCH_VARIANT=cpu
RUN if [ "$TORCH_VARIANT" != "cpu" ]; then \
        TORCH_VERSION="$(/app/.venv/bin/python -c 'import torch; print(torch.__version__.split("+")[0])')" \
        && /app/.venv/bin/pip install --no-cache-dir --force-reinstall \
            "torch==${TORCH_VERSION}" \
            --index-url "https://download.pytorch.org/whl/${TORCH_VARIANT}" \
            --extra-index-url https://pypi.org/simple; \
    fi

# ── Runtime ──────────────────────────────────────────────
FROM python:3.12-slim AS runtime

RUN groupadd --system appuser \
    && useradd --system --gid appuser --create-home --home-dir /home/appuser appuser

WORKDIR /app

RUN mkdir -p /home/appuser/.cache/huggingface \
    && chown -R appuser:appuser /home/appuser/.cache

COPY --from=builder --chown=root:root --chmod=0555 /app/.venv /app/.venv
COPY --chown=root:root --chmod=0555 src/ ./src/
COPY --chown=root:root --chmod=0555 docker-entrypoint.sh /app/docker-entrypoint.sh

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

USER appuser

EXPOSE ${PORT:-8000}

CMD ["/app/docker-entrypoint.sh"]
