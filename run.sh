#!/usr/bin/env bash
# 前台启动机器人
cd "$(dirname "$0")"
exec venv/bin/python3 bot.py
