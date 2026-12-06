FROM python:3.10-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PORT=8000
WORKDIR /app

COPY backend/requirements-lock.txt backend/requirements-lock.txt
RUN python -m pip install --no-cache-dir -r backend/requirements-lock.txt \
    && python -m pip check \
    && useradd --system --no-create-home --uid 10001 app

COPY backend/app/ backend/app/
COPY backend/serve.py backend/serve.py
COPY frontend/index.html frontend/index.html

USER 10001
EXPOSE 8000
CMD ["python", "backend/serve.py"]
