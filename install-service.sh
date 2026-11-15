#!/bin/bash
set -e

echo '>>> Copying service file to /etc/systemd/system/...'
cp /home/ttd/lvtoj-backend/lvtoj-backend.service /etc/systemd/system/lvtoj-backend.service

echo '>>> Stopping any running manual uvicorn process on port 8000...'
fuser -k 8000/tcp 2>/dev/null || true

echo '>>> Reloading systemd daemon...'
systemctl daemon-reload

echo '>>> Enabling and starting lvtoj-backend.service...'
systemctl enable lvtoj-backend.service
systemctl restart lvtoj-backend.service

echo '>>> Status of lvtoj-backend.service:'
systemctl status lvtoj-backend.service --no-pager
