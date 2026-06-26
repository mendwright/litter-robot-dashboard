FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY collector.py serve.py template.html chart.umd.min.js hls.min.js overrides.json ./

ENV DATA_DIR=/data PORT=8847 COLLECT_INTERVAL_SEC=3600
EXPOSE 8847
CMD ["python", "serve.py"]
