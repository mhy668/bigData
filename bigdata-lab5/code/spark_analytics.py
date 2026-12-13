# -*- coding: utf-8 -*-
"""实验五（模块一）：基于 Hadoop HDFS 与 Spark SQL / MLlib 的电影多维数据分析与用户聚类。

功能概览：
1. 从 HDFS 读取 MovieLens 数据集（movies.csv / ratings.csv / tags.csv）；
2. 利用 Spark SQL 完成 6 大维度统计分析：
   - 全局核心指标与评分矩阵稀疏度
   - 评分星级（0.5~5.0）分布统计
   - 电影题材（Genre）热度、平均分与高分率分析
   - 时间维度分析（历年评分趋势、发行年代分布、24 小时活跃集中度、星期分布）
   - 贝叶斯加权评分（IMDB Weighted Rating）高分电影榜与普通均分对比
   - 热门标签统计与电影检索目录构建
3. 利用 Spark MLlib（VectorAssembler + StandardScaler + KMeans）对全部用户进行行为画像聚类；
4. 将分析结果写回 HDFS (/user/lfr/lab5/output/analytics/) 并汇总导出 JSON/文本供可视化大屏使用。

用法：
  spark-submit --master local[2] --driver-memory 768m code/spark_analytics.py \
      hdfs://localhost:9000/user/lfr/lab5/input \
      hdfs://localhost:9000/user/lfr/lab5/output/analytics \
      results
"""
import json
import math
import os
import sys
import time

from pyspark.ml import Pipeline
from pyspark.ml.clustering import KMeans
from pyspark.ml.evaluation import ClusteringEvaluator
from pyspark.ml.feature import StandardScaler, VectorAssembler
from pyspark.sql import SparkSession, functions as F


GENRE_ZH = {
    "Drama": "剧情",
    "Comedy": "喜剧",
    "Action": "动作",
    "Thriller": "惊悚",
    "Adventure": "冒险",
    "Romance": "爱情",
    "Sci-Fi": "科幻",
    "Crime": "犯罪",
    "Fantasy": "奇幻",
    "Children": "儿童",
    "Mystery": "悬疑",
    "Horror": "恐怖",
    "Animation": "动画",
    "War": "战争",
    "IMAX": "IMAX",
    "Musical": "音乐",
    "Western": "西部",
    "Documentary": "纪录片",
    "Film-Noir": "黑色电影",
}


