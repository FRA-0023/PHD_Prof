FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN groupadd --system appuser && useradd --system --gid appuser --create-home appuser

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=appuser:appuser . .

RUN mkdir -p /app/staging /app/data && chown -R appuser:appuser /app/staging /app/data

USER appuser

EXPOSE 8000

CMD ["python", "pdf_to_notion.py", "--mode", "web", "--host", "0.0.0.0", "--port", "8000", "--no-ssl", "--no-browser"]
