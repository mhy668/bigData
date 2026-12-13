# -*- coding: utf-8 -*-
"""实验五（模块二）：基于 Spark MLlib 的电影推荐系统算法实现与优化改进。

核心算法与改进方案：
1. Baseline 1（物品均分基线）：以训练集电影历史均分（冷启动回退全局均值 μ）作为预测评分；
2. Baseline 2（标准 Spark MLlib ALS）：默认低正则化显式反馈交替最小二乘（rank=10, regParam=0.01）；
3. 优化改进 1（超参数网格搜索调优 Tuned ALS）：在 70%/15%/15% 严格划分的验证集上系统搜索
   rank ∈ {8, 16, 32} × regParam ∈ {0.01, 0.05, 0.10, 0.20}，解决过拟合问题；
4. 优化改进 2（偏置残差矩阵分解 + TF-IDF 内容融合重排，Bias-ALS + Content Hybrid）：
   - 评分预测阶段：先计算带阻尼正则化的全局均值 μ、物品偏置 b_i 与用户偏置 b_u，再利用
     Spark MLlib ALS 对残差 e_ui = r_ui - (μ + b_u + b_i) 建模，最终预测
     r_hat_ui = clip(μ + b_u + b_i + p_u^T q_i, 0.5, 5.0)，显著降低 RMSE/MAE 并实现
     接近 100% 的冷启动覆盖；
   - Top-N 排序阶段：在 Spark MLlib 中基于电影题材与社区标签构建 CountVectorizer + IDF +
     L2 Normalizer 内容特征向量，融合 Bias-ALS 预测分、用户-电影 TF-IDF 余弦相似度与贝叶斯
     加权评分（IMDB WR）进行混合重排，消除原始 ALS 的冷门噪声放大问题，显著提升 Precision@10、
     Recall@10、NDCG@10 与 HitRate@10。
5. 全量训练与模型导出：使用最优改进配置在全量数据上训练线上推荐模型，将评估指标、Top-N 推荐结果
   写回 HDFS (/user/lfr/lab5/output/recommender/)，并导出轻量 JSON 供交互式 Web 推荐引擎实时调用。

用法：
  spark-submit --master local[2] --driver-memory 768m code/spark_recommender.py \
      hdfs://localhost:9000/user/lfr/lab5/input \
      hdfs://localhost:9000/user/lfr/lab5/output/recommender \
      results
"""
import json
import math
import os
import sys
import time
from collections import defaultdict

import numpy as np
from pyspark.ml import Pipeline
from pyspark.ml.evaluation import RegressionEvaluator
from pyspark.ml.feature import CountVectorizer, IDF, Normalizer
from pyspark.ml.recommendation import ALS
from pyspark.sql import SparkSession, functions as F


ALPHA_ITEM = 10.0  # 物品偏置阻尼正则化系数
ALPHA_USER = 5.0   # 用户偏置阻尼正则化系数
MIN_CANDIDATE_RATINGS = 5  # 混合重排候选池最低评分数阈值（抑制极少评分噪声）


def compute_bias_tables(train_df):
    """在训练集上计算全局均值 μ、带阻尼物品偏置 b_i 与用户偏置 b_u。"""
    mu = float(train_df.agg(F.avg("rating")).collect()[0][0])

    item_bias_df = (
        train_df.groupBy("movieId")
        .agg(
            F.count("*").alias("cnt_i"),
            F.sum(F.col("rating") - F.lit(mu)).alias("sum_dev_i"),
        )
        .withColumn("b_i", F.col("sum_dev_i") / (F.col("cnt_i") + F.lit(ALPHA_ITEM)))
        .select("movieId", "b_i", "cnt_i")
        .cache()
    )

    user_bias_df = (
        train_df.join(item_bias_df.select("movieId", "b_i"), on="movieId", how="left")
        .fillna({"b_i": 0.0})
        .groupBy("userId")
        .agg(
            F.count("*").alias("cnt_u"),
            F.sum(F.col("rating") - F.lit(mu) - F.col("b_i")).alias("sum_dev_u"),
        )
        .withColumn("b_u", F.col("sum_dev_u") / (F.col("cnt_u") + F.lit(ALPHA_USER)))
        .select("userId", "b_u", "cnt_u")
        .cache()
    )

    return mu, item_bias_df, user_bias_df


def eval_regression(pred_df, pred_col="prediction", label_col="rating"):
    """计算 RMSE、MAE 及非空评估样本数。"""
    valid = pred_df.filter(F.col(pred_col).isNotNull() & ~F.isnan(F.col(pred_col)))
    n = valid.count()
    if n == 0:
        return {"rmse": None, "mae": None, "evaluated": 0}
    rmse = RegressionEvaluator(
        metricName="rmse", labelCol=label_col, predictionCol=pred_col
    ).evaluate(valid)
    mae = RegressionEvaluator(
        metricName="mae", labelCol=label_col, predictionCol=pred_col
    ).evaluate(valid)
    return {"rmse": round(float(rmse), 4), "mae": round(float(mae), 4), "evaluated": int(n)}


def fit_als(df, rank, reg_param, max_iter=10, rating_col="rating", seed=42):
    als = ALS(
        rank=rank,
        maxIter=max_iter,
        regParam=reg_param,
        userCol="userId",
        itemCol="movieId",
        ratingCol=rating_col,
        coldStartStrategy="drop",
        nonnegative=False,
        numUserBlocks=4,
        numItemBlocks=4,
        seed=seed,
    )
    return als.fit(df)


def extract_factors(als_model):
    """提取 ALS 用户与物品隐因子字典 {id: np.ndarray}。"""
    u_rows = als_model.userFactors.select("id", "features").collect()
    i_rows = als_model.itemFactors.select("id", "features").collect()
    u_map = {int(r["id"]): np.asarray(r["features"], dtype=np.float32) for r in u_rows}
    i_map = {int(r["id"]): np.asarray(r["features"], dtype=np.float32) for r in i_rows}
    return u_map, i_map


