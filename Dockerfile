FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py .

# Non-root user: the service never needs root.
RUN useradd -m -u 10001 ghostpub && chown -R ghostpub:ghostpub /app
USER ghostpub

EXPOSE 8000

# $PORT comes from the environment (default 8000, see .env.example).
CMD ["sh", "-c", "uvicorn app:app --host 0.0.0.0 --port ${PORT:-8000}"]
