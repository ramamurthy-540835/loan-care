FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py index.html ./
ENV PORT=8080
CMD exec gunicorn --bind :$PORT --workers 1 --threads 4 app:app
