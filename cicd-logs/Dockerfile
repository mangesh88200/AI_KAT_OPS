# Dockerfile (for api)
FROM python:3.10-slim

ENV PYTHONUNBUFFERED=1

WORKDIR /app

# Install Debian packages needed to build some Python wheels (psycopg2, cryptography, etc.)
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      build-essential \
      gcc \
      libpq-dev \
      git \
      ca-certificates \
      curl \
 && rm -rf /var/lib/apt/lists/*

# copy requirements and install (create requirements.txt as shown below)
COPY requirements.txt /app/requirements.txt
RUN pip install --upgrade pip \
 && pip install --no-cache-dir -r /app/requirements.txt

# copy source
COPY . /app

# Use Gunicorn + Uvicorn workers for production
CMD ["gunicorn", "-k", "uvicorn.workers.UvicornWorker", "--bind", "0.0.0.0:5000", "main:app", "--workers", "4"]