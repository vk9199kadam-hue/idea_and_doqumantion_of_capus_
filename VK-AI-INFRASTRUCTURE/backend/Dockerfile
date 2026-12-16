FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

RUN groupadd --system vkapp \
    && useradd --system --gid vkapp --create-home vkapp

COPY requirements.txt .
RUN pip install --default-timeout=120 --retries=5 --upgrade pip \
    && pip install --default-timeout=120 --retries=5 -r requirements.txt

COPY alembic.ini pytest.ini ./
COPY alembic ./alembic
COPY app ./app
COPY tests ./tests
COPY tests_track3a_live ./tests_track3a_live

RUN mkdir -p /var/lib/vk-metrics \
    && chown -R vkapp:vkapp /app /var/lib/vk-metrics \
    && chmod 0755 /var/lib/vk-metrics

USER vkapp

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
