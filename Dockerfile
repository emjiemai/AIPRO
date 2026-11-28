FROM python:3.11-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 TZ=Asia/Tashkent
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends tzdata && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
# Non-root: AIPRO never needs host-level privileges.
RUN useradd -m -u 1000 aipro && chown -R aipro:aipro /app
USER aipro
# Shell form so $PORT expands (Render assigns it).
CMD uvicorn aipro.app:app --host 0.0.0.0 --port ${PORT:-8000}
