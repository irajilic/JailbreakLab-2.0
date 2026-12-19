# Python 3.12, the version the lock file is made for
FROM python:3.12-slim

# Same uv version as CI
COPY --from=ghcr.io/astral-sh/uv:0.14.0 /uv /usr/local/bin/uv

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# Copy only the lock file first (to leverage Docker cache)
COPY requirements.lock .

# Same packages as CI. The lock pins the CUDA 13 packages torch gets from
# PyPI; take the CUDA 12.8 build of the same torch instead (RTX 50 cards need
# 12.8+, and it works with older drivers than CUDA 13). It also runs on CPU.
# The Guardrails validator is a normal package, so the build needs no API key.
RUN grep -vE '^(nvidia-|cuda-|triton)' requirements.lock > /tmp/requirements.lock \
    && uv pip install --system --no-cache -r /tmp/requirements.lock --torch-backend cu128 \
    && rm /tmp/requirements.lock

# NLTK data used by the attacks and defenses
RUN python -m nltk.downloader -d /usr/share/nltk_data \
    stopwords \
    wordnet \
    punkt \
    punkt_tab \
    averaged_perceptron_tagger \
    averaged_perceptron_tagger_eng \
    omw-1.4

# Run as a normal user, not root
RUN useradd --create-home --uid 1000 app \
    && mkdir -p /home/app/.cache/huggingface \
    && chown -R app:app /app /home/app

ENV NLTK_DATA=/usr/share/nltk_data \
    PYTHONPATH=/app \
    HF_HOME=/home/app/.cache/huggingface

# Copy the rest of the backend code (.dockerignore keeps .env out of the image)
COPY --chown=app:app . .

USER app

EXPOSE 8000

# 0.0.0.0 inside the container; docker-compose.yml publishes it on 127.0.0.1 only
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