def main():
    if len(sys.argv) < 4:
        print("Usage: spark_analytics.py <hdfs_input_dir> <hdfs_output_dir> <local_results_dir>")
        sys.exit(2)

    hdfs_in = sys.argv[1].rstrip("/")
    hdfs_out = sys.argv[2].rstrip("/")
    local_dir = sys.argv[3]
    os.makedirs(local_dir, exist_ok=True)

    t0 = time.time()
    spark = (
        SparkSession.builder
        .appName("Lab5-MovieLens-SparkSQL-Analytics")
        .config("spark.sql.shuffle.partitions", "8")
        .config("spark.sql.session.timeZone", "Asia/Shanghai")
        .getOrCreate()
    )
    spark.sparkContext.setLogLevel("WARN")

    print(">>> [1/6] 从 HDFS 读取 MovieLens 数据集 ...")
    movies_raw = (
        spark.read.option("header", "true")
        .option("quote", "\"")
        .option("escape", "\"")
        .csv(f"{hdfs_in}/movies.csv")
        .select(
            F.col("movieId").cast("int").alias("movieId"),
            F.col("title").alias("title"),
            F.col("genres").alias("genres"),
        )
        .withColumn(
            "year",
            F.when(
                F.regexp_extract(F.col("title"), r"\((\d{4})\)\s*$", 1) != "",
                F.regexp_extract(F.col("title"), r"\((\d{4})\)\s*$", 1).cast("int"),
            ).otherwise(F.lit(None).cast("int")),
        )
        .cache()
    )

    ratings_raw = (
        spark.read.option("header", "true")
        .csv(f"{hdfs_in}/ratings.csv")
        .select(
            F.col("userId").cast("int").alias("userId"),
            F.col("movieId").cast("int").alias("movieId"),
            F.col("rating").cast("double").alias("rating"),
            F.col("timestamp").cast("long").alias("timestamp"),
        )
        .withColumn("dt", F.from_unixtime(F.col("timestamp")))
        .withColumn("rating_year", F.year(F.col("dt")))
        .withColumn("rating_hour", F.hour(F.col("dt")))
        .withColumn("rating_dow", F.dayofweek(F.col("dt")))
        .cache()
    )

    tags_raw = (
        spark.read.option("header", "true")
        .option("quote", "\"")
        .option("escape", "\"")
        .csv(f"{hdfs_in}/tags.csv")
        .select(
            F.col("userId").cast("int").alias("userId"),
            F.col("movieId").cast("int").alias("movieId"),
            F.lower(F.trim(F.col("tag"))).alias("tag"),
            F.col("timestamp").cast("long").alias("timestamp"),
        )
        .filter(F.col("tag").isNotNull() & (F.col("tag") != ""))
        .cache()
    )

    # 1. 全局核心指标
    ov = ratings_raw.agg(
        F.count("*").alias("total_ratings"),
        F.countDistinct("userId").alias("total_users"),
        F.countDistinct("movieId").alias("rated_movies"),
        F.avg("rating").alias("avg_rating"),
        F.stddev("rating").alias("std_rating"),
        F.min("dt").alias("min_dt"),
        F.max("dt").alias("max_dt"),
    ).collect()[0]

    total_movies = movies_raw.count()
    total_tags = tags_raw.count()
    total_ratings = int(ov["total_ratings"])
    total_users = int(ov["total_users"])
    rated_movies = int(ov["rated_movies"])
    global_avg = float(ov["avg_rating"])
    global_std = float(ov["std_rating"])
    sparsity = 1.0 - (total_ratings / float(total_users * total_movies))

    overview = {
        "total_ratings": total_ratings,
        "total_movies": int(total_movies),
        "rated_movies": rated_movies,
        "total_users": total_users,
        "total_tags": int(total_tags),
        "avg_rating": round(global_avg, 4),
        "std_rating": round(global_std, 4),
        "sparsity_pct": round(sparsity * 100.0, 2),
        "min_date": str(ov["min_dt"])[:10],
        "max_date": str(ov["max_dt"])[:10],
    }
    print(
        f">>> 概览: {total_ratings} 条评分 | {total_movies} 部电影 ({rated_movies} 部有评分) | "
        f"{total_users} 名用户 | {total_tags} 条标签 | 均分={global_avg:.4f} | 稀疏度={overview['sparsity_pct']}%"
    )

    # 2. 评分星级分布
    print(">>> [2/6] 计算评分星级分布与题材多维统计 ...")
    rating_dist_df = (
        ratings_raw.groupBy("rating")
        .agg(F.count("*").alias("count"))
        .withColumn("ratio_pct", F.round(F.col("count") * 100.0 / F.lit(total_ratings), 2))
        .orderBy("rating")
    )
    rating_dist_df.coalesce(1).write.mode("overwrite").option("header", "true").csv(f"{hdfs_out}/rating_dist")
    rating_dist = [
        {"rating": float(r["rating"]), "count": int(r["count"]), "ratio_pct": float(r["ratio_pct"])}
        for r in rating_dist_df.collect()
    ]

    # 3. 电影题材（Genre）分析
    movie_genres = (
        movies_raw.select("movieId", F.explode(F.split(F.col("genres"), r"\|")).alias("genre"))
        .filter((F.col("genre") != "") & (F.col("genre") != "(no genres listed)"))
        .cache()
    )
    genre_movie_cnt = movie_genres.groupBy("genre").agg(F.countDistinct("movieId").alias("movie_count"))
    genre_rating_agg = (
        ratings_raw.select("movieId", "rating")
        .join(movie_genres, on="movieId", how="inner")
        .groupBy("genre")
        .agg(
            F.count("*").alias("rating_count"),
            F.round(F.avg("rating"), 4).alias("avg_rating"),
            F.round(F.avg(F.when(F.col("rating") >= 4.0, 1.0).otherwise(0.0)) * 100.0, 2).alias("high_ratio_pct"),
        )
    )
    genre_stats_df = (
        genre_movie_cnt.join(genre_rating_agg, on="genre", how="inner")
        .orderBy(F.desc("rating_count"))
    )
    genre_stats_df.coalesce(1).write.mode("overwrite").option("header", "true").csv(f"{hdfs_out}/genre_stats")
    genre_stats = [
        {
            "genre": r["genre"],
            "genre_zh": GENRE_ZH.get(r["genre"], r["genre"]),
            "movie_count": int(r["movie_count"]),
            "rating_count": int(r["rating_count"]),
            "avg_rating": float(r["avg_rating"]),
            "high_ratio_pct": float(r["high_ratio_pct"]),
        }
        for r in genre_stats_df.collect()
    ]

    # 4. 时间维度分析（24 小时高峰、星期分布、年度评分趋势、电影发行年代）
    print(">>> [3/6] 计算时间维度分析（24 小时高峰、年度评分与发行趋势） ...")
    hourly_df = (
        ratings_raw.groupBy("rating_hour")
        .agg(
            F.count("*").alias("rating_count"),
            F.round(F.avg("rating"), 4).alias("avg_rating"),
            F.countDistinct("userId").alias("active_users"),
        )
        .orderBy("rating_hour")
    )
    hourly_df.coalesce(1).write.mode("overwrite").option("header", "true").csv(f"{hdfs_out}/hourly_stats")
    hourly_stats = [
        {
            "hour": int(r["rating_hour"]),
            "label": f"{int(r['rating_hour']):02d}:00",
            "rating_count": int(r["rating_count"]),
            "avg_rating": float(r["avg_rating"]),
            "active_users": int(r["active_users"]),
        }
        for r in hourly_df.collect()
    ]

    dow_names = {1: "周日", 2: "周一", 3: "周二", 4: "周三", 5: "周四", 6: "周五", 7: "周六"}
    dow_order = [2, 3, 4, 5, 6, 7, 1]
    dow_rows = {
        int(r["rating_dow"]): (int(r["rating_count"]), float(r["avg_rating"]))
        for r in ratings_raw.groupBy("rating_dow")
        .agg(F.count("*").alias("rating_count"), F.round(F.avg("rating"), 4).alias("avg_rating"))
        .collect()
    }
    weekday_stats = [
        {
            "dow": d,
            "label": dow_names[d],
            "rating_count": dow_rows.get(d, (0, 0.0))[0],
            "avg_rating": dow_rows.get(d, (0, 0.0))[1],
        }
        for d in dow_order
    ]

    yearly_ratings_df = (
        ratings_raw.groupBy("rating_year")
        .agg(
            F.count("*").alias("rating_count"),
            F.countDistinct("userId").alias("active_users"),
            F.round(F.avg("rating"), 4).alias("avg_rating"),
        )
        .orderBy("rating_year")
    )
    yearly_ratings_df.coalesce(1).write.mode("overwrite").option("header", "true").csv(f"{hdfs_out}/yearly_ratings")
    yearly_ratings = [
        {
            "year": int(r["rating_year"]),
            "rating_count": int(r["rating_count"]),
            "active_users": int(r["active_users"]),
            "avg_rating": float(r["avg_rating"]),
        }
        for r in yearly_ratings_df.collect()
    ]

    movie_year_stats = [
        {"year": int(r["year"]), "movie_count": int(r["movie_count"])}
        for r in movies_raw.filter((F.col("year") >= 1950) & (F.col("year") <= 2018))
        .groupBy("year")
        .agg(F.count("*").alias("movie_count"))
        .orderBy("year")
        .collect()
    ]

    # 5. 贝叶斯加权评分排行榜 + 热门标签 + 交互检索目录
    print(">>> [4/6] 计算贝叶斯加权评分（IMDB Weighted Rating）与电影榜单 ...")
    movie_agg = (
        ratings_raw.groupBy("movieId")
        .agg(
            F.count("*").alias("rating_count"),
            F.avg("rating").alias("avg_rating"),
            F.coalesce(F.stddev("rating"), F.lit(0.0)).alias("std_rating"),
            F.avg(F.when(F.col("rating") >= 4.0, 1.0).otherwise(0.0)).alias("pos_ratio"),
        )
        .cache()
    )
    p90 = movie_agg.approxQuantile("rating_count", [0.90], 0.001)[0]
    bayesian_m = float(max(25.0, round(p90)))
    overview["bayesian_m"] = int(bayesian_m)
    overview["bayesian_c"] = round(global_avg, 4)

    movie_tags_df = (
        tags_raw.groupBy("movieId", "tag")
        .agg(F.count("*").alias("cnt"))
        .orderBy(F.col("movieId"), F.desc("cnt"))
        .groupBy("movieId")
        .agg(F.slice(F.collect_list("tag"), 1, 5).alias("top_tags"))
    )

    movie_full = (
        movies_raw.join(movie_agg, on="movieId", how="inner")
        .join(movie_tags_df, on="movieId", how="left")
        .withColumn(
            "weighted_rating",
            (F.col("rating_count") / (F.col("rating_count") + F.lit(bayesian_m))) * F.col("avg_rating")
            + (F.lit(bayesian_m) / (F.col("rating_count") + F.lit(bayesian_m))) * F.lit(global_avg),
        )
        .cache()
    )

    def row_to_movie(r):
        return {
            "movieId": int(r["movieId"]),
            "title": r["title"],
            "year": int(r["year"]) if r["year"] is not None else None,
            "genres": r["genres"].split("|") if r["genres"] and r["genres"] != "(no genres listed)" else [],
            "rating_count": int(r["rating_count"]),
            "avg_rating": round(float(r["avg_rating"]), 4),
            "weighted_rating": round(float(r["weighted_rating"]), 4),
            "std_rating": round(float(r["std_rating"]), 4),
            "pos_ratio_pct": round(float(r["pos_ratio"]) * 100.0, 1),
            "tags": list(r["top_tags"]) if r["top_tags"] else [],
        }

    top_weighted_df = movie_full.orderBy(F.desc("weighted_rating"), F.desc("rating_count")).limit(50)
    top_weighted_df.select(
        "movieId", "title", "year", "genres", "rating_count",
        F.round("avg_rating", 4).alias("avg_rating"),
        F.round("weighted_rating", 4).alias("weighted_rating"),
    ).coalesce(1).write.mode("overwrite").option("header", "true").csv(f"{hdfs_out}/top_weighted_movies")

    top_weighted = [row_to_movie(r) for r in top_weighted_df.collect()]
    top_popular = [
        row_to_movie(r)
        for r in movie_full.orderBy(F.desc("rating_count"), F.desc("weighted_rating")).limit(50).collect()
    ]
    naive_top5 = [
        row_to_movie(r)
        for r in movie_full.orderBy(F.desc("avg_rating"), F.asc("rating_count")).limit(5).collect()
    ]
    # 导出评分数最多的前 1500 部电影用于前端多维筛选与气泡图
    movie_catalog = [
        row_to_movie(r)
        for r in movie_full.orderBy(F.desc("rating_count"), F.desc("weighted_rating")).limit(1500).collect()
    ]

    top_tags = [
        {"tag": r["tag"], "count": int(r["cnt"])}
        for r in tags_raw.groupBy("tag").agg(F.count("*").alias("cnt")).orderBy(F.desc("cnt")).limit(30).collect()
    ]

    # 6. Spark MLlib K-Means 用户行为画像聚类
    print(">>> [5/6] 执行 Spark MLlib K-Means 用户行为画像聚类 (k=4) ...")
    user_genre_div = (
        ratings_raw.select("userId", "movieId")
        .join(movie_genres, on="movieId", how="inner")
        .groupBy("userId")
        .agg(F.countDistinct("genre").alias("genre_diversity"))
    )
    user_features_df = (
        ratings_raw.groupBy("userId")
        .agg(
            F.count("*").alias("rating_count"),
            F.avg("rating").alias("avg_rating"),
            F.coalesce(F.stddev("rating"), F.lit(0.0)).alias("rating_std"),
        )
        .join(user_genre_div, on="userId", how="left")
        .fillna({"genre_diversity": 1})
        .withColumn("log_count", F.log1p(F.col("rating_count")))
        .cache()
    )

    assembler = VectorAssembler(
        inputCols=["log_count", "avg_rating", "rating_std", "genre_diversity"],
        outputCol="raw_features",
    )
    scaler = StandardScaler(
        inputCol="raw_features",
        outputCol="features",
        withMean=True,
        withStd=True,
    )
    kmeans = KMeans(k=4, seed=42, maxIter=30, featuresCol="features", predictionCol="cluster")
    pipeline = Pipeline(stages=[assembler, scaler, kmeans])
    km_model = pipeline.fit(user_features_df)
    clustered_df = km_model.transform(user_features_df).cache()

    evaluator = ClusteringEvaluator(featuresCol="features", predictionCol="cluster", metricName="silhouette")
    silhouette = float(evaluator.evaluate(clustered_df))

    cluster_agg_rows = (
        clustered_df.groupBy("cluster")
        .agg(
            F.count("*").alias("user_count"),
            F.avg("rating_count").alias("mean_count"),
            F.avg("avg_rating").alias("mean_rating"),
            F.avg("rating_std").alias("mean_std"),
            F.avg("genre_diversity").alias("mean_genres"),
        )
        .collect()
    )

    # 按群体特征确定性地映射中文画像名称
    sorted_by_cnt = sorted(cluster_agg_rows, key=lambda r: float(r["mean_count"]), reverse=True)
    # 评分数最高 -> 核心资深影迷；第二高 -> 活跃多元影迷
    # 剩余两类按评分均值区分：均分高 -> 温和大众观众；均分低 -> 严苛理性观众
    tail_sorted = sorted(sorted_by_cnt[2:], key=lambda r: float(r["mean_rating"]), reverse=True)
    ordered_clusters = [sorted_by_cnt[0], sorted_by_cnt[1], tail_sorted[0], tail_sorted[1]]

    role_meta = [
        ("核心资深影迷", "观影量极大、题材涉猎全面，是社区评分与长尾内容的核心贡献者", "#6366f1"),
        ("活跃多元影迷", "评分频率高、覆盖绝大多数主流与小众题材，打分客观且辨识度强", "#06b6d4"),
        ("温和大众观众", "观影量适中、偏好热门高分佳作，整体打分较为宽松友好", "#10b981"),
        ("轻度严苛观众", "观影量较少或打分标准严格、评分波动大，对合口味影片尤为敏感", "#f59e0b"),
    ]

    old_to_new = {}
    cluster_profiles = []
    # 计算各指标最大值用于雷达图归一化
    max_cnt = max(float(r["mean_count"]) for r in ordered_clusters)
    max_std = max(float(r["mean_std"]) for r in ordered_clusters)
    max_gen = max(float(r["mean_genres"]) for r in ordered_clusters)

    for new_id, (row, (name, desc, color)) in enumerate(zip(ordered_clusters, role_meta)):
        old_id = int(row["cluster"])
        old_to_new[old_id] = new_id
        uc = int(row["user_count"])
        mc = float(row["mean_count"])
        mr = float(row["mean_rating"])
        ms = float(row["mean_std"])
        mg = float(row["mean_genres"])
        cluster_profiles.append({
            "cluster_id": new_id,
            "name": name,
            "desc": desc,
            "color": color,
            "user_count": uc,
            "share_pct": round(uc * 100.0 / total_users, 2),
            "mean_rating_count": round(mc, 1),
            "mean_avg_rating": round(mr, 3),
            "mean_rating_std": round(ms, 3),
            "mean_genre_diversity": round(mg, 2),
            "radar": [
                round(math.log1p(mc) / math.log1p(max_cnt) * 100.0, 1),
                round((mr / 5.0) * 100.0, 1),
                round((ms / max_std) * 100.0, 1) if max_std > 0 else 0.0,
                round((mg / max_gen) * 100.0, 1) if max_gen > 0 else 0.0,
            ],
        })

    # 写出聚类结果至 HDFS
    mapping_expr = F.create_map([F.lit(x) for kv in old_to_new.items() for x in kv])
    clustered_export = clustered_df.select(
        "userId",
        "rating_count",
        F.round("avg_rating", 4).alias("avg_rating"),
        F.round("rating_std", 4).alias("rating_std"),
        "genre_diversity",
        mapping_expr[F.col("cluster")].alias("cluster_id"),
    )
    clustered_export.coalesce(1).write.mode("overwrite").option("header", "true").csv(f"{hdfs_out}/user_clusters")

    user_points = [
        {
            "userId": int(r["userId"]),
            "rating_count": int(r["rating_count"]),
            "avg_rating": float(r["avg_rating"]),
            "rating_std": float(r["rating_std"]),
            "genre_diversity": int(r["genre_diversity"]),
            "cluster_id": int(r["cluster_id"]),
        }
        for r in clustered_export.orderBy("userId").collect()
    ]

    elapsed = round(time.time() - t0, 2)
    print(f">>> [6/6] Spark SQL 与 K-Means 聚类全部完成，轮廓系数={silhouette:.4f}，耗时 {elapsed}s")

    peak_hour = max(hourly_stats, key=lambda x: x["rating_count"])
    summary = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "elapsed_sec": elapsed,
        "overview": overview,
        "peak_hour": peak_hour,
        "rating_dist": rating_dist,
        "genre_stats": genre_stats,
        "hourly_stats": hourly_stats,
        "weekday_stats": weekday_stats,
        "yearly_ratings": yearly_ratings,
        "movie_year_stats": movie_year_stats,
        "top_weighted_movies": top_weighted,
        "top_popular_movies": top_popular,
        "naive_top5_movies": naive_top5,
        "top_tags": top_tags,
        "movie_catalog": movie_catalog,
        "user_clustering": {
            "k": 4,
            "silhouette_score": round(silhouette, 4),
            "profiles": cluster_profiles,
            "users": user_points,
        },
    }

    json_path = os.path.join(local_dir, "analytics_summary.json")
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)

    # 输出简洁可读的汇总文本报告
    txt_path = os.path.join(local_dir, "analytics_report.txt")
    lines = [
        "================ 实验五 Spark SQL 多维统计与 K-Means 用户画像结果 ================",
        f"总评分数: {overview['total_ratings']} | 电影总数: {overview['total_movies']} (已评分 {overview['rated_movies']})",
        f"用户总数: {overview['total_users']} | 标签总数: {overview['total_tags']} | 矩阵稀疏度: {overview['sparsity_pct']}%",
        f"全局评分均值: {overview['avg_rating']} (标准差 {overview['std_rating']}) | 时间跨度: {overview['min_date']} ~ {overview['max_date']}",
        f"24小时评分高峰: {peak_hour['label']} ({peak_hour['rating_count']} 条评分, {peak_hour['active_users']} 名活跃用户)",
        f"贝叶斯加权参数: m={overview['bayesian_m']} (90%分位阈值), C={overview['bayesian_c']}",
        "",
        "--- Top 10 贝叶斯加权高分电影 ---",
    ]
    for idx, m in enumerate(top_weighted[:10], 1):
        lines.append(
            f"{idx:2d}. {m['title']:<48s} | WR={m['weighted_rating']:.4f} | 均分={m['avg_rating']:.4f} | 评分数={m['rating_count']}"
        )
    lines.append("")
    lines.append("--- Top 8 热门电影题材 ---")
    for g in genre_stats[:8]:
        lines.append(
            f"  {g['genre']:<12s} ({g['genre_zh']:<4s}) | 电影={g['movie_count']:4d} | 评分={g['rating_count']:5d} | 均分={g['avg_rating']:.4f} | 好评率={g['high_ratio_pct']}%"
        )
    lines.append("")
    lines.append(f"--- Spark MLlib K-Means 用户聚类画像 (k=4, 轮廓系数={silhouette:.4f}) ---")
    for p in cluster_profiles:
        lines.append(
            f"  簇{p['cluster_id']} {p['name']} | 人数={p['user_count']:3d} ({p['share_pct']:5.2f}%) | "
            f"均评分次数={p['mean_rating_count']:6.1f} | 均打分={p['mean_avg_rating']:.3f} | "
            f"均标准差={p['mean_rating_std']:.3f} | 均题材数={p['mean_genre_diversity']:.2f}"
        )
    lines.append(f"\n分析结果已写入 HDFS: {hdfs_out} 与本地: {json_path}")

    report_text = "\n".join(lines)
    with open(txt_path, "w", encoding="utf-8") as f:
        f.write(report_text + "\n")
    print(report_text)

    spark.stop()


if __name__ == "__main__":
    main()
