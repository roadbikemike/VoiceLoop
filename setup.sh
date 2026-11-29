#!/bin/sh
# One-time setup: Python environment, packages, and the model files (about 0.5 GB here, plus the
# Whisper model (~1.6 GB, fetched on first run) and the Ollama model (~23 GB)).
set -e
cd "$(dirname "$0")"
[ -d .venv ] || python3 -m venv .venv
.venv/bin/python -m pip install --upgrade pip -q
.venv/bin/python -m pip install -r requirements.txt
command -v brew >/dev/null && { brew list opus >/dev/null 2>&1 || brew install opus; } \
  || echo "Room speakers need libopus: install Homebrew, then: brew install opus"
mkdir -p models/wakeword models/kokoro
get() { [ -s "$2" ] || curl -fL --progress-bar -o "$2" "$1"; }
get https://github.com/livekit/livekit-wakeword/releases/latest/download/hey_jarvis.onnx models/wakeword/hey_jarvis.onnx
get https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.onnx models/kokoro/kokoro-v1.0.onnx
get https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin models/kokoro/voices-v1.0.bin
if command -v ollama >/dev/null; then
  ollama list | grep -q "qwen3.6:35b" || echo "Next: ollama pull qwen3.6:35b   (or set model in config.toml)"
else
  echo "Next: install Ollama (https://ollama.com), then: ollama pull qwen3.6:35b"
fi
[ -f config.toml ] || echo "Optional: cp config.example.toml config.toml and set home_city"
echo "Done. Try: .venv/bin/python -m voiceloop.frontends.chat   (typed)   or   .venv/bin/python wake.py   (voice)"
