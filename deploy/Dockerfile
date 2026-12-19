# Gmail Cleaner, hosted: the public demo (a synthetic mailbox per visitor) and sign-in for allowlisted accounts.
# Build from the repository root (deploy.sh does this):
#   docker build -f deploy/Dockerfile -t gmail-cleaner-hosted:deploy .
# The base image is pinned by digest and every Python dependency by version and hash (deploy/requirements.lock).
FROM python:3.12-slim@sha256:78387bc3881b8273120a12ebe6c1ab22b018ccc2c9adf565ae1ac9b536e184ea
LABEL org.opencontainers.image.source="https://github.com/humorouswarrior/gmail-cleaner" \
      org.opencontainers.image.description="Gmail Cleaner, hosted: public demo plus allowlisted Google sign-in" \
      org.opencontainers.image.licenses="MIT"

RUN apt-get -o Acquire::Retries=5 update \
 && apt-get -o Acquire::Retries=5 upgrade -y --no-install-recommends \
 && rm -rf /var/lib/apt/lists/*

COPY deploy/requirements.lock /tmp/requirements.lock
RUN pip install --no-cache-dir --require-hashes --no-deps --only-binary=:all: -r /tmp/requirements.lock \
 && rm /tmp/requirements.lock \
 && pip uninstall -y -q pip setuptools wheel 2>/dev/null || true

# the app itself, run from source (no build step); static/ is the page
COPY gmail_cleaner /opt/app/gmail_cleaner

# a dedicated non-root user; /data becomes the volume (created here so it starts with this owner)
RUN useradd --uid 10001 --home-dir /data --no-create-home gc \
 && mkdir -p /data && chown 10001:10001 /data && chmod 700 /data \
 && python3 -c "import sys; sys.path.insert(0, '/opt/app'); import gmail_cleaner.hosted, gmail_cleaner.web, cryptography.fernet"
ENV HOME=/data PYTHONPATH=/opt/app PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER 10001:10001
WORKDIR /data
EXPOSE 8770
HEALTHCHECK --interval=60s --timeout=5s CMD python3 -c "import socket; socket.create_connection(('127.0.0.1', 8770), 3)"
CMD ["python3", "-m", "gmail_cleaner.hosted", "--host", "0.0.0.0", "--port", "8770"]
