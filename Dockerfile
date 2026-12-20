FROM brainicism/bgutil-ytdlp-pot-provider:2.0.2-deno

USER root

# Install Python, FFmpeg, and basic utilities alongside Deno + bgutil server in /app
RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 \
    python3-venv \
    python3-pip \
    ffmpeg \
    ca-certificates \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Create isolated Python virtual environment
RUN python3 -m venv /opt/venv
ENV PATH="/opt/venv/bin:/usr/bin:${PATH}"
ENV XDG_CACHE_HOME=/tmp/.cache
ENV DENO_DIR=/tmp/.cache/deno
ENV PYTHONUNBUFFERED=1

WORKDIR /srv/omnivision

COPY requirements.txt ./
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt

COPY main.py start.sh ./
RUN chmod +x /srv/omnivision/start.sh \
    && mkdir -p /tmp/omnivision_downloads /tmp/.cache \
    && chmod -R 777 /tmp/omnivision_downloads /tmp/.cache

EXPOSE 8000

ENTRYPOINT ["/srv/omnivision/start.sh"]
