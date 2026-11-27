FROM python:3.14-slim

# Install FFmpeg for voice support and espeak for TTS
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    espeak \
    && rm -rf /var/lib/apt/lists/*

# Install uv
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

# Pre-compile bytecode for faster startup, copy instead of hardlink
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy

WORKDIR /app

# Copy dependency files first for layer caching
COPY pyproject.toml .python-version uv.lock ./

# Install dependencies (frozen ensures reproducible builds)
RUN uv sync --no-dev --frozen

# Copy application code
COPY hypebot3000.py music.py test_audio.py ./

# Run the bot
CMD [".venv/bin/python", "hypebot3000.py"]
