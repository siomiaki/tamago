# Northflank などのクラウドで動かすための設定。このPCで動かすときは使わない。
FROM python:3.14-slim
ENV PYTHONUNBUFFERED=1 PYTHONUTF8=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY bot.py game.py narrator.py storage.py game_data.yaml ./
CMD ["python", "bot.py"]
