FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt
COPY . /app/
ENV PYTHONUNBUFFERED=1 DB_PATH=/app/data/progress.sqlite3
RUN mkdir -p /app/data
VOLUME ["/app/data"]
CMD ["python", "-u", "bot.py"]
