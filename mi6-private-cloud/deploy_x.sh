#!/system/bin/sh
# 详细追踪版部署启动器（bash -x 抓真实错误，去掉 exec 以保证退出码入日志）
cd /data/ldroot/assets/env || exit 1
export ENV_DIR=/data/ldroot/assets/env
export PWD=/data/ldroot/assets/env
mkdir -p /data/local /data/ldroot/rootfs
echo "DEPLOY_X_START $(date)" > /data/local/tmp/deploy_x.log
bash -x cli.sh -p debian deploy >> /data/local/tmp/deploy_x.log 2>&1
echo "DEPLOY_X_EXIT=$?" >> /data/local/tmp/deploy_x.log
echo "DEPLOY_X_END $(date)" >> /data/local/tmp/deploy_x.log
