# One image for the web app, crawler and downloader (different commands per ECS task definition).
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app/src
WORKDIR /app
COPY requirements.txt requirements-web.txt ./
RUN pip install --no-cache-dir -r requirements-web.txt
COPY src ./src
RUN useradd --uid 10001 --create-home app && mkdir -p /tmp/coursevault && chown app /tmp/coursevault
USER app
EXPOSE 8080
CMD ["uvicorn", "coursevault.web.app:app", "--host", "0.0.0.0", "--port", "8080", "--proxy-headers"]
