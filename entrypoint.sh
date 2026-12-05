#!/bin/sh
# 面板容器入口：把只读代码铺到可写数据目录，并用环境变量生成 / 同步 panel.conf。
# 改编自 wangixangya/Microsoft-Rewards-Script 的 panel-image/entrypoint.sh。
set -eu

DATA="${PANEL_DATA:-/opt/data}"
APP="${PANEL_APP:-/opt/panel-app}"
CONF="$DATA/panel.conf"

mkdir -p "$DATA"

# 首次启动：把只读代码复制到数据目录（之后升级镜像不会覆盖 panel.conf / *.json / 运行日志）
if [ ! -f "$DATA/server.py" ]; then
    echo "[entrypoint] 初始化数据目录 $DATA"
    cp -a "$APP"/. "$DATA"/
fi

# 代码文件每次启动都从镜像刷新（数据文件不动）
CODE_FILES="server.py index.html stats.py notify.py rewards-center.js rc-export-cookies.js login_assist.py login-driver.js panel.conf.example"
for f in $CODE_FILES; do
    [ -f "$APP/$f" ] && cp -f "$APP/$f" "$DATA/$f"
done
chmod 0755 "$DATA/server.py" 2>/dev/null || true

API_BASE="${API_BASE:-http://127.0.0.1:3010}"
PANEL_PASSWORD="${PANEL_PASSWORD:-admin}"

if [ ! -f "$CONF" ]; then
    if [ -z "${API_TOKEN:-}" ]; then
        echo "[entrypoint] 错误：缺少 API_TOKEN（与脚本容器里设置的同一个控制 API 鉴权 token）" >&2
        exit 1
    fi
    umask 077
    {
        echo "API_BASE=$API_BASE"
        echo "API_TOKEN=$API_TOKEN"
        echo "PANEL_PASSWORD=$PANEL_PASSWORD"
    } > "$CONF"
    echo "[entrypoint] 已生成 $CONF（API_BASE=$API_BASE）"
fi

# key value：把一个配置写进 panel.conf（已有则替换，没有则追加）。
# 用 awk 而不是 sed，避免密码里带 | & \ 之类字符把替换弄坏。
set_kv() {
    _tmp="$CONF.tmp.$$"
    awk -v k="$1" -v v="$2" '
        BEGIN { done = 0 }
        index($0, k "=") == 1 { if (!done) { print k "=" v; done = 1 }; next }
        { print }
        END { if (!done) print k "=" v }
    ' "$CONF" > "$_tmp"
    mv "$_tmp" "$CONF"
}

# 每次启动都用环境变量刷新这几项：这样轮换 token / 改面板密码只需改 compose 的 .env 再 up -d，
# 不必进卷里手改 panel.conf。
[ -n "${API_TOKEN:-}" ] && set_kv API_TOKEN "$API_TOKEN"
[ -n "${API_BASE:-}" ] && set_kv API_BASE "$API_BASE"
[ -n "${PANEL_PASSWORD:-}" ] && set_kv PANEL_PASSWORD "$PANEL_PASSWORD"
chmod 600 "$CONF"

if grep -q "replace-with-your-api-token\|replace-with-generated-token" "$CONF" 2>/dev/null; then
    echo "[entrypoint] 错误：API_TOKEN 还是模板值，请在 .env 里填一个真实的 token" >&2
    exit 1
fi

echo "[entrypoint] 面板 → 控制 API：$API_BASE"

# 账号文件（脚本目录的 .env，与脚本容器共用）。只做提示，不替用户创建：
# 它是 chiihero 自己的文件，内容必须是真实的账号，凭空建一个只会让脚本跑不起来。
ENV_FILE="${SCRIPT_ENV_FILE:-/script/.env}"
if [ -d "$ENV_FILE" ]; then
    echo "[entrypoint] 注意：$ENV_FILE 是个目录 —— 宿主机上的 .env 文件不存在，Docker 挂载时建成了目录。" >&2
    echo "[entrypoint]       面板的增删账号暂不可用；请在宿主机删掉该目录并创建 .env 文件（bash init.sh）。" >&2
elif [ ! -f "$ENV_FILE" ]; then
    echo "[entrypoint] 注意：账号文件 $ENV_FILE 不存在，面板的增删账号暂不可用（看 compose 是否把脚本目录挂到了 /script）。" >&2
else
    echo "[entrypoint] 账号文件：$ENV_FILE（可在网页里增删账号）"
fi

exec python3 "$DATA/server.py"
