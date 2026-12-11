# DocWallet backend com OCR local (Tesseract por+eng) para foto de documento.
# Sem este binário o OCR falha de forma graciosa (dw_local_ocr devolve ""),
# mas a promessa "manda a foto que eu leio" só se cumpre com ele instalado.
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    OMP_THREAD_LIMIT=1

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      tesseract-ocr \
      tesseract-ocr-por \
      tesseract-ocr-eng \
 && rm -rf /var/lib/apt/lists/* \
 && tesseract --list-langs

WORKDIR /app
COPY requirements.txt ./
RUN pip install -r requirements.txt
COPY . ./

# Render injeta PORT; /data/uploads é o disco persistente (ver render.yaml).
CMD ["sh", "-c", "exec gunicorn app:app --bind 0.0.0.0:${PORT:-5000} --workers 2 --timeout 120 --log-level info"]
