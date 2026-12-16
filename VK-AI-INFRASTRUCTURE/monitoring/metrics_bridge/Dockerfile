FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN groupadd --system vkbridge \
    && useradd --system --gid vkbridge --no-create-home vkbridge \
    && mkdir -p /var/lib/vk-metrics \
    && chown -R vkbridge:vkbridge /app /var/lib/vk-metrics

COPY server.py /app/server.py
RUN chmod 0644 /app/server.py

USER vkbridge

EXPOSE 9101

CMD ["python", "/app/server.py"]
