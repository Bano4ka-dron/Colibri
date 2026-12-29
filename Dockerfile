FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 8000

# При старте: создаём таблицы (идемпотентно), сеем демо-данные если база пуста,
# затем поднимаем API. Витрина доступна на http://localhost:8000/
CMD ["sh", "-c", "python scripts/create_tables.py && python scripts/seed_data.py --if-empty && uvicorn app.main:app --host 0.0.0.0 --port 8000"]
