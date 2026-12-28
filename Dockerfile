FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY pyproject.toml README.md ./
COPY spec_eval ./spec_eval
RUN pip install --no-cache-dir . && mkdir /data && chown 10001:10001 /data
USER 10001:10001
EXPOSE 9108
ENTRYPOINT ["spec-eval"]
CMD ["serve","--host","0.0.0.0","--port","9108","--db","/data/events.sqlite3"]
