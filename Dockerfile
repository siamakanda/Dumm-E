FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --upgrade pip \
    && pip install -r requirements.txt

COPY . .

# Dry-run by default; add --commit (and approve the trunk) to write to the portal.
CMD ["python", "orchestrator.py", "--loop", "--interval", "300"]
