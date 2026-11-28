# Build from the repository root:  docker build -f eval/Dockerfile -t rahbar-eval:dev .
FROM python:3.12-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp
WORKDIR /app
RUN pip install --no-cache-dir httpx==0.28.1 pyyaml==6.0.2
COPY eval/*.py eval/*.json eval/*.jsonl eval/*.yaml ./eval/
COPY ragops ./ragops
USER 10001:10001
CMD ["python", "eval/job_entry.py"]
