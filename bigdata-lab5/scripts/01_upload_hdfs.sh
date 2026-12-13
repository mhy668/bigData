#!/bin/bash
# =====================================================================
# 实验五 步骤 1：检查 HDFS 状态并将 MovieLens 数据集上传至 HDFS
# =====================================================================
set -e
source "$(dirname "$0")/env.sh"

LAB="$HOME/bigdata-lab5"
cd "$LAB"

echo "== 1) 检查并启动 HDFS 伪分布式集群 =="
jps | grep -q NameNode || start-dfs.sh
hdfs dfsadmin -safemode wait
echo "$ jps"
jps | grep -E "NameNode|DataNode|SecondaryNameNode"

echo
echo "== 2) 本地数据集规模预览 =="
echo "$ wc -l data/movies.csv data/ratings.csv data/tags.csv"
wc -l data/movies.csv data/ratings.csv data/tags.csv
echo "$ head -n 4 data/movies.csv"
head -n 4 data/movies.csv
echo "$ head -n 4 data/ratings.csv"
head -n 4 data/ratings.csv

echo
echo "== 3) 创建 HDFS 实验目录并上传数据集 =="
hdfs dfs -mkdir -p /user/lfr/lab5/input /user/lfr/lab5/output
hdfs dfs -put -f data/movies.csv data/ratings.csv data/tags.csv /user/lfr/lab5/input/

echo "$ hdfs dfs -ls -h /user/lfr/lab5/input"
hdfs dfs -ls -h /user/lfr/lab5/input
echo "数据集已成功上传至 HDFS：hdfs://localhost:9000/user/lfr/lab5/input"
