#!/bin/bash
set -euo pipefail
umask 077
ROOT="$(cd -- "$(dirname -- "$0")" && pwd -P)"
INSTALL="${1:-$HOME/Downloads/VideoAgent-Mac-M1}"
IMAGE="videoagent-mac:07e9286"
PORT=7860
[[ "$(uname -m)" == arm64 ]] || { echo "Bộ khởi chạy dành cho máy Mac Apple Silicon."; exit 1; }
[[ "$(id -u)" != 0 ]] || { echo "Không dùng sudo."; exit 1; }
command -v docker >/dev/null || { echo "Docker chưa sẵn sàng. Mở Docker Desktop."; exit 1; }
docker info >/dev/null 2>&1 || { echo "Hãy mở Docker Desktop và chờ Engine chạy."; exit 1; }
docker image inspect "$IMAGE" >/dev/null 2>&1 || { echo "Không tìm thấy image VideoAgent đã cài. Chạy 01-setup.sh trong bộ cài cũ."; exit 1; }
[[ -d "$INSTALL/workspace" && ! -L "$INSTALL/workspace" ]] || { echo "Không tìm thấy workspace: $INSTALL/workspace"; exit 1; }
WORK="$(cd -- "$INSTALL/workspace" && pwd -P)"
[[ -f "$ROOT/studio/server.py" ]] || { echo "Thiếu tệp studio/server.py, hãy giải nén đầy đủ."; exit 1; }
if docker container inspect videoagent-studio-m1 >/dev/null 2>&1; then
  echo "Studio đã được tạo. Kiểm tra Docker Desktop hoặc dùng lệnh docker stop videoagent-studio-m1 nếu muốn khởi động lại."
  open "http://localhost:$PORT"
  exit 0
fi
if /usr/sbin/lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
  echo "Cổng $PORT đang được dùng. Hãy dừng ứng dụng đang dùng cổng nếu đó là ứng dụng bạn biết."
  exit 1
fi
# No docker.sock, no admin rights, no home-directory mount. Only loopback HTTP.
# Network is required for the localhost browser and explicitly confirmed OpenRouter requests.
echo "Đang mở VideoAgent Studio. Giữ Terminal này khi sử dụng. Dừng bằng Ctrl+C."
echo "Địa chỉ: http://localhost:$PORT"
(
  for _ in $(seq 1 30); do
    if curl --max-time 1 -fsS "http://localhost:$PORT/" >/dev/null 2>&1; then
      open "http://localhost:$PORT"
      exit 0
    fi
    sleep 1
  done
) &
docker run --rm --name videoagent-studio-m1 \
  -p "127.0.0.1:$PORT:$PORT" \
  --cap-drop ALL --security-opt no-new-privileges --pids-limit 256 \
  --memory 3g --cpus 2 --read-only --tmpfs /tmp:rw,nosuid,nodev,size=512m \
  --mount "type=bind,source=$ROOT/studio,target=/studio,readonly" \
  --mount "type=bind,source=$WORK,target=/work" \
  --entrypoint /opt/venv/bin/python \
  "$IMAGE" /studio/server.py
