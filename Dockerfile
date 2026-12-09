FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

# don't run as root
RUN useradd --create-home --uid 1000 app

# app code only (.dockerignore keeps .env, data, git history and the brain out of the image)
COPY --chown=app:app . .
RUN mkdir -p /app/data && chown app:app /app/data
USER app

CMD ["python", "-m", "tracker", "run"]