def build_tfidf_content_vectors(movies_df, tags_df):
    """使用 Spark MLlib CountVectorizer + IDF + L2 Normalizer 构建电影题材与标签内容向量。"""
    # 聚合每部电影的社区标签（每部电影取出现次数最多的前 8 个标签，过滤低频噪声）
    top_tag_vocab = (
        tags_df.groupBy("tag")
        .agg(F.count("*").alias("cnt"))
        .filter(F.col("cnt") >= 3)
        .select("tag")
    )
    movie_tags = (
        tags_df.join(top_tag_vocab, on="tag", how="inner")
        .groupBy("movieId")
        .agg(F.collect_set(F.concat(F.lit("tag:"), F.col("tag"))).alias("tag_tokens"))
    )

    # 题材 token 重复 2 次赋予更高内容权重，结合社区标签构建内容文档
    doc_df = (
        movies_df.select("movieId", "genres")
        .join(movie_tags, on="movieId", how="left")
        .withColumn(
            "genre_arr",
            F.when(
                F.col("genres").isNotNull() & (F.col("genres") != "(no genres listed)"),
                F.split(F.col("genres"), r"\|"),
            ).otherwise(F.array()),
        )
        .withColumn(
            "genre_tokens",
            F.transform(F.col("genre_arr"), lambda g: F.concat(F.lit("genre:"), g)),
        )
        .withColumn(
            "tokens",
            F.concat(
                F.col("genre_tokens"),
                F.col("genre_tokens"),
                F.coalesce(F.col("tag_tokens"), F.array()),
            ),
        )
        .select("movieId", "tokens")
    )

    cv = CountVectorizer(inputCol="tokens", outputCol="tf", vocabSize=250, minDF=2.0)
    idf = IDF(inputCol="tf", outputCol="tfidf")
    norm = Normalizer(inputCol="tfidf", outputCol="norm_vec", p=2.0)
    pipe = Pipeline(stages=[cv, idf, norm])
    model = pipe.fit(doc_df)
    vec_df = model.transform(doc_df).select("movieId", "norm_vec")

    vocab = list(model.stages[0].vocabulary)
    vocab_size = len(vocab)
    # 提取稀疏字典 {movieId: [(idx, val), ...]} 供高效计算与轻量导出
    sparse_map = {}
    for r in vec_df.collect():
        mid = int(r["movieId"])
        sv = r["norm_vec"]
        pairs = [(int(idx), float(val)) for idx, val in zip(sv.indices, sv.values) if val != 0.0]
        sparse_map[mid] = pairs

    return vocab, vocab_size, sparse_map


