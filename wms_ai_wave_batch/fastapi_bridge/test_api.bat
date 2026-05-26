@echo off
setlocal
set BASE_URL=http://127.0.0.1:8000
curl %BASE_URL%/health

