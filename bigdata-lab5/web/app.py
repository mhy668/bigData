# -*- coding: utf-8 -*-
"""实验五（模块三）：电影大数据分析与个性化推荐 Web 可视化服务（零第三方 Web 依赖）。

仅使用 Python 3 标准库（http.server）+ 可选 NumPy 加速，加载 Spark 离线计算与建模
导出的分析汇总和混合推荐参数，提供：
1. 静态前端页面与离线 ECharts 5.5.0 资源服务；
2. /api/dashboard       全量统计分析、用户聚类与算法对比数据；
3. /api/movies          交互式多条件筛选、关键词检索与排序榜单；
4. /api/recommend       面向全部 610 名用户的实时 Bias-ALS + TF-IDF 混合 Top-N 推荐；
5. /api/coldstart       面向新用户的交互式题材偏好冷启动实时推荐。

用法：
  python3 web/app.py --results results --port 8050
"""
import argparse
import json
import math
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

try:
    import numpy as np
    HAS_NP = True
except ImportError:
    HAS_NP = False


GENRE_ZH = {
    "Drama": "剧情", "Comedy": "喜剧", "Action": "动作", "Thriller": "惊悚",
    "Adventure": "冒险", "Romance": "爱情", "Sci-Fi": "科幻", "Crime": "犯罪",
    "Fantasy": "奇幻", "Children": "儿童", "Mystery": "悬疑", "Horror": "恐怖",
    "Animation": "动画", "War": "战争", "IMAX": "IMAX", "Musical": "音乐",
    "Western": "西部", "Documentary": "纪录片", "Film-Noir": "黑色电影",
}


