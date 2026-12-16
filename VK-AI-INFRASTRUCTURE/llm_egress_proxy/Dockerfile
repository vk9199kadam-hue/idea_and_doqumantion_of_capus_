FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN groupadd --system vkegress \
    && useradd --system --gid vkegress --no-create-home vkegress

COPY server.py ./server.py

RUN chown -R vkegress:vkegress /app

USER vkegress

EXPOSE 8098

CMD ["python", "/app/server.py"]
