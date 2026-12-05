FROM python:3.12-alpine

RUN set -eux; \
    apk add --no-cache --no-progress tzdata ca-certificates curl docker-cli; \
    cp /usr/share/zoneinfo/Asia/Shanghai /etc/localtime; \
    echo "Asia/Shanghai" > /etc/timezone; \
    mkdir -p /opt/data /script

# 代码放 /opt/panel-app，运行期持久化数据放 /opt/data
COPY panel/ /opt/panel-app/
COPY entrypoint.sh /usr/local/bin/panel-entrypoint.sh
RUN chmod 0755 /usr/local/bin/panel-entrypoint.sh

ENV PANEL_PORT=5310 \
    TZ=Asia/Shanghai \
    PYTHONUNBUFFERED=1 \
    PYTHONIOENCODING=utf-8 \
    PANEL_DATA=/opt/data

VOLUME ["/opt/data"]
EXPOSE 5310

# 使用 shell 形式以便运行时展开 ${PANEL_PORT}
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD curl -fsS "http://127.0.0.1:${PANEL_PORT:-5310}/" -o /dev/null || exit 1

ENTRYPOINT ["/usr/local/bin/panel-entrypoint.sh"]