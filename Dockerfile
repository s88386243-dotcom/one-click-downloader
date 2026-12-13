# Lightweight Python 3.11 Linux Base
FROM python:3.11-slim

# Avoid prompts from apt
ENV DEBIAN_FRONTEND=noninteractive
ENV PYTHONUNBUFFERED=1

# Install system dependencies: FFmpeg, curl, nodejs, unzip, and Deno for yt-dlp
RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg curl nodejs unzip && \
    curl -fsSL https://deno.land/install.sh | DENO_INSTALL=/usr/local sh && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/*

# Create non-root user UID 1000 (required by Hugging Face Spaces Docker SDK)
RUN useradd -m -u 1000 user

# Set working directory
WORKDIR /home/user/app

# Copy dependency list and install
COPY --chown=user:user requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application source code with proper ownership
COPY --chown=user:user . .

# Ensure downloads and task states directories exist and are writable
RUN mkdir -p downloads/task_states && chown -R user:user /home/user/app

# Switch to non-root user
USER user
ENV HOME=/home/user \
    PATH="/home/user/.local/bin:$PATH" \
    PORT=5000

EXPOSE 5000

# Start production server with 1 worker + 6 threads (fits 512MB Free Render RAM cleanly)
CMD ["sh", "-c", "gunicorn app:app --workers 1 --threads 6 --timeout 180 --bind 0.0.0.0:${PORT:-5000}"]
