# Image for the Cloud Run jobs: schema migrations (python -m ops.migrate) and the audit signer and archiver
# (python -m common.audit ...). Build from the repository root:
#   docker build -f ops/Dockerfile -t travel-agent/ops:local .
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN groupadd --system --gid 10001 appuser \
    && useradd --system --uid 10001 --gid appuser --create-home appuser

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Every service's migrations, the shared code, and the public keys that verify checkpoints and manifests.
COPY --chown=appuser:appuser common/ ./common/
COPY --chown=appuser:appuser flight_api/ ./flight_api/
COPY --chown=appuser:appuser hotel_api/ ./hotel_api/
COPY --chown=appuser:appuser identity_api/ ./identity_api/
COPY --chown=appuser:appuser ops/ ./ops/
COPY --chown=appuser:appuser security/ ./security/

USER appuser

CMD ["python", "-m", "ops.migrate"]