class RecommenderEngine:
    """加载 Spark 导出的 Bias-ALS 隐因子与 TF-IDF 内容向量，支持毫秒级实时推理。"""

    def __init__(self, results_dir):
        with open(os.path.join(results_dir, "analytics_summary.json"), "r", encoding="utf-8") as f:
            self.analytics = json.load(f)
        with open(os.path.join(results_dir, "recommender_summary.json"), "r", encoding="utf-8") as f:
            self.rec_summary = json.load(f)
        with open(os.path.join(results_dir, "recommender_serving.json"), "r", encoding="utf-8") as f:
            self.serving = json.load(f)

        self.mu = float(self.serving["global_mean"])
        self.vocab = self.serving["vocab"]
        self.vocab_idx = {tok: i for i, tok in enumerate(self.vocab)}
        self.vocab_size = len(self.vocab)
        self.items = self.serving["items"]
        self.users = self.serving["users"]
        self.weights = self.serving["weights"]

        # 用户聚类映射
        self.user_cluster = {}
        cluster_names = {p["cluster_id"]: p for p in self.analytics["user_clustering"]["profiles"]}
        for u in self.analytics["user_clustering"]["users"]:
            cid = u["cluster_id"]
            self.user_cluster[int(u["userId"])] = {
                "cluster_id": cid,
                "cluster_name": cluster_names[cid]["name"],
                "cluster_color": cluster_names[cid]["color"],
                "cluster_desc": cluster_names[cid]["desc"],
                "rating_std": u["rating_std"],
                "genre_diversity": u["genre_diversity"],
            }

        self.item_id_to_pos = {it["id"]: i for i, it in enumerate(self.items)}
        self.max_log_pop = max((math.log1p(it["c"]) for it in self.items), default=1.0)

        if HAS_NP:
            self.item_fac_mat = np.asarray([it["f"] for it in self.items], dtype=np.float32)
            self.item_bi_arr = np.asarray([it["bi"] for it in self.items], dtype=np.float32)
            self.item_wr_arr = np.asarray([it["wr"] for it in self.items], dtype=np.float32)
            self.item_pop_norm = np.asarray(
                [math.log1p(it["c"]) / self.max_log_pop for it in self.items], dtype=np.float32
            )
            self.item_tfidf_mat = np.zeros((len(self.items), self.vocab_size), dtype=np.float32)
            for row_i, it in enumerate(self.items):
                for col_i, val in it["tf"]:
                    self.item_tfidf_mat[row_i, col_i] = val

    def _build_user_tfidf(self, uinfo):
        """根据用户历史高分观影记录构建归一化 TF-IDF 内容偏好向量。"""
        if HAS_NP:
            vec = np.zeros(self.vocab_size, dtype=np.float32)
            for h in uinfo["history"]:
                if h["rating"] >= 4.0 and h["movieId"] in self.item_id_to_pos:
                    w = float(h["rating"]) - 3.0
                    vec += w * self.item_tfidf_mat[self.item_id_to_pos[h["movieId"]]]
            nrm = float(np.linalg.norm(vec))
            return vec / nrm if nrm > 1e-8 else vec
        vec = [0.0] * self.vocab_size
        for h in uinfo["history"]:
            if h["rating"] >= 4.0 and h["movieId"] in self.item_id_to_pos:
                w = float(h["rating"]) - 3.0
                for col_i, val in self.items[self.item_id_to_pos[h["movieId"]]]["tf"]:
                    vec[col_i] += w * val
        nrm = math.sqrt(sum(v * v for v in vec))
        return [v / nrm for v in vec] if nrm > 1e-8 else vec

    def get_dashboard_payload(self):
        """返回大屏所需的完整统计分析与模型对比数据（不含大体积隐因子）。"""
        analytics_light = {k: v for k, v in self.analytics.items() if k != "movie_catalog"}
        return {
            "analytics": analytics_light,
            "recommender": self.rec_summary,
            "genre_zh": GENRE_ZH,
        }

    def query_movies(self, genre="", q="", sort_by="weighted", limit=60):
        """支持按题材、关键词与排序维度实时检索电影。"""
        catalog = self.analytics["movie_catalog"]
        q_low = q.strip().lower()
        res = []
        for m in catalog:
            if genre and genre != "ALL" and genre not in m["genres"]:
                continue
            if q_low and q_low not in m["title"].lower() and not any(q_low in t for t in m["tags"]):
                continue
            res.append(m)

        key_map = {
            "weighted": lambda x: (x["weighted_rating"], x["rating_count"]),
            "popular": lambda x: (x["rating_count"], x["weighted_rating"]),
            "avg": lambda x: (x["avg_rating"], x["rating_count"]),
            "year": lambda x: (x["year"] or 0, x["weighted_rating"]),
        }
        res.sort(key=key_map.get(sort_by, key_map["weighted"]), reverse=True)
        return {"total": len(res), "movies": res[:limit]}

    def recommend_for_user(self, user_id, mode="hybrid", top_n=10):
        """为指定用户实时生成 Top-N 推荐，并附带分项拆解与可解释推荐理由。"""
        ukey = str(user_id)
        if ukey not in self.users:
            return {"error": f"用户 ID {user_id} 不存在（有效范围：1 ~ 610）"}

        uinfo = self.users[ukey]
        seen_set = set(uinfo["seen"])
        bu = float(uinfo["bu"])
        u_top_genres = set(uinfo["top_genres"])

        if HAS_NP:
            u_fac = np.asarray(uinfo["f"], dtype=np.float32)
            res_scores = self.item_fac_mat @ u_fac
            bias_preds = np.clip(self.mu + bu + self.item_bi_arr + res_scores, 0.5, 5.0)
            u_tfidf = self._build_user_tfidf(uinfo)
            content_sims = np.clip(self.item_tfidf_mat @ u_tfidf, 0.0, 1.0)

            if mode == "bias_als":
                final_scores = bias_preds.copy()
            elif mode == "content":
                final_scores = 0.65 * (5.0 * content_sims) + 0.35 * self.item_wr_arr
            else:
                final_scores = (
                    0.50 * bias_preds
                    + 0.20 * (5.0 * content_sims)
                    + 0.15 * self.item_wr_arr
                    + 0.15 * (5.0 * self.item_pop_norm)
                )

            for mid in seen_set:
                pos = self.item_id_to_pos.get(mid)
                if pos is not None:
                    final_scores[pos] = -1e9

            k = min(top_n, len(self.items))
            top_idx = np.argpartition(final_scores, -k)[-k:]
            top_idx = top_idx[np.argsort(final_scores[top_idx])[::-1]]

            recs = []
            for idx in top_idx:
                idx = int(idx)
                it = self.items[idx]
                bp = float(bias_preds[idx])
                cs = float(content_sims[idx])
                fs = float(final_scores[idx])
                recs.append(self._format_rec_item(it, fs, bp, cs, u_top_genres))
        else:
            u_fac = uinfo["f"]
            u_tfidf = self._build_user_tfidf(uinfo)
            scored = []
            for it in self.items:
                if it["id"] in seen_set:
                    continue
                dot = sum(a * b for a, b in zip(it["f"], u_fac))
                bp = min(5.0, max(0.5, self.mu + bu + it["bi"] + dot))
                cs = min(1.0, max(0.0, sum(u_tfidf[ci] * val for ci, val in it["tf"])))
                pop_n = math.log1p(it["c"]) / self.max_log_pop
                if mode == "bias_als":
                    fs = bp
                elif mode == "content":
                    fs = 0.65 * (5.0 * cs) + 0.35 * it["wr"]
                else:
                    fs = 0.50 * bp + 0.20 * (5.0 * cs) + 0.15 * it["wr"] + 0.15 * (5.0 * pop_n)
                scored.append((fs, bp, cs, it))
            scored.sort(key=lambda x: x[0], reverse=True)
            recs = [self._format_rec_item(it, fs, bp, cs, u_top_genres) for fs, bp, cs, it in scored[:top_n]]

        cmeta = self.user_cluster.get(int(user_id), {})
        return {
            "userId": int(user_id),
            "mode": mode,
            "profile": {
                "rating_count": uinfo["count"],
                "avg_rating": uinfo["avg"],
                "user_bias": uinfo["bu"],
                "top_genres": uinfo["top_genres"],
                "top_genres_zh": [GENRE_ZH.get(g, g) for g in uinfo["top_genres"]],
                **cmeta,
            },
            "history": uinfo["history"],
            "recommendations": recs,
        }

    def recommend_coldstart(self, genres, top_n=10):
        """新用户冷启动推荐：根据勾选题材构建 TF-IDF 查询向量，融合内容相似度与贝叶斯加权分。"""
        selected = [g.strip() for g in genres if g.strip()]
        if not selected:
            selected = ["Sci-Fi", "Drama"]

        q_vec = [0.0] * self.vocab_size
        for g in selected:
            tok = f"genre:{g}"
            if tok in self.vocab_idx:
                q_vec[self.vocab_idx[tok]] = 1.0
        nrm = math.sqrt(sum(v * v for v in q_vec))
        if nrm > 1e-8:
            q_vec = [v / nrm for v in q_vec]

        sel_set = set(selected)
        scored = []
        if HAS_NP:
            q_arr = np.asarray(q_vec, dtype=np.float32)
            sims = np.clip(self.item_tfidf_mat @ q_arr, 0.0, 1.0)
            scores = 0.50 * (5.0 * sims) + 0.35 * self.item_wr_arr + 0.15 * (5.0 * self.item_pop_norm)
            k = min(top_n, len(self.items))
            top_idx = np.argpartition(scores, -k)[-k:]
            top_idx = top_idx[np.argsort(scores[top_idx])[::-1]]
            for idx in top_idx:
                idx = int(idx)
                it = self.items[idx]
                recs_item = self._format_rec_item(
                    it, float(scores[idx]), it["wr"], float(sims[idx]), sel_set, coldstart=True
                )
                scored.append(recs_item)
        else:
            tmp = []
            for it in self.items:
                cs = min(1.0, max(0.0, sum(q_vec[ci] * val for ci, val in it["tf"])))
                pop_n = math.log1p(it["c"]) / self.max_log_pop
                fs = 0.50 * (5.0 * cs) + 0.35 * it["wr"] + 0.15 * (5.0 * pop_n)
                tmp.append((fs, cs, it))
            tmp.sort(key=lambda x: x[0], reverse=True)
            scored = [
                self._format_rec_item(it, fs, it["wr"], cs, sel_set, coldstart=True)
                for fs, cs, it in tmp[:top_n]
            ]

        return {
            "selected_genres": selected,
            "selected_genres_zh": [GENRE_ZH.get(g, g) for g in selected],
            "recommendations": scored,
        }

    def _format_rec_item(self, it, final_score, bias_pred, content_sim, fav_genres, coldstart=False):
        overlap = [GENRE_ZH.get(g, g) for g in it["g"] if g in fav_genres]
        reasons = []
        if not coldstart and bias_pred >= 4.2:
            reasons.append("Bias-ALS 高度契合")
        elif not coldstart:
            reasons.append("隐因子协同相似")
        if overlap:
            reasons.append("匹配偏好：" + "/".join(overlap[:2]))
        if it["wr"] >= 4.05:
            reasons.append("高口碑经典")
        elif it["c"] >= 100:
            reasons.append("社区高热度")
        if not reasons:
            reasons.append("多元兴趣拓展")

        return {
            "movieId": it["id"],
            "title": it["t"],
            "year": it["y"],
            "genres": it["g"],
            "genres_zh": [GENRE_ZH.get(g, g) for g in it["g"]],
            "rating_count": it["c"],
            "avg_rating": it["avg"],
            "weighted_rating": round(float(it["wr"]), 3),
            "bias_als_pred": round(float(bias_pred), 3),
            "content_sim_pct": round(float(content_sim) * 100.0, 1),
            "final_score": round(float(final_score), 3),
            "reasons": reasons[:3],
        }


