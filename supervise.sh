#!/usr/bin/env bash
# 云端守护：确保采集服务存活 + 每 30 分钟刷新一次在线看板
ROOT=/home/user/apps/bilibili-fans-board
cd "$ROOT" || exit 1
mkdir -p logs

while true; do
  # 1) 采集服务健康检查，挂了就拉起
  if ! curl -s -m 8 http://127.0.0.1:8777/api/state > /dev/null; then
    echo "[$(date '+%F %T')] monitor 无响应，重启中" >> logs/supervise.log
    pkill -f "monitor.py --daemon" 2>/dev/null
    sleep 2
    nohup python3 monitor.py --daemon >> logs/monitor.log 2>&1 &
    sleep 8
  fi

  # 2) 刷新在线看板（同一应用同一链接）
  timeout 300 python3 publish.py >> logs/publish.log 2>&1
  echo "[$(date '+%F %T')] publish rc=$?" >> logs/supervise.log

  sleep 1800
done
