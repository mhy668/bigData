# 实验五　数据分析系统的设计与实现（基于 Hadoop 与 Spark 的电影大数据分析与智能推荐系统）

《大数据管理与分析》课程实验五：基于 **Apache Hadoop 3.3.6（HDFS）** 与 **Apache Spark 3.5.9（Spark SQL + Spark MLlib）** 设计并实现一套完整的**电影大数据分析与个性化推荐系统**，同时满足实验的**基本要求**（多维度图形化、图表化交互展示界面）与**高级要求**（推荐系统算法应用、原理剖析与多维度优化改进）。

## 一、系统亮点与核心指标

- **数据集**：采用公开基准数据集 **MovieLens `ml-latest-small`**（100,836 条评分、9,742 部电影、610 名用户、3,683 条社区标签，时间跨度 1996-03-30 至 2018-09-24，评分矩阵稀疏度 98.30%），全量存入 HDFS 伪分布式集群。
- **多维分布式分析（Spark SQL + MLlib K-Means）**：
  - 评分星级（0.5~5.0）分布、19 类电影题材热度与均分、24 小时用户活跃集中度（高峰时段 `04:00 CST`，对应北美晚间高峰）、1996–2018 年度演进趋势；
  - 贝叶斯加权评分（IMDB Weighted Rating，$m=26, C=3.5016$）消除小样本高分噪声；
  - Spark MLlib `KMeans(k=4)` 结合 `StandardScaler` 对全部 610 名用户完成 4 维行为画像聚类（轮廓系数 Silhouette = `0.3606`），自动识别核心资深影迷、活跃多元影迷、温和大众观众与轻度严苛观众。
- **推荐算法优化改进（高级要求）**：
  1. **超参数网格搜索调优（Tuned ALS）**：在严格划分的 70%/15%/15%（训练/验证/测试）验证集上对 `rank ∈ {8, 16, 32} × regParam ∈ {0.01, 0.05, 0.10, 0.20}` 系统寻优，最优参数 `rank=8, λ=0.20` 将测试集 RMSE 从默认 ALS 的 `1.0836` 降至 `0.8726`（降幅 19.47%）。
  2. **偏置残差分解（Bias-ALS）**：引入带阻尼正则化的物品偏置 $b_i$（$\alpha_i=10$）与用户偏置 $b_u$（$\alpha_u=5$），利用 Spark MLlib ALS 对残差 $e_{ui} = r_{ui} - (\mu + b_u + b_i)$ 建模，测试集 **RMSE 进一步降至 `0.8515`（较标准 ALS 降低 21.42%，较调优 ALS 再降 2.42%），MAE 降至 `0.6554`**，且全量测试集冷启动覆盖率达 **100.0%**（全集 RMSE = `0.8574`）。
  3. **TF-IDF 内容融合混合重排（Bias-ALS + TF-IDF Hybrid）**：在 Spark MLlib 中使用 `CountVectorizer + IDF + L2 Normalizer` 构建 250 维电影题材/标签 TF-IDF 内容向量，融合 Bias-ALS 预测分、内容余弦相似度、贝叶斯口碑分与流行度置信度，将独立测试集 **Top-10 HitRate@10 从标准 ALS 的 `2.72%` 提升至 `49.58%`，Precision@10 从 `0.27%` 提升至 `9.00%`，推荐目录覆盖电影数较纯 Bias-ALS 提升 74.1%（135 → 235 部）**，并原生支持新用户冷启动题材推荐。
- **图形化与图表化 Web 交互系统（基本要求）**：
  - 零第三方 Web 依赖（Python 3 标准库 `http.server` + 离线 Apache ECharts 5.5.0），内置五大交互模块：数据总览大屏、电影榜单多维检索、用户画像聚类分析、算法优化对比实验室、在线个性化与冷启动推荐引擎。

## 二、实验环境

| 项目 | 配置 |
| --- | --- |
| 操作系统 | Ubuntu 22.04 LTS（VirtualBox 7.1.8 虚拟机 `lfr6`，2.5 GB 内存，2 vCPU） |
| Java | OpenJDK 1.8.0_504 |
| Hadoop | Apache Hadoop 3.3.6（伪分布式 HDFS，`hdfs://localhost:9000`） |
| Spark | Apache Spark 3.5.9（`bin-hadoop3`，PySpark SQL + MLlib，`local[2]`） |
| Python 与前端 | Python 3.10.12 + NumPy 1.21.5 + 离线 Apache ECharts 5.5.0 |