def evaluate_topn(
    test_pos_by_user,
    train_seen_by_user,
    user_pref_vecs,
    item_tfidf_mat,
    item_ids,
    item_id_to_idx,
    item_wr_arr,
    item_cnt_arr,
    def_u,
    def_i,
    tuned_u,
    tuned_i,
    bias_u_fac,
    bias_i_fac,
    mu,
    u_bias_map,
    i_bias_map,
    k=10,
):
    """在测试集高分正样本（rating >= 4.0，且用户至少有 3 部测试正样本）上对比 4 种排序策略的 Top-10 指标。"""
    n_items = len(item_ids)
    # 预构建对齐矩阵 (n_items, rank) 以便向量化快速评估
    def build_aligned_item_mat(i_map):
        rank = len(next(iter(i_map.values())))
        mat = np.zeros((n_items, rank), dtype=np.float32)
        mask = np.zeros(n_items, dtype=bool)
        for idx, mid in enumerate(item_ids):
            vec = i_map.get(mid)
            if vec is not None:
                mat[idx] = vec
                mask[idx] = True
        return mat, mask

    def_mat, def_mask = build_aligned_item_mat(def_i)
    tuned_mat, tuned_mask = build_aligned_item_mat(tuned_i)
    bias_mat, bias_mask = build_aligned_item_mat(bias_i_fac)
    b_i_arr = np.array([i_bias_map.get(mid, 0.0) for mid in item_ids], dtype=np.float32)
    pop_mask = item_cnt_arr >= MIN_CANDIDATE_RATINGS

    # 归一化流行度辅助项（对数压缩，抑制极端 1-2 次高分噪声）
    log_pop = np.log1p(item_cnt_arr).astype(np.float32)
    log_pop_norm = log_pop / float(np.max(log_pop)) if np.max(log_pop) > 0 else log_pop

    strategies = ["default_als", "tuned_als", "bias_als", "hybrid_bias_tfidf"]
    metrics_acc = {
        s: {"prec": [], "rec": [], "ndcg": [], "hit": [], "rec_items": set(), "pop_sum": 0.0, "cnt": 0}
        for s in strategies
    }

    eligible_users = [u for u, pos in test_pos_by_user.items() if len(pos) >= 3]
    idcg_table = [0.0]
    for r in range(1, k + 1):
        idcg_table.append(idcg_table[-1] + 1.0 / math.log2(r + 1))

    for u in eligible_users:
        pos_set = test_pos_by_user[u]
        seen = train_seen_by_user.get(u, set())
        seen_idx = [item_id_to_idx[m] for m in seen if m in item_id_to_idx]

        # 1. Default ALS
        if u in def_u:
            scores = def_mat @ def_u[u]
            scores[~def_mask] = -1e9
            if seen_idx:
                scores[seen_idx] = -1e9
            top_idx = np.argpartition(scores, -k)[-k:]
            top_idx = top_idx[np.argsort(scores[top_idx])[::-1]]
            _record_topn(metrics_acc["default_als"], top_idx, item_ids, item_cnt_arr, pos_set, idcg_table, k)

        # 2. Tuned ALS
        if u in tuned_u:
            scores = tuned_mat @ tuned_u[u]
            scores[~tuned_mask] = -1e9
            if seen_idx:
                scores[seen_idx] = -1e9
            top_idx = np.argpartition(scores, -k)[-k:]
            top_idx = top_idx[np.argsort(scores[top_idx])[::-1]]
            _record_topn(metrics_acc["tuned_als"], top_idx, item_ids, item_cnt_arr, pos_set, idcg_table, k)

        # 3. Bias-ALS (纯偏置残差模型 + 最低评分数过滤)
        bu = u_bias_map.get(u, 0.0)
        res_pred = (bias_mat @ bias_u_fac[u]) if u in bias_u_fac else np.zeros(n_items, dtype=np.float32)
        bias_pred = np.clip(mu + bu + b_i_arr + res_pred, 0.5, 5.0)

        scores_b = bias_pred.copy()
        scores_b[~(bias_mask & pop_mask)] = -1e9
        if seen_idx:
            scores_b[seen_idx] = -1e9
        top_idx = np.argpartition(scores_b, -k)[-k:]
        top_idx = top_idx[np.argsort(scores_b[top_idx])[::-1]]
        _record_topn(metrics_acc["bias_als"], top_idx, item_ids, item_cnt_arr, pos_set, idcg_table, k)

        # 4. Improved Hybrid: Bias-ALS + TF-IDF Content Similarity + Bayesian WR & Confidence
        u_vec = user_pref_vecs.get(u)
        if u_vec is not None:
            content_sim = item_tfidf_mat @ u_vec  # in [0, 1]
        else:
            content_sim = np.zeros(n_items, dtype=np.float32)

        hybrid_score = (
            0.50 * bias_pred
            + 0.20 * (5.0 * content_sim)
            + 0.15 * item_wr_arr
            + 0.15 * (5.0 * log_pop_norm)
        )
        hybrid_score[~pop_mask] = -1e9
        if seen_idx:
            hybrid_score[seen_idx] = -1e9
        top_idx = np.argpartition(hybrid_score, -k)[-k:]
        top_idx = top_idx[np.argsort(hybrid_score[top_idx])[::-1]]
        _record_topn(metrics_acc["hybrid_bias_tfidf"], top_idx, item_ids, item_cnt_arr, pos_set, idcg_table, k)

    results = {}
    for s, acc in metrics_acc.items():
        n_u = len(acc["prec"])
        results[s] = {
            "evaluated_users": n_u,
            "precision_at_10": round(float(np.mean(acc["prec"])) * 100.0, 2) if n_u else 0.0,
            "recall_at_10": round(float(np.mean(acc["rec"])) * 100.0, 2) if n_u else 0.0,
            "ndcg_at_10": round(float(np.mean(acc["ndcg"])) * 100.0, 2) if n_u else 0.0,
            "hit_rate_at_10": round(float(np.mean(acc["hit"])) * 100.0, 2) if n_u else 0.0,
            "catalog_coverage": len(acc["rec_items"]),
            "avg_rec_popularity": round(acc["pop_sum"] / acc["cnt"], 1) if acc["cnt"] else 0.0,
        }
    return results


def _record_topn(acc, top_idx, item_ids, item_cnt_arr, pos_set, idcg_table, k):
    hits = 0
    dcg = 0.0
    for rank_i, idx in enumerate(top_idx, 1):
        mid = item_ids[int(idx)]
        acc["rec_items"].add(mid)
        acc["pop_sum"] += float(item_cnt_arr[int(idx)])
        acc["cnt"] += 1
        if mid in pos_set:
            hits += 1
            dcg += 1.0 / math.log2(rank_i + 1)
    ideal = min(len(pos_set), k)
    acc["prec"].append(hits / float(k))
    acc["rec"].append(hits / float(len(pos_set)))
    acc["ndcg"].append(dcg / idcg_table[ideal] if ideal > 0 else 0.0)
    acc["hit"].append(1.0 if hits > 0 else 0.0)


