#!/usr/bin/env bash
# 无 Docker 时的本地启动方式：依赖装在项目内 .pylibs，不污染系统 Python。
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -d .pylibs ]; then
  echo ">> 首次运行：安装依赖到 ./.pylibs"
  python3 -m pip --version >/dev/null 2>&1 || {
    curl -sS https://bootstrap.pypa.io/get-pip.py -o /tmp/get-pip.py
    python3 -I /tmp/get-pip.py --target=.pylibs
  }
  PYTHONPATH=.pylibs python3 -m pip install --target=.pylibs -r requirements.txt
fi

export INSPECTION_DB="${INSPECTION_DB:-$PWD/inspection.db}"
export PYTHONPATH="$PWD/.pylibs${PYTHONPATH:+:$PYTHONPATH}"
echo ">> 打开 http://127.0.0.1:8000 （数据库：$INSPECTION_DB）"
exec python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000
