FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY bot.py README.md ./
COPY assets ./assets

CMD ["python", "bot.py"]