def main():
    if len(sys.argv) < 4:
        print("Usage: spark_recommender.py <hdfs_input_dir> <hdfs_output_dir> <local_results_dir>")
        sys.exit(2)

    hdfs_in = sys.argv[1].rstrip("/")
    hdfs_out = sys.argv[2].rstrip("/")
    local_dir = sys.argv[3]
    os.makedirs(local_dir, exist_ok=True)

    t0 = time.time()
    spark = (
        SparkSession.builder
        .appName("Lab5-MovieLens-SparkMLlib-Recommender")
        .config("spark.sql.shuffle.partitions", "8")
        .getOrCreate()
    )
    spark.sparkContext.setLogLevel("WARN")
    spark.sparkContext.setCheckpointDir("/tmp/spark_lab5_ckpt")

    print(">>> [1/7] 从 HDFS 加载评分、电影与标签数据集 ...")
    movies_df = (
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

    ratings_df = (
        spark.read.option("header", "true")
        .csv(f"{hdfs_in}/ratings.csv")
        .select(
            F.col("userId").cast("int").alias("userId"),
            F.col("movieId").cast("int").alias("movieId"),
            F.col("rating").cast("double").alias("rating"),
            F.col("timestamp").cast("long").alias("timestamp"),
        )
        .cache()
    )

    tags_df = (
        spark.read.option("header", "true")
        .option("quote", "\"")
        .option("escape", "\"")
        .csv(f"{hdfs_in}/tags.csv")
        .select(
            F.col("movieId").cast("int").alias("movieId"),
            F.lower(F.trim(F.col("tag"))).alias("tag"),
        )
        .filter(F.col("tag").isNotNull() & (F.col("tag") != ""))
        .cache()
    )

    # 70% 训练集 / 15% 验证集 / 15% 独立测试集（固定随机种子 42）
    train_df, val_df, test_df = ratings_df.randomSplit([0.70, 0.15, 0.15], seed=42)
    train_df = train_df.cache()
    val_df = val_df.cache()
    test_df = test_df.cache()
    train_val_df = train_df.union(val_df).cache()

    n_train = train_df.count()
    n_val = val_df.count()
    n_test = test_df.count()
    print(f">>> 数据划分完成: 训练集={n_train} | 验证集={n_val} | 测试集={n_test}")

    # 2. 超参数网格搜索（验证集选优）
    print(">>> [2/7] 执行 Spark MLlib ALS 超参数网格搜索 (rank × regParam) ...")
    ranks = [8, 16, 32]
    regs = [0.01, 0.05, 0.10, 0.20]
    grid_results = []
    best_cfg = None

    for rank in ranks:
        for reg in regs:
            t_s = time.time()
            m = fit_als(train_df, rank=rank, reg_param=reg, max_iter=10)
            ev = eval_regression(m.transform(val_df))
            dt = round(time.time() - t_s, 2)
            rec = {
                "rank": rank,
                "regParam": reg,
                "val_rmse": ev["rmse"],
                "val_mae": ev["mae"],
                "train_sec": dt,
            }
            grid_results.append(rec)
            print(f"    ALS(rank={rank:2d}, reg={reg:.2f}) -> val RMSE={ev['rmse']:.4f}, MAE={ev['mae']:.4f} ({dt}s)")
            if best_cfg is None or ev["rmse"] < best_cfg["val_rmse"]:
                best_cfg = rec

    best_rank = best_cfg["rank"]
    best_reg = best_cfg["regParam"]
    print(f">>> 网格搜索最优超参数: rank={best_rank}, regParam={best_reg} (验证集 RMSE={best_cfg['val_rmse']:.4f})")

    # 验证集上同时为 Bias-ALS 选取最佳残差正则化系数
    print(">>> [3/7] 在验证集上调优偏置残差 ALS（Bias-ALS）残差正则化参数 ...")
    mu_tr, bi_tr, bu_tr = compute_bias_tables(train_df)
    train_res_df = (
        train_df.join(bi_tr.select("movieId", "b_i"), on="movieId", how="left")
        .join(bu_tr.select("userId", "b_u"), on="userId", how="left")
        .fillna({"b_i": 0.0, "b_u": 0.0})
        .withColumn("residual", F.col("rating") - (F.lit(mu_tr) + F.col("b_u") + F.col("b_i")))
        .cache()
    )
    best_bias_reg = 0.15
    best_bias_val_rmse = 999.0
    for r_reg in [0.08, 0.15, 0.25]:
        bm = fit_als(train_res_df, rank=best_rank, reg_param=r_reg, max_iter=10, rating_col="residual")
        val_pred = (
            bm.transform(val_df)
            .join(bi_tr.select("movieId", "b_i"), on="movieId", how="left")
            .join(bu_tr.select("userId", "b_u"), on="userId", how="left")
            .fillna({"b_i": 0.0, "b_u": 0.0})
            .withColumn(
                "pred_clip",
                F.least(F.lit(5.0), F.greatest(F.lit(0.5), F.lit(mu_tr) + F.col("b_u") + F.col("b_i") + F.col("prediction"))),
            )
        )
        ev = eval_regression(val_pred, pred_col="pred_clip")
        print(f"    Bias-ALS(rank={best_rank}, res_reg={r_reg:.2f}) -> val RMSE={ev['rmse']:.4f}, MAE={ev['mae']:.4f}")
        if ev["rmse"] < best_bias_val_rmse:
            best_bias_val_rmse = ev["rmse"]
            best_bias_reg = r_reg

    # 4. 在 85% (train+val) 上重训 4 个模型，并在严格一致的 15% 独立测试集上做评分预测对比
    print(">>> [4/7] 在 85% 训练数据上训练各模型，并在独立测试集上开展量化对比 ...")
    mu_tv, bi_tv, bu_tv = compute_bias_tables(train_val_df)
    item_mean_tv = train_val_df.groupBy("movieId").agg(F.avg("rating").alias("item_mean"))

    # Model 2: Default ALS (rank=10, regParam=0.01)
    def_als_model = fit_als(train_val_df, rank=10, reg_param=0.01, max_iter=12)
    def_test_pred = def_als_model.transform(test_df).withColumnRenamed("prediction", "pred_default").cache()

    # Model 3: Tuned ALS (best_rank, best_reg)
    tuned_als_model = fit_als(train_val_df, rank=best_rank, reg_param=best_reg, max_iter=12)
    tuned_test_pred = tuned_als_model.transform(test_df).withColumnRenamed("prediction", "pred_tuned").cache()

    # Model 4: Bias-Corrected Residual ALS (Bias-ALS)
    tv_res_df = (
        train_val_df.join(bi_tv.select("movieId", "b_i"), on="movieId", how="left")
        .join(bu_tv.select("userId", "b_u"), on="userId", how="left")
        .fillna({"b_i": 0.0, "b_u": 0.0})
        .withColumn("residual", F.col("rating") - (F.lit(mu_tv) + F.col("b_u") + F.col("b_i")))
        .cache()
    )
    bias_als_model = fit_als(tv_res_df, rank=best_rank, reg_param=best_bias_reg, max_iter=12, rating_col="residual")
    bias_raw_test = bias_als_model.transform(test_df).withColumnRenamed("prediction", "pred_res")

    # 在完全相同的公共测试子集上公平评估 4 种模型的 RMSE 与 MAE
    common_keys = def_test_pred.select("userId", "movieId", "rating", "pred_default")
    joined_eval = (
        common_keys
        .join(tuned_test_pred.select("userId", "movieId", "pred_tuned"), on=["userId", "movieId"], how="inner")
        .join(bias_raw_test.select("userId", "movieId", "pred_res"), on=["userId", "movieId"], how="left")
        .join(item_mean_tv, on="movieId", how="left")
        .join(bi_tv.select("movieId", "b_i"), on="movieId", how="left")
        .join(bu_tv.select("userId", "b_u"), on="userId", how="left")
        .fillna({"item_mean": mu_tv, "b_i": 0.0, "b_u": 0.0, "pred_res": 0.0})
        .withColumn("pred_default_clip", F.least(F.lit(5.0), F.greatest(F.lit(0.5), F.col("pred_default"))))
        .withColumn("pred_tuned_clip", F.least(F.lit(5.0), F.greatest(F.lit(0.5), F.col("pred_tuned"))))
        .withColumn(
            "pred_bias_als",
            F.least(F.lit(5.0), F.greatest(F.lit(0.5), F.lit(mu_tv) + F.col("b_u") + F.col("b_i") + F.col("pred_res"))),
        )
        .cache()
    )

    m_baseline = eval_regression(joined_eval, pred_col="item_mean")
    m_def_raw = eval_regression(joined_eval, pred_col="pred_default")
    m_tuned_raw = eval_regression(joined_eval, pred_col="pred_tuned")
    m_bias_als = eval_regression(joined_eval, pred_col="pred_bias_als")

    # Bias-ALS 在全部测试集（含冷启动电影回退 μ+b_u+b_i）的 100% 覆盖评估
    full_bias_test = (
        test_df
        .join(bias_raw_test.select("userId", "movieId", "pred_res"), on=["userId", "movieId"], how="left")
        .join(bi_tv.select("movieId", "b_i"), on="movieId", how="left")
        .join(bu_tv.select("userId", "b_u"), on="userId", how="left")
        .fillna({"b_i": 0.0, "b_u": 0.0, "pred_res": 0.0})
        .withColumn(
            "pred_bias_full",
            F.least(F.lit(5.0), F.greatest(F.lit(0.5), F.lit(mu_tv) + F.col("b_u") + F.col("b_i") + F.col("pred_res"))),
        )
    )
    m_bias_full = eval_regression(full_bias_test, pred_col="pred_bias_full")

    als_cov_pct = round(m_def_raw["evaluated"] * 100.0 / n_test, 2)
    rmse_drop_vs_def = round((m_def_raw["rmse"] - m_bias_als["rmse"]) / m_def_raw["rmse"] * 100.0, 2)
    rmse_drop_vs_tuned = round((m_tuned_raw["rmse"] - m_bias_als["rmse"]) / m_tuned_raw["rmse"] * 100.0, 2)

    print(f"    [Baseline 物品均分]      RMSE={m_baseline['rmse']:.4f} | MAE={m_baseline['mae']:.4f}")
    print(f"    [标准 ALS (10, 0.01)]    RMSE={m_def_raw['rmse']:.4f} | MAE={m_def_raw['mae']:.4f} (覆盖率 {als_cov_pct}%)")
    print(f"    [调优 ALS ({best_rank}, {best_reg:.2f})]    RMSE={m_tuned_raw['rmse']:.4f} | MAE={m_tuned_raw['mae']:.4f} (覆盖率 {als_cov_pct}%)")
    print(f"    [改进 Bias-ALS ({best_rank}, {best_bias_reg:.2f})] RMSE={m_bias_als['rmse']:.4f} | MAE={m_bias_als['mae']:.4f} (全测试集 RMSE={m_bias_full['rmse']:.4f}, 覆盖率 100.0%)")
    print(f"    >>> Bias-ALS 相比标准 ALS RMSE 降低 {rmse_drop_vs_def}%，相比调优 ALS 降低 {rmse_drop_vs_tuned}%！")

    # 5. 构建 Spark MLlib TF-IDF 内容特征并评估 Top-10 排序推荐质量
    print(">>> [5/7] 使用 Spark MLlib 构建电影题材/标签 TF-IDF 特征并评估 Top-10 推荐指标 ...")
    vocab, vocab_size, sparse_tfidf = build_tfidf_content_vectors(movies_df, tags_df)

    # 准备训练集电影统计（严格避免测试集泄露）
    tv_movie_stats = (
        train_val_df.groupBy("movieId")
        .agg(F.count("*").alias("cnt"), F.avg("rating").alias("avg_r"))
        .collect()
    )
    m_bayes_tv = 25.0
    item_ids = sorted([int(r["movieId"]) for r in tv_movie_stats])
    item_id_to_idx = {mid: idx for idx, mid in enumerate(item_ids)}
    cnt_map_tv = {int(r["movieId"]): int(r["cnt"]) for r in tv_movie_stats}
    avg_map_tv = {int(r["movieId"]): float(r["avg_r"]) for r in tv_movie_stats}
    item_cnt_arr = np.array([cnt_map_tv[mid] for mid in item_ids], dtype=np.float32)
    item_wr_arr = np.array(
        [(cnt_map_tv[mid] / (cnt_map_tv[mid] + m_bayes_tv)) * avg_map_tv[mid] + (m_bayes_tv / (cnt_map_tv[mid] + m_bayes_tv)) * mu_tv for mid in item_ids],
        dtype=np.float32,
    )

    # 构建对齐的 TF-IDF 稠密矩阵 (len(item_ids), vocab_size)
    item_tfidf_mat = np.zeros((len(item_ids), vocab_size), dtype=np.float32)
    for idx, mid in enumerate(item_ids):
        for col_i, val in sparse_tfidf.get(mid, []):
            item_tfidf_mat[idx, col_i] = val

    # 收集训练集已看集合与用户高分内容偏好向量（rating >= 4.0 加权平均）
    train_seen_by_user = defaultdict(set)
    user_pref_acc = defaultdict(lambda: np.zeros(vocab_size, dtype=np.float32))
    for r in train_val_df.select("userId", "movieId", "rating").collect():
        u, m_id, rat = int(r["userId"]), int(r["movieId"]), float(r["rating"])
        train_seen_by_user[u].add(m_id)
        if rat >= 4.0 and m_id in item_id_to_idx:
            w = rat - 3.0  # 4.0 -> 1.0, 4.5 -> 1.5, 5.0 -> 2.0
            user_pref_acc[u] += w * item_tfidf_mat[item_id_to_idx[m_id]]

    user_pref_vecs = {}
    for u, vec in user_pref_acc.items():
        nrm = float(np.linalg.norm(vec))
        if nrm > 1e-8:
            user_pref_vecs[u] = vec / nrm

    test_pos_by_user = defaultdict(set)
    for r in test_df.filter(F.col("rating") >= 4.0).select("userId", "movieId").collect():
        test_pos_by_user[int(r["userId"])].add(int(r["movieId"]))

    def_u, def_i = extract_factors(def_als_model)
    tuned_u, tuned_i = extract_factors(tuned_als_model)
    bias_u_fac, bias_i_fac = extract_factors(bias_als_model)
    u_bias_map = {int(r["userId"]): float(r["b_u"]) for r in bu_tv.collect()}
    i_bias_map = {int(r["movieId"]): float(r["b_i"]) for r in bi_tv.collect()}

    topn_metrics = evaluate_topn(
        test_pos_by_user=test_pos_by_user,
        train_seen_by_user=train_seen_by_user,
        user_pref_vecs=user_pref_vecs,
        item_tfidf_mat=item_tfidf_mat,
        item_ids=item_ids,
        item_id_to_idx=item_id_to_idx,
        item_wr_arr=item_wr_arr,
        item_cnt_arr=item_cnt_arr,
        def_u=def_u,
        def_i=def_i,
        tuned_u=tuned_u,
        tuned_i=tuned_i,
        bias_u_fac=bias_u_fac,
        bias_i_fac=bias_i_fac,
        mu=mu_tv,
        u_bias_map=u_bias_map,
        i_bias_map=i_bias_map,
        k=10,
    )

    for name, m in topn_metrics.items():
        print(
            f"    Top-10 [{name:<17s}] P@10={m['precision_at_10']:5.2f}% | "
            f"R@10={m['recall_at_10']:5.2f}% | NDCG@10={m['ndcg_at_10']:5.2f}% | "
            f"Hit@10={m['hit_rate_at_10']:5.2f}% | 覆盖电影={m['catalog_coverage']:4d}"
        )

    # 6. 在 100% 全量数据上训练线上服务版 Bias-ALS 模型，并写出 HDFS 推荐结果
    print(">>> [6/7] 在全量数据上训练线上改进版 Bias-ALS 模型并输出至 HDFS ...")
    mu_all, bi_all, bu_all = compute_bias_tables(ratings_df)
    all_res_df = (
        ratings_df.join(bi_all.select("movieId", "b_i"), on="movieId", how="left")
        .join(bu_all.select("userId", "b_u"), on="userId", how="left")
        .fillna({"b_i": 0.0, "b_u": 0.0})
        .withColumn("residual", F.col("rating") - (F.lit(mu_all) + F.col("b_u") + F.col("b_i")))
        .cache()
    )
    prod_bias_als = fit_als(all_res_df, rank=best_rank, reg_param=best_bias_reg, max_iter=12, rating_col="residual")

    # 演示 Spark 原生 recommendForUserSubset 并写入 HDFS
    sample_users_df = ratings_df.select("userId").distinct().filter(F.col("userId").isin([1, 4, 18, 28, 68, 111, 274, 414, 599, 610]))
    spark_recs_df = (
        prod_bias_als.recommendForUserSubset(sample_users_df, 10)
        .select("userId", F.explode("recommendations").alias("rec"))
        .select("userId", F.col("rec.movieId").alias("movieId"), F.round(F.col("rec.rating"), 4).alias("residual_score"))
        .join(bu_all.select("userId", "b_u"), on="userId", how="left")
        .join(bi_all.select("movieId", "b_i"), on="movieId", how="left")
        .join(movies_df.select("movieId", "title", "genres"), on="movieId", how="left")
        .withColumn(
            "pred_rating",
            F.round(F.least(F.lit(5.0), F.greatest(F.lit(0.5), F.lit(mu_all) + F.col("b_u") + F.col("b_i") + F.col("residual_score"))), 4),
        )
        .select("userId", "movieId", "title", "genres", "pred_rating")
        .orderBy("userId", F.desc("pred_rating"))
    )
    spark_recs_df.coalesce(1).write.mode("overwrite").option("header", "true").csv(f"{hdfs_out}/sample_bias_als_recs")

    # 将模型对比表也写入 HDFS
    comparison_rows = [
        {
            "key": "baseline_mean",
            "name": "物品均分基线 (Item Mean)",
            "rank": 0,
            "regParam": 0.0,
            "rmse": m_baseline["rmse"],
            "mae": m_baseline["mae"],
            "coverage_pct": 100.0,
            "precision_at_10": None,
            "recall_at_10": None,
            "ndcg_at_10": None,
            "hit_rate_at_10": None,
            "catalog_coverage": None,
        },
        {
            "key": "default_als",
            "name": "标准 Spark ALS (默认参数)",
            "rank": 10,
            "regParam": 0.01,
            "rmse": m_def_raw["rmse"],
            "mae": m_def_raw["mae"],
            "coverage_pct": als_cov_pct,
            **{k: topn_metrics["default_als"][k] for k in ["precision_at_10", "recall_at_10", "ndcg_at_10", "hit_rate_at_10", "catalog_coverage"]},
        },
        {
            "key": "tuned_als",
            "name": f"调优 Spark ALS (r={best_rank}, λ={best_reg})",
            "rank": best_rank,
            "regParam": best_reg,
            "rmse": m_tuned_raw["rmse"],
            "mae": m_tuned_raw["mae"],
            "coverage_pct": als_cov_pct,
            **{k: topn_metrics["tuned_als"][k] for k in ["precision_at_10", "recall_at_10", "ndcg_at_10", "hit_rate_at_10", "catalog_coverage"]},
        },
        {
            "key": "bias_als",
            "name": f"改进一：偏置残差 Bias-ALS (r={best_rank})",
            "rank": best_rank,
            "regParam": best_bias_reg,
            "rmse": m_bias_als["rmse"],
            "mae": m_bias_als["mae"],
            "coverage_pct": 100.0,
            **{k: topn_metrics["bias_als"][k] for k in ["precision_at_10", "recall_at_10", "ndcg_at_10", "hit_rate_at_10", "catalog_coverage"]},
        },
        {
            "key": "hybrid_bias_tfidf",
            "name": "改进二：Bias-ALS + TF-IDF 混合推荐",
            "rank": best_rank,
            "regParam": best_bias_reg,
            "rmse": m_bias_als["rmse"],
            "mae": m_bias_als["mae"],
            "coverage_pct": 100.0,
            **{k: topn_metrics["hybrid_bias_tfidf"][k] for k in ["precision_at_10", "recall_at_10", "ndcg_at_10", "hit_rate_at_10", "catalog_coverage"]},
        },
    ]

    cmp_sdf = spark.createDataFrame(
        [
            (
                r["name"],
                float(r["rmse"]),
                float(r["mae"]),
                float(r["coverage_pct"]),
                float(r["precision_at_10"]) if r["precision_at_10"] is not None else -1.0,
                float(r["ndcg_at_10"]) if r["ndcg_at_10"] is not None else -1.0,
                float(r["hit_rate_at_10"]) if r["hit_rate_at_10"] is not None else -1.0,
            )
            for r in comparison_rows
        ],
        ["model_name", "rmse", "mae", "coverage_pct", "precision_at_10", "ndcg_at_10", "hit_rate_at_10"],
    )
    cmp_sdf.coalesce(1).write.mode("overwrite").option("header", "true").csv(f"{hdfs_out}/model_comparison")

    # 7. 导出线上 Web 实时推荐引擎所需的轻量模型参数与用户历史
    print(">>> [7/7] 导出线上混合推荐服务参数与评估汇总 ...")
    prod_u_fac, prod_i_fac = extract_factors(prod_bias_als)
    prod_u_bias = {int(r["userId"]): round(float(r["b_u"]), 4) for r in bu_all.collect()}
    prod_i_bias = {int(r["movieId"]): round(float(r["b_i"]), 4) for r in bi_all.collect()}

    all_movie_agg = {
        int(r["movieId"]): (int(r["cnt"]), float(r["avg_r"]))
        for r in ratings_df.groupBy("movieId").agg(F.count("*").alias("cnt"), F.avg("rating").alias("avg_r")).collect()
    }
    movies_meta = {
        int(r["movieId"]): {
            "title": r["title"],
            "year": int(r["year"]) if r["year"] is not None else None,
            "genres": r["genres"].split("|") if r["genres"] and r["genres"] != "(no genres listed)" else [],
        }
        for r in movies_df.collect()
    }

    # 候选电影池（>= 5 条评分的电影，共约 3,650 部，文件轻量且质量高）
    m_bayes_all = 27.0
    serving_items = []
    for mid, (cnt, avg_r) in sorted(all_movie_agg.items(), key=lambda kv: kv[1][0], reverse=True):
        if cnt < MIN_CANDIDATE_RATINGS or mid not in movies_meta:
            continue
        meta = movies_meta[mid]
        wr = (cnt / (cnt + m_bayes_all)) * avg_r + (m_bayes_all / (cnt + m_bayes_all)) * mu_all
        fac = prod_i_fac.get(mid)
        serving_items.append({
            "id": mid,
            "t": meta["title"],
            "y": meta["year"],
            "g": meta["genres"],
            "c": cnt,
            "avg": round(avg_r, 3),
            "wr": round(wr, 4),
            "bi": prod_i_bias.get(mid, 0.0),
            "f": [round(float(x), 4) for x in fac] if fac is not None else [0.0] * best_rank,
            "tf": [[idx, round(val, 4)] for idx, val in sparse_tfidf.get(mid, [])],
        })

    # 收集全部 610 名用户的统计、已看电影 ID 集合、高分历史 Top-12 与隐因子
    user_ratings_all = defaultdict(list)
    for r in ratings_df.select("userId", "movieId", "rating").collect():
        user_ratings_all[int(r["userId"])].append((int(r["movieId"]), float(r["rating"])))

    serving_users = {}
    for uid, rlist in sorted(user_ratings_all.items()):
        rlist_sorted = sorted(rlist, key=lambda x: (x[1], all_movie_agg.get(x[0], (0, 0))[0]), reverse=True)
        genre_cnt = defaultdict(int)
        for mid, rat in rlist:
            if rat >= 4.0 and mid in movies_meta:
                for g in movies_meta[mid]["genres"]:
                    genre_cnt[g] += 1
        top_genres = [g for g, _ in sorted(genre_cnt.items(), key=lambda kv: kv[1], reverse=True)[:4]]
        fav_history = []
        for mid, rat in rlist_sorted[:12]:
            meta = movies_meta.get(mid, {"title": f"Movie #{mid}", "year": None, "genres": []})
            fav_history.append({
                "movieId": mid,
                "title": meta["title"],
                "year": meta["year"],
                "genres": meta["genres"],
                "rating": rat,
            })
        ufac = prod_u_fac.get(uid)
        serving_users[str(uid)] = {
            "count": len(rlist),
            "avg": round(sum(x[1] for x in rlist) / len(rlist), 3),
            "bu": prod_u_bias.get(uid, 0.0),
            "top_genres": top_genres,
            "f": [round(float(x), 4) for x in ufac] if ufac is not None else [0.0] * best_rank,
            "seen": [mid for mid, _ in rlist],
            "history": fav_history,
        }

    serving_payload = {
        "global_mean": round(mu_all, 4),
        "rank": best_rank,
        "reg_param": best_bias_reg,
        "alpha_item": ALPHA_ITEM,
        "alpha_user": ALPHA_USER,
        "vocab": vocab,
        "weights": {"bias_als": 0.50, "tfidf": 0.20, "bayesian_wr": 0.15, "popularity": 0.15},
        "items": serving_items,
        "users": serving_users,
    }
    serving_path = os.path.join(local_dir, "recommender_serving.json")
    with open(serving_path, "w", encoding="utf-8") as f:
        json.dump(serving_payload, f, ensure_ascii=False, separators=(",", ":"))

    elapsed = round(time.time() - t0, 2)
    rec_summary = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "elapsed_sec": elapsed,
        "split": {"train": n_train, "val": n_val, "test": n_test},
        "best_grid_config": best_cfg,
        "best_bias_als_config": {
            "rank": best_rank,
            "res_regParam": best_bias_reg,
            "alpha_item": ALPHA_ITEM,
            "alpha_user": ALPHA_USER,
            "val_rmse": round(best_bias_val_rmse, 4),
        },
        "grid_search": grid_results,
        "model_comparison": comparison_rows,
        "full_test_bias_als": m_bias_full,
        "improvement_pct": {
            "rmse_vs_default_als": rmse_drop_vs_def,
            "rmse_vs_tuned_als": rmse_drop_vs_tuned,
            "precision10_ratio_vs_default": round(
                topn_metrics["hybrid_bias_tfidf"]["precision_at_10"] / max(topn_metrics["default_als"]["precision_at_10"], 0.01),
                2,
            ),
            "hit10_gain_vs_default": round(
                topn_metrics["hybrid_bias_tfidf"]["hit_rate_at_10"] - topn_metrics["default_als"]["hit_rate_at_10"],
                2,
            ),
        },
        "tfidf_vocab_size": vocab_size,
        "serving_candidate_movies": len(serving_items),
        "featured_users": [1, 4, 18, 28, 68, 111, 274, 414, 599, 610],
    }

    summary_path = os.path.join(local_dir, "recommender_summary.json")
    with open(summary_path, "w", encoding="utf-8") as f:
        json.dump(rec_summary, f, ensure_ascii=False, indent=2)

    lines = [
        "================ 实验五 Spark MLlib 推荐算法实验与优化对比结果 ================",
        f"数据划分: 训练集 {n_train} (70%) | 验证集 {n_val} (15%) | 测试集 {n_test} (15%) | 总耗时 {elapsed}s",
        f"网格搜索最优 ALS: rank={best_rank}, regParam={best_reg} (验证集 RMSE={best_cfg['val_rmse']:.4f})",
        f"偏置残差 Bias-ALS: rank={best_rank}, res_reg={best_bias_reg}, α_i={ALPHA_ITEM}, α_u={ALPHA_USER}",
        f"TF-IDF 内容特征词表规模: {vocab_size} 维 | 候选电影池: {len(serving_items)} 部 (评分数 >= {MIN_CANDIDATE_RATINGS})",
        "",
        "--- 独立测试集（15%）各模型量化对比 ---",
        f"{'模型':<34s} | {'RMSE':>7s} | {'MAE':>7s} | {'覆盖率':>6s} | {'P@10':>6s} | {'R@10':>6s} | {'NDCG@10':>7s} | {'Hit@10':>6s}",
        "-" * 102,
    ]
    for r in comparison_rows:
        p10 = f"{r['precision_at_10']:.2f}%" if r["precision_at_10"] is not None else "  -   "
        r10 = f"{r['recall_at_10']:.2f}%" if r["recall_at_10"] is not None else "  -   "
        n10 = f"{r['ndcg_at_10']:.2f}%" if r["ndcg_at_10"] is not None else "   -   "
        h10 = f"{r['hit_rate_at_10']:.2f}%" if r["hit_rate_at_10"] is not None else "  -   "
        lines.append(
            f"{r['name']:<34s} | {r['rmse']:7.4f} | {r['mae']:7.4f} | {r['coverage_pct']:5.1f}% | {p10:>6s} | {r10:>6s} | {n10:>7s} | {h10:>6s}"
        )
    lines.append("")
    lines.append(
        f"核心提升: Bias-ALS 相比标准 ALS RMSE 降低 {rmse_drop_vs_def}%，相比调优 ALS 降低 {rmse_drop_vs_tuned}%；"
        f"全量测试集（100% 覆盖）RMSE={m_bias_full['rmse']:.4f}, MAE={m_bias_full['mae']:.4f}。"
    )
    lines.append(
        f"Top-10 排序提升: 混合推荐 Hit@10 达到 {topn_metrics['hybrid_bias_tfidf']['hit_rate_at_10']:.2f}% "
        f"(标准 ALS 为 {topn_metrics['default_als']['hit_rate_at_10']:.2f}%)，"
        f"Precision@10 提升至 {topn_metrics['hybrid_bias_tfidf']['precision_at_10']:.2f}%！"
    )
    lines.append(f"结果已写入 HDFS: {hdfs_out} 与本地: {summary_path}")

    txt = "\n".join(lines)
    with open(os.path.join(local_dir, "recommender_report.txt"), "w", encoding="utf-8") as f:
        f.write(txt + "\n")
    print(txt)

    spark.stop()


if __name__ == "__main__":
    main()
