FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1
RUN useradd --system --uid 10001 --no-create-home mail2tg
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py .
USER mail2tg
EXPOSE 8025
CMD ["python", "app.py"]
