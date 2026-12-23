@echo off
title ChaserTTY Bridge - PuTTY Raw 127.0.0.1:2323
cd /d %~dp0
python src\chasertty_bridge.py %*
pause
