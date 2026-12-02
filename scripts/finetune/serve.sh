#!/usr/bin/env bash
# Serve the fine-tuned keyword-wording model (Qwen3-8B 4-bit + LoRA adapter) on http://127.0.0.1:8090/v1 with Apple MLX.
# The Tailor server uses it when started with --wordings-url http://127.0.0.1:8090/v1 (and falls back to Ollama's
# qwen3:8b whenever this is not running). It holds about 5GB of memory while it runs; Ctrl+C stops it.
#   bash scripts/finetune/serve.sh [adapter folder name, default wordings_best]
set -euo pipefail
FT="${TAILOR_DATA:-$HOME/project_tailor_data}/finetune"
ADAPTER="${1:-wordings_best}"
cd "$FT"
exec venv/bin/python -m mlx_lm server --model models/Qwen3-8B-4bit --adapter-path "adapters/$ADAPTER" \
  --host 127.0.0.1 --port 8090 --chat-template-args '{"enable_thinking": false}'
