#!/usr/bin/env bash
# 下载并安装本地离线 ASR 模型（sherpa-onnx Paraformer-zh-small int8）
# 用法：bash scripts/fetch_asr_model.sh
set -euo pipefail

HERE="$(cd "$(dirname "$0")/.." && pwd)"
DEST="$HERE/asr_model"
NAME="sherpa-onnx-paraformer-zh-small-2024-03-09"
URL="https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/${NAME}.tar.bz2"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

echo "下载 $URL"
if command -v curl >/dev/null 2>&1; then
  curl -L --fail --retry 3 -o "$TMP/$NAME.tar.bz2" "$URL"
else
  wget -O "$TMP/$NAME.tar.bz2" "$URL"
fi

echo "解压到 $DEST"
tar -xjf "$TMP/$NAME.tar.bz2" -C "$TMP"
mkdir -p "$DEST"
cp "$TMP/$NAME/model.int8.onnx" "$DEST/model.int8.onnx"
cp "$TMP/$NAME/tokens.txt" "$DEST/tokens.txt"

# 与开发机一致的校验和（模型文件约 79MB）
if command -v md5sum >/dev/null 2>&1; then
  (cd "$DEST" && md5sum model.int8.onnx tokens.txt)
  echo "期望：ed162f25742c8480bf453125d8ba49fc  model.int8.onnx"
  echo "期望：cd06b92856de843845c0e4ea71ff6316  tokens.txt"
fi
echo "完成：$DEST/model.int8.onnx, $DEST/tokens.txt"