def make_handler(engine, web_dir):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass  # 保持控制台输出清爽

        def _send_json(self, obj, code=200):
            data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _send_file(self, path, content_type):
            if not os.path.isfile(path):
                self.send_error(404, "Not Found")
                return
            with open(path, "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if path == "/" or path == "/index.html":
                self._send_file(os.path.join(web_dir, "templates", "index.html"), "text/html; charset=utf-8")
            elif path == "/static/echarts.min.js":
                self._send_file(os.path.join(web_dir, "static", "echarts.min.js"), "application/javascript; charset=utf-8")
            elif path == "/api/dashboard":
                self._send_json(engine.get_dashboard_payload())
            elif path == "/api/movies":
                genre = qs.get("genre", ["ALL"])[0]
                q = qs.get("q", [""])[0]
                sort_by = qs.get("sort", ["weighted"])[0]
                limit = int(qs.get("limit", ["60"])[0])
                self._send_json(engine.query_movies(genre=genre, q=q, sort_by=sort_by, limit=limit))
            elif path == "/api/recommend":
                uid = int(qs.get("userId", ["1"])[0])
                mode = qs.get("mode", ["hybrid"])[0]
                top_n = int(qs.get("topN", ["10"])[0])
                self._send_json(engine.recommend_for_user(uid, mode=mode, top_n=top_n))
            elif path == "/api/coldstart":
                g_str = qs.get("genres", ["Sci-Fi,Drama"])[0]
                genres = [x for x in g_str.split(",") if x.strip()]
                top_n = int(qs.get("topN", ["10"])[0])
                self._send_json(engine.recommend_coldstart(genres=genres, top_n=top_n))
            else:
                self.send_error(404, "Not Found")

    return Handler


def main():
    parser = argparse.ArgumentParser(description="电影大数据分析与智能推荐可视化服务")
    parser.add_argument("--results", default="results", help="Spark 输出结果目录")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址")
    parser.add_argument("--port", type=int, default=8050, help="监听端口")
    args = parser.parse_args()

    web_dir = os.path.dirname(os.path.abspath(__file__))
    engine = RecommenderEngine(args.results)
    server = ThreadingHTTPServer((args.host, args.port), make_handler(engine, web_dir))
    print(f"[OK] 服务已启动 -> http://{args.host}:{args.port} (NumPy加速={'开启' if HAS_NP else '关闭'})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n服务已停止。")


if __name__ == "__main__":
    main()
