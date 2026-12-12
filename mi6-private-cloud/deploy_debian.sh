#!/system/bin/sh
cd /data/ldroot/assets/env
export ENV_DIR=/data/ldroot/assets/env
export PWD=/data/ldroot/assets/env
mkdir -p /data/local /data/ldroot/rootfs
echo "DEPLOY_START $(date)" > /data/local/tmp/deploy.log
bash cli.sh -p debian deploy >> /data/local/tmp/deploy.log 2>&1
echo "DEPLOY_EXIT=$?" >> /data/local/tmp/deploy.log
echo "DEPLOY_END $(date)" >> /data/local/tmp/deploy.log
