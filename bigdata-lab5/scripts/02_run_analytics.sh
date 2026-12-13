#!/bin/bash
# =====================================================================
# 实验五 步骤 2：提交 Spark SQL 多维分析与 K-Means 用户聚类作业
# =====================================================================
set -e
source "$(dirname "$0")/env.sh"

LAB="$HOME/bigdata-lab5"
cd "$LAB"

echo "== 1) 清理旧的 HDFS 分析输出目录 =="
hdfs dfs -rm -r -f /user/lfr/lab5/output/analytics >/dev/null 2>&1 || true

echo "== 2) 提交 Spark SQL + MLlib K-Means 分析作业（输入输出均位于 HDFS） =="
echo "\$ spark-submit --master local[2] --driver-memory 768m code/spark_analytics.py \\"
echo "      hdfs://localhost:9000/user/lfr/lab5/input \\"
echo "      hdfs://localhost:9000/user/lfr/lab5/output/analytics results"
spark-submit --master "local[2]" --driver-memory 768m \
    code/spark_analytics.py \
    hdfs://localhost:9000/user/lfr/lab5/input \
    hdfs://localhost:9000/user/lfr/lab5/output/analytics \
    results 2>&1 | grep -vE "^[0-9]{2}/[0-9]{2}/[0-9]{2} .* (INFO|WARN NativeCodeLoader|WARN Utils)"

echo
echo "== 3) 查看写入 HDFS 的分析结果目录 =="
echo "\$ hdfs dfs -ls /user/lfr/lab5/output/analytics"
hdfs dfs -ls /user/lfr/lab5/output/analytics
