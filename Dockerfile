FROM python:3.13-slim
WORKDIR /app
RUN mkdir /data && chown 10001:10001 /data
COPY app.py icon.svg ./
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 DATA_DIR=/data DESK_BIND=0.0.0.0 GITHUB_TOKEN_FILE=/run/secrets/github_token DESK_PASSWORD_FILE=/run/secrets/desk_password
USER 10001:10001
EXPOSE 8789
CMD ["python", "app.py"]