## 三、目录结构

```
bigdata-lab5/
├── code/
│   ├── spark_analytics.py       # 模块一：Spark SQL 多维统计分析 + MLlib K-Means 用户聚类
│   └── spark_recommender.py     # 模块二：ALS 网格搜索 + Bias-ALS + TF-IDF 混合推荐算法
├── data/
│   ├── movies.csv               # MovieLens 9,742 部电影及多值题材
│   ├── ratings.csv              # MovieLens 100,836 条用户评分与时间戳
│   ├── tags.csv                 # MovieLens 3,683 条社区标签
│   ├── links.csv                # 外部 IMDB/TMDB 映射表
│   └── README.txt               # MovieLens 数据集说明
├── scripts/
│   ├── env.sh                   # Hadoop / Spark 自包含环境变量
│   ├── 01_upload_hdfs.sh        # 启动 HDFS 并将数据集上传至 /user/lfr/lab5/input
│   ├── 02_run_analytics.sh      # 提交 Spark SQL + K-Means 分析作业
│   ├── 03_run_recommender.sh    # 提交 Spark MLlib 推荐算法训练、调优与对比作业
│   └── 04_start_web.sh          # 启动本地 Web 可视化与实时推荐服务
├── web/
│   ├── app.py                   # 零依赖 HTTP 服务与实时推荐 REST API
│   ├── templates/index.html     # 五大交互模块 ECharts 可视化前端
│   └── static/echarts.min.js    # 离线 Apache ECharts 5.5.0 库
├── results/
│   ├── analytics_summary.json   # Spark SQL 与 K-Means 结构化汇总结果
│   ├── analytics_report.txt     # 统计分析与聚类文字报告
│   ├── recommender_summary.json # 网格搜索与五方案定量评估结果
│   ├── recommender_report.txt   # 推荐算法对比文字报告
│   └── recommender_serving.json # Spark 导出的 Bias-ALS 隐因子与 TF-IDF 线上推理参数
├── report/                      # 实验五报告（PDF / Word）
└── README.md                    # 本说明文件
```

## 四、运行方法

### 1. 完整 Hadoop HDFS + Spark 计算流程（Linux / 虚拟机）

```bash
bash scripts/01_upload_hdfs.sh    # 启动 HDFS 并上传数据集至 /user/lfr/lab5/input
bash scripts/02_run_analytics.sh  # 运行 Spark SQL 多维统计与 K-Means 用户聚类
bash scripts/03_run_recommender.sh # 运行 ALS 网格搜索、Bias-ALS 与 TF-IDF 混合推荐评估
bash scripts/04_start_web.sh 8050 # 启动 Web 可视化系统（默认 http://127.0.0.1:8050）
```

### 2. 直接体验 Web 可视化与实时推荐系统（跨平台，无需重跑 Spark）

由于 `results/` 目录已包含 Spark 离线计算与建模导出的全量汇总与推理参数，任意安装 Python 3 的环境均可一键启动前端交互界面：

```bash
python3 web/app.py --results results --port 8050
# 浏览器访问 http://127.0.0.1:8050
```

## 五、推荐算法独立测试集定量对比结果

数据按 70%（70,549）/ 15%（15,090）/ 15%（15,197）严格划分（固定随机种子 `42`）：

| 算法方案 | 测试 RMSE | 测试 MAE | 样本覆盖率 | Precision@10 | Recall@10 | NDCG@10 | HitRate@10 | 目录覆盖数 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 物品均分基线 (Item Mean) | 0.9669 | 0.7491 | 100.0% | - | - | - | - | - |
| 标准 Spark ALS (`r=10, λ=0.01`) | 1.0836 | 0.8084 | 96.2% | 0.27% | 0.13% | 0.36% | 2.72% | 784 |
| 调优 Spark ALS (`r=8, λ=0.20`) | 0.8726 | 0.6833 | 96.2% | 0.06% | 0.03% | 0.06% | 0.63% | 128 |
| 改进一：偏置残差 Bias-ALS (`r=8`) | **0.8515** | **0.6554** | **100.0%** | 8.45% | 6.59% | **10.84%** | 48.54% | 135 |
| **改进二：Bias-ALS + TF-IDF 混合推荐** | **0.8515** | **0.6554** | **100.0%** | **9.00%** | **7.16%** | 10.43% | **49.58%** | **235** |
