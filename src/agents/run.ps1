cd C:\Users\insom\OneDrive\Desktop\vpn-bot
docker-compose -f docker/docker-compose.yml up -d
cd telegram-ai-society
$env:PYTHONPATH = "."
python src/api/main.py