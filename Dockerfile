FROM python:3.12-slim
WORKDIR /app
COPY . .
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
RUN pip install --no-cache-dir -r requirements.txt \
    && playwright install --with-deps chromium \
    && mkdir -p /app/data \
    && useradd -r -u 10001 assistant \
    && chown -R assistant:assistant /app/data /ms-playwright
USER assistant
EXPOSE 8080
CMD ["python", "run.py", "--host", "0.0.0.0", "--port", "8080"]
