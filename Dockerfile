FROM python:3.12-slim

# Install FFmpeg for voice support and espeak for TTS
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    espeak \
    && rm -rf /var/lib/apt/lists/*

# Install uv
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

WORKDIR /app

# Copy dependency files first for layer caching
COPY pyproject.toml .python-version uv.lock ./

# Install dependencies (frozen ensures reproducible builds)
RUN uv sync --no-dev --frozen

# Copy application code
COPY hypebot3000.py ./

# Copy .env file into container
COPY .env ./

# Run the bot
CMD ["uv", "run", "python", "hypebot3000.py"]
