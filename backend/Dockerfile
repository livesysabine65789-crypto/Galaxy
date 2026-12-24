FROM python:3.13-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY autopilot ./autopilot
RUN useradd --uid 10001 app && mkdir /data && chown app /data
USER app
ENV AUTOPILOT_DB_PATH=/data/autopilot.db HOST=0.0.0.0 PYTHONUNBUFFERED=1
EXPOSE 8080
CMD ["python", "-m", "autopilot", "serve"]
