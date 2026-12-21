FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY sync.py .

VOLUME ["/data"]

# Read-only status page (see README). Set STATUS_PORT=0 to turn it off.
EXPOSE 8080

ENTRYPOINT ["python", "-u", "sync.py"]
CMD ["loop"]
