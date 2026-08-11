FROM python:3.12-slim

WORKDIR /app
COPY asya/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY asya/asyabot.py .
COPY data/asya/commands.json /defaults/commands.json
COPY asya/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

ENTRYPOINT ["/entrypoint.sh"]
CMD ["python", "-u", "asyabot.py"]
