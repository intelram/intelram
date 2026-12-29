FROM node:22-slim AS web
WORKDIR /w
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --ignore-scripts
COPY frontend/ ./
RUN npm run build

FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 BOT_DATA_DIR=/data BOT_STATIC=/app/static
WORKDIR /app
COPY backend/requirements.lock ./
RUN pip install --no-cache-dir -r requirements.lock
COPY backend/bot ./bot
COPY --from=web /w/dist ./static
RUN useradd -u 1000 -m bot && mkdir /data && chown bot /data
USER bot
VOLUME /data
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s CMD python -c "import json,time,urllib.request as u;s=json.load(u.urlopen('http://127.0.0.1:8000/api/state',timeout=4));exit(s.get('status')!='awaiting_funding' and time.time()-s.get('ts',0)>120)"
CMD ["python", "-m", "bot", "serve", "--host", "0.0.0.0"]
