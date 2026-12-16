FROM python:3.14-slim
WORKDIR /app
COPY pyproject.toml ./
COPY bookscout-core ./bookscout-core
RUN pip install --no-cache-dir . && useradd --create-home app
USER app
ENV BOOKSCOUT_API_HOST=0.0.0.0 PYTHONUNBUFFERED=1
CMD ["sh", "-c", "python -c 'import os; from bookscout.postgres_repository import migrate; migrate(os.environ[\"BOOKSCOUT_DATABASE_URL\"])' && exec python -m bookscout.api"]
