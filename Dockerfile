FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONPATH=/app/src PIP_NO_CACHE_DIR=1 DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates poppler-utils \
    fontconfig libfontconfig1 libgraphite2-3 libharfbuzz0b libicu-dev libssl3 \
 && rm -rf /var/lib/apt/lists/*
# Tectonic (LaTeX): pinned release, then compile once so the TeX bundle is cached inside the image.
RUN curl -fsSL -o /tmp/t.tgz https://github.com/tectonic-typesetting/tectonic/releases/download/tectonic%400.15.0/tectonic-0.15.0-x86_64-unknown-linux-musl.tar.gz \
 && tar -xzf /tmp/t.tgz -C /usr/local/bin tectonic && rm /tmp/t.tgz
WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt && playwright install --with-deps chromium
COPY src ./src
COPY config ./config
RUN mkdir -p /tmp/warm && (tectonic -o /tmp/warm /app/src/jobai/data/master_resume.tex; echo "tectonic warmup exit=$?"; ls -la /tmp/warm) || true; rm -rf /tmp/warm
ENV JOBAI_DATA_DIR=/tmp/jobai-data
CMD ["python", "-m", "jobai.cli", "serve"]
