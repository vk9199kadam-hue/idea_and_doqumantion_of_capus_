FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

RUN groupadd --system vkmock \
    && useradd --system --gid vkmock --create-home vkmock

COPY requirements.txt .
RUN pip install --no-cache-dir --default-timeout=60 --retries=5 -r requirements.txt

COPY app.py .
RUN chown -R vkmock:vkmock /app

USER vkmock

EXPOSE 8001

CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8001"]
