#!/bin/bash
# =====================================================================
# 实验五 步骤 3：提交 Spark MLlib 推荐算法训练、调优与改进混合推荐作业
# =====================================================================
set -e
source "$(dirname "$0")/env.sh"

LAB="$HOME/bigdata-lab5"
cd "$LAB"

echo "== 1) 清理旧的 HDFS 推荐结果目录 =="
hdfs dfs -rm -r -f /user/lfr/lab5/output/recommender >/dev/null 2>&1 || true

echo "== 2) 提交 Spark MLlib ALS 与改进 Bias-ALS + TF-IDF 混合推荐作业 =="
echo "\$ spark-submit --master local[2] --driver-memory 768m code/spark_recommender.py \\"
echo "      hdfs://localhost:9000/user/lfr/lab5/input \\"
echo "      hdfs://localhost:9000/user/lfr/lab5/output/recommender results"
spark-submit --master "local[2]" --driver-memory 768m \
    code/spark_recommender.py \
    hdfs://localhost:9000/user/lfr/lab5/input \
    hdfs://localhost:9000/user/lfr/lab5/output/recommender \
    results 2>&1 | grep -vE "^[0-9]{2}/[0-9]{2}/[0-9]{2} .* (INFO|WARN NativeCodeLoader|WARN Utils)"

echo
echo "== 3) 查看写入 HDFS 的推荐模型对比表 =="
echo "\$ hdfs dfs -cat /user/lfr/lab5/output/recommender/model_comparison/part-*"
hdfs dfs -cat /user/lfr/lab5/output/recommender/model_comparison/part-*
