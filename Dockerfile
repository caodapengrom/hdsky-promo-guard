FROM python:3.11-slim
WORKDIR /app
COPY hdsky_promo_guard.py /app/hdsky_promo_guard.py
CMD ["python3", "/app/hdsky_promo_guard.py"]
