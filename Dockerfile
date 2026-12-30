FROM debian:trixie-slim
RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 python3-pil python3-smbus2 fonts-dejavu-core mount util-linux \
 && rm -rf /var/lib/apt/lists/*
COPY card_import.py /app/card_import.py
ENV CARD_IMPORT_DEST=/footage PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
VOLUME /var/lib/card-import
# Root is needed to mount the card. docker-compose.yml gives it only the permissions it uses.
ENTRYPOINT ["python3", "/app/card_import.py"]
