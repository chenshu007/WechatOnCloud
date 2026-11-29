FROM python:3.12-slim

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUTF8=1 \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8

RUN apt-get update && apt-get install -y --no-install-recommends \
    sqlcipher \
    ffmpeg \
    gdb \
    gcc \
    g++ \
    python3-dev \
    libsqlcipher-dev \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir \
    pycryptodome \
    zstandard \
    pilk \
    google-genai \
    "mcp>=1.9.0"

WORKDIR /app
