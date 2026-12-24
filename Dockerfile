FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY server.py portal.py kitchen_shifts.py index.html ./
COPY static ./static
COPY config ./config
ENV PORT=8080 TZ=Australia/Brisbane
EXPOSE 8080
CMD ["python", "server.py"]
