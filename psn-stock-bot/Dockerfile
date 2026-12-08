# ModelScope Docker Studio: the app must listen on 0.0.0.0:7860.
# No Docker socket, no GPU; about 120 MB of RAM in use (free CPU tier is fine).
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PORT=7860

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY psnbot ./psnbot
COPY targets.json .

# Unprivileged user. State goes to ModelScope's persistent /mnt/workspace
# when it is writable, else to /app/data (lost on restart, which only means
# one repeat alert for anything already in stock).
RUN useradd -m -u 1000 user && mkdir -p /app/data && chown -R user /app/data
USER user

EXPOSE 7860
HEALTHCHECK --interval=60s --timeout=5s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/health' % __import__('os').environ.get('PORT','7860'), timeout=4)" || exit 1

CMD ["python", "-m", "psnbot.main"]
