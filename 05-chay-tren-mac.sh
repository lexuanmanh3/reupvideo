#!/bin/bash
# VideoAgent Studio chạy trực tiếp trên macOS (không Docker): VideoToolbox, Whisper.cpp (GPU Metal),
# OpenCV/MediaPipe. Lần đầu cài ffmpeg, whisper-cpp, python@3.12 bằng Homebrew và tải model (~600 MB).
set -euo pipefail
umask 077
ROOT="$(cd -- "$(dirname -- "$0")" && pwd -P)"
INSTALL="${1:-$HOME/Downloads/VideoAgent-Mac-M1}"
PORT=7860
WHISPER_MODEL="${WHISPER_MODEL:-large-v3-turbo-q5_0}"   # có thể đổi: base, small, medium, large-v3-turbo
MODELS="$ROOT/models"
VENV="$ROOT/.venv"

[[ "$(uname -s)" == Darwin && "$(uname -m)" == arm64 ]] || { echo "Script này dành cho Mac Apple Silicon (M1/M2/M3/M4)."; exit 1; }
[[ "$(id -u)" != 0 ]] || { echo "Không chạy bằng sudo."; exit 1; }
[[ -f "$ROOT/studio/server.py" ]] || { echo "Thiếu studio/server.py, hãy giải nén đầy đủ."; exit 1; }

BREW=""
for b in /opt/homebrew/bin/brew "$(command -v brew 2>/dev/null || true)"; do [[ -x "$b" ]] && { BREW="$b"; break; }; done
if [[ -z "$BREW" ]]; then
  echo "Chưa có Homebrew. Cài theo hướng dẫn tại https://brew.sh (cần mật khẩu máy Mac), rồi chạy lại script này."
  exit 1
fi
eval "$("$BREW" shellenv)"

for f in ffmpeg whisper-cpp python@3.12; do
  if ! brew list --formula "$f" >/dev/null 2>&1; then
    echo "Đang cài $f bằng Homebrew..."
    brew install "$f"
  fi
done
command -v whisper-cli >/dev/null || { echo "Không tìm thấy whisper-cli sau khi cài whisper-cpp."; exit 1; }

PY="$(brew --prefix python@3.12)/bin/python3.12"
STAMP="$VENV/.cai-dat-v1"
if [[ ! -f "$STAMP" ]]; then
  echo "Đang tạo môi trường Python (một lần)..."
  "$PY" -m venv "$VENV"
  "$VENV/bin/pip" install -q --upgrade pip
  "$VENV/bin/pip" install -q "openai>=1.40" numpy opencv-python-headless pillow
  "$VENV/bin/pip" install -q mediapipe || echo "MediaPipe không cài được, sẽ dùng OpenCV để bám mặt."
  touch "$STAMP"
fi

# Muse web: muse2api (MIT) ở đúng một phiên bản đã đọc code, môi trường Python riêng. Lỗi ở đây không chặn Studio.
MUSE_REPO="https://github.com/czg86389-hub/muse2api"
MUSE_COMMIT="82576f3c967d7fac06b0d92c693d6d31ea508748"
MUSE_VENV="$ROOT/.venv-muse"
install_muse() {
  [[ -f "$MUSE_VENV/.cai-dat-$MUSE_COMMIT" ]] && return 0
  echo "Đang cài phần Muse web (một lần)..."
  mkdir -p "$ROOT/muse2api" &&
  git -C "$ROOT/muse2api" init -q &&
  git -C "$ROOT/muse2api" fetch -q --depth 1 "$MUSE_REPO" "$MUSE_COMMIT" &&
  git -C "$ROOT/muse2api" checkout -q -f "$MUSE_COMMIT" &&
  "$PY" -m venv "$MUSE_VENV" &&
  "$MUSE_VENV/bin/pip" install -q --upgrade pip &&
  "$MUSE_VENV/bin/pip" install -q -r "$ROOT/muse2api/requirements.txt" &&
  touch "$MUSE_VENV/.cai-dat-$MUSE_COMMIT"
}
install_muse || echo "Chưa cài được phần Muse web; các phần khác vẫn dùng bình thường. Chạy lại script khi có mạng."
[[ -d "/Applications/Google Chrome.app" || -d "$HOME/Applications/Google Chrome.app" ]] \
  || echo "Chưa có Google Chrome: cần cài tại google.com/chrome nếu muốn dùng Muse web."

mkdir -p "$MODELS"
download() { # url đích
  [[ -s "$2" ]] && return 0
  echo "Đang tải $(basename "$2")..."
  curl -fL --retry 3 -C - -o "$2.part" "$1" && mv "$2.part" "$2"
}
if ! ls "$MODELS"/ggml-*.bin >/dev/null 2>&1; then
  download "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-$WHISPER_MODEL.bin" "$MODELS/ggml-$WHISPER_MODEL.bin" \
    || echo "Chưa tải được model Whisper; phụ đề trên máy sẽ tắt. Chạy lại script khi có mạng."
fi
download "https://huggingface.co/ggml-org/whisper-vad/resolve/main/ggml-silero-v5.1.2.bin" "$MODELS/ggml-silero-v5.1.2.bin" \
  || echo "Chưa tải được model VAD; Whisper vẫn chạy nhưng dễ bịa chữ ở đoạn nhạc/im lặng."
download "https://storage.googleapis.com/mediapipe-models/face_detector/blaze_face_short_range/float16/latest/blaze_face_short_range.tflite" \
  "$MODELS/blaze_face_short_range.tflite" || echo "Chưa tải được model MediaPipe; sẽ dùng OpenCV."

if [[ -d "$INSTALL/workspace" && ! -L "$INSTALL/workspace" ]]; then
  WORK="$(cd -- "$INSTALL/workspace" && pwd -P)"
else
  WORK="$ROOT/workspace"; mkdir -p "$WORK"
  echo "Không thấy workspace của bộ cài cũ, dùng $WORK"
fi

if command -v docker >/dev/null && docker container inspect videoagent-studio-m1 >/dev/null 2>&1; then
  echo "Bản Docker đang chạy. Dừng nó trước: docker stop videoagent-studio-m1"; exit 1
fi
if /usr/sbin/lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
  echo "Cổng $PORT đang được dùng. Hãy dừng ứng dụng đang dùng cổng rồi chạy lại."; exit 1
fi

CORES="$(sysctl -n hw.perflevel0.physicalcpu 2>/dev/null || sysctl -n hw.physicalcpu)"
export STUDIO_WORKSPACE="$WORK" STUDIO_PORT="$PORT" STUDIO_BIND=127.0.0.1 STUDIO_MODELS="$MODELS" \
       STUDIO_THREADS="$CORES" STUDIO_TMP="${TMPDIR:-/tmp}"
echo "Đang mở VideoAgent Studio (chạy trực tiếp trên Mac). Giữ Terminal này khi sử dụng. Dừng bằng Ctrl+C."
echo "Địa chỉ: http://localhost:$PORT"
(
  for _ in $(seq 1 30); do
    if curl --max-time 1 -fsS "http://localhost:$PORT/" >/dev/null 2>&1; then open "http://localhost:$PORT"; exit 0; fi
    sleep 1
  done
) &
exec "$VENV/bin/python" "$ROOT/studio/server.py"
