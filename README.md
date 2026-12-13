# 大数据管理与分析　课程实验仓库

《大数据管理与分析》课程实验代码与报告仓库（山东大学，李丰润 / 学号 202400390057 / 2班）。

## 仓库结构

```
.
├── bigdata-lab1/                 # 实验一：大数据系统基本实验
│   ├── HDFSApp.java              # HDFS 十项操作的 Java API 实现
│   ├── MergeDedup.java           # MapReduce 任务1：文件合并与去重
│   ├── Sort.java                 # MapReduce 任务2：输入文件排序（带位次）
│   ├── STJoin.java               # MapReduce 任务3：挖掘祖孙辈关系（自连接）
│   ├── A.txt / B.txt             # 任务1输入数据
│   ├── file1.txt ~ file3.txt     # 任务2输入数据
│   ├── child-parent.txt          # 任务3输入数据
│   ├── report/                   # 实验一报告（PDF / Word）
│   └── README.md                 # 实验一说明
│
├── bigdata-lab2/                 # 实验二：文档倒排索引算法实现
│   ├── code/InvertedIndex.java   # 倒排索引 MapReduce 程序（Mapper/Combiner/Reducer）
│   ├── data/                     # 12 篇英文文档 + 停词表（179 词）
│   ├── scripts/                  # 下载文档、编译、启动 Hadoop、构建索引、查询等脚本
│   ├── results/                  # 倒排索引结果 part-r-00000、检索示例、文档统计
│   ├── report/                   # 实验二报告（PDF / Word）
│   └── README.md                 # 实验二说明
│
├── bigdata-lab3/                 # 实验三：HBase 操作与 PageRank 算法实现
│   ├── code/                     # HBaseDemo.java、PageRankMR.java、pagerank.py
│   ├── data/pagerank.txt         # 15 个网页的链接图
│   ├── scripts/                  # 启动 HBase/YARN、HBase Java/Shell、PageRank 等脚本
│   ├── results/                  # HBase 运行输出、MapReduce / Spark 的 PR 结果
│   ├── report/                   # 实验三报告（PDF / Word）
│   └── README.md                 # 实验三说明
│
├── bigdata-lab4/                 # 实验四：并行化数据挖掘算法设计（K-Means 聚类）
│   ├── code/                     # kmeans_serial.py（串行）、KMeansMR.java（并行）
│   ├── data/                     # 数据集生成脚本 + 20000 个点的 points.csv
│   ├── scripts/                  # 生成数据、串行运行、并行运行、结果对比脚本
│   ├── results/                  # 两种实现的质心/簇规模/SSE/簇编号 + 对比结果
│   ├── report/                   # 实验四报告（PDF / Word）
│   └── README.md                 # 实验四说明
│
├── bigdata-lab5/                 # 实验五：数据分析系统的设计与实现（电影分析与智能推荐）
│   ├── code/                     # spark_analytics.py（SQL+K-Means）、spark_recommender.py（Bias-ALS+TF-IDF）
│   ├── data/                     # MovieLens ml-latest-small（100,836 条评分 / 9,742 部电影 / 3,683 条标签）
│   ├── scripts/                  # HDFS 上传、Spark 分析、推荐训练评估、Web 启动脚本
│   ├── web/                      # 零依赖 Python Web 推理服务 + 离线 ECharts 五模块交互大屏
│   ├── results/                  # Spark 分析汇总、模型对比评估与线上推理参数
│   ├── report/                   # 实验五报告（PDF / Word）与运行截图
│   └── README.md                 # 实验五说明
│
└── README.md                     # 本文件：五次实验的索引
```

## 实验环境（各次实验共用）

| 项目 | 配置 |
| --- | --- |
| 虚拟机 | Oracle VM VirtualBox 7.1.8（Ubuntu 22.04 LTS 64 位，用户 lfr） |
| Java | OpenJDK 1.8 |
| Hadoop | Apache Hadoop 3.3.6（伪分布式，HDFS + YARN） |
| HBase / Spark | Apache HBase 2.5.16 / Apache Spark 3.5.9（bin-hadoop3） |

## 各实验内容速览

- **实验一（bigdata-lab1/）**：Linux/Hadoop 基本操作、HDFS 操作（Shell 命令 + Java API 十项任务）、
  MapReduce 初级编程（合并去重、排序、祖孙关系挖掘）。
- **实验二（bigdata-lab2/）**：从公开网页下载 12 篇英文文档并建立停词表，用 MapReduce 构建文档
  倒排索引，输出形如 `word <document01.txt,6>;<document02.txt,3>;<total,11>.`，并演示按单词检索。
- **实验三（bigdata-lab3/）**：HBase 的 Shell 与 Java API 操作（关系表转 HBase 存储），以及用
  MapReduce 与 Spark 两种方式实现 PageRank，迭代 10 次输出 `(网页,PR值)`（PR 保留 10 位小数）。
- **实验四（bigdata-lab4/）**：K-Means 聚类的串行（Python）与并行（MapReduce）两种实现，
  在 20000 个点的数据集上迭代 10 次，两种实现的质心、簇规模、SSE 与每个点的簇编号**逐字节一致**。
- **实验五（bigdata-lab5/）**：基于 Hadoop HDFS 与 Apache Spark 3.5.9 构建**电影大数据分析与智能推荐系统**，
  涵盖 Spark SQL 多维统计、贝叶斯加权榜单、MLlib K-Means 用户画像聚类（轮廓系数 0.3606）、
  ALS 网格调优与改进 **Bias-ALS + TF-IDF 混合推荐算法**（测试集 RMSE 较标准 ALS 降低 21.42%，
  Top-10 Hit@10 提升至 49.58%，冷启动覆盖率 100%），并配备五大模块离线 ECharts Web 交互展示界面。

各实验的详细说明、运行方法见对应目录下的 README.md。
