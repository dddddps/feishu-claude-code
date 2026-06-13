#!/usr/bin/env bash
# 一键安装：创建虚拟环境并装依赖。
# 用法：bash scripts/install.sh
set -euo pipefail

cd "$(dirname "$0")/.."
ROOT="$(pwd)"

echo "==> 项目目录：$ROOT"

# 1) Python venv
if ! python3 -m venv --help >/dev/null 2>&1; then
  echo "缺少 python3 venv 模块。Debian/Ubuntu 请先：sudo apt-get install -y python3-venv" >&2
  exit 1
fi
echo "==> 创建虚拟环境 venv/"
python3 -m venv venv
venv/bin/pip -q install --upgrade pip
echo "==> 安装依赖"
venv/bin/pip -q install -r requirements.txt

# 2) 配置文件
if [ ! -f config.json ]; then
  cp config.example.json config.json
  echo "==> 已生成 config.json，请填入飞书 app_id / app_secret"
fi

# 3) 检查 Claude Code CLI
if command -v claude >/dev/null 2>&1; then
  echo "==> 检测到 claude CLI：$(command -v claude) ($(claude --version 2>/dev/null || echo '?'))"
else
  echo "!! 未检测到 claude CLI。请先安装并登录 Claude Code：" >&2
  echo "   curl -fsSL https://claude.ai/install.sh | bash   # 然后 claude login（或配置 Vertex/Bedrock/API Key）" >&2
fi

echo
echo "完成。下一步："
echo "  1) 编辑 config.json 填好飞书凭证"
echo "  2) 确保 claude CLI 已可用并完成认证"
echo "  3) 前台运行： ./run.sh    或部署为 systemd 服务（见 README）"
