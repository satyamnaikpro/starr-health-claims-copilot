FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY src/ src/
COPY claims_index.json gold_set_20.json ./
COPY policies/ policies/
COPY sandbox/ sandbox/

ENV APP_ENV=production
ENV PORT=3000
ENV DATA_RESIDENCY_REGION=ap-south-1
EXPOSE 3000

CMD ["python", "-m", "src.api.server"]
