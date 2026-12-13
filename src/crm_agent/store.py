"""SQLite 数据访问层。

只做两件事：把行转成 dict、把常用查询收敛成方法。
所有上层节点都不直接写 SQL（除了分析 Agent 里经过白名单校验的 Text-to-SQL），
避免 SQL 散落在提示词和业务逻辑之间。

并发：每个工作线程持有自己的只读连接（threading.local + mode=ro）。
原先全局共用一个可写连接，在 FastAPI 线程池下并发会抛 InterfaceError；
简单加一把全局锁虽然能消错，却把所有查询串行化，并发延迟反而变差。
只读连接既能并行读、天然线程安全，也顺手堵死了"业务查询误写库"这条路。
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from typing import Any, Iterable


class CRMStore:
    def __init__(self, db_path: str):
        self.db_path = db_path
        self._local = threading.local()
        self._all: list[tuple[sqlite3.Connection, threading.Lock]] = []
        self._all_lock = threading.Lock()
        self._generation = 0

    @contextmanager
    def _connection(self):
        """独占当前线程连接，并与跨线程关闭操作互斥。"""
        with self._all_lock:
            conn = getattr(self._local, "conn", None)
            lock = getattr(self._local, "conn_lock", None)
            generation = getattr(self._local, "generation", -1)
            if conn is None or generation != self._generation:
                conn = sqlite3.connect(
                    f"file:{self.db_path}?mode=ro", uri=True, check_same_thread=False
                )
                conn.row_factory = sqlite3.Row
                lock = threading.Lock()
                self._local.conn = conn
                self._local.conn_lock = lock
                self._local.generation = self._generation
                self._all.append((conn, lock))
            # 先在注册表锁内取得连接锁，close() 才不会抢先关闭此连接。
            lock.acquire()
        try:
            yield conn
        finally:
            lock.release()

    def close(self) -> None:
        with self._all_lock:
            self._generation += 1
            connections, self._all = self._all, []
        # 每连接独立锁只覆盖该连接的读操作，不会把并发查询全局串行化。
        for conn, lock in connections:
            with lock:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
        with self._connection() as conn:
            cur = conn.execute(sql, tuple(params))
            try:
                return [dict(row) for row in cur.fetchall()]
            finally:
                cur.close()

    def query_one(self, sql: str, params: Iterable[Any] = ()) -> dict[str, Any] | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    # ---------- 广告主页 ----------
    def list_advertisers(self, limit: int = 100) -> list[dict[str, Any]]:
        return self.query(
            "SELECT advertiser_id, name, industry, region, plan, monthly_budget, "
            "spend_30d, roas, last_contact_date FROM advertisers "
            "ORDER BY spend_30d DESC LIMIT ?",
            (limit,),
        )

    def get_advertiser(self, advertiser_id: str) -> dict[str, Any] | None:
        return self.query_one(
            "SELECT * FROM advertisers WHERE advertiser_id = ?", (advertiser_id,)
        )

    def get_campaigns(self, advertiser_id: str) -> list[dict[str, Any]]:
        return self.query(
            "SELECT * FROM campaigns WHERE advertiser_id = ? ORDER BY spend_30d DESC",
            (advertiser_id,),
        )

    def get_metrics(self, advertiser_id: str, limit: int = 3) -> list[dict[str, Any]]:
        rows = self.query(
            "SELECT * FROM metrics WHERE advertiser_id = ? ORDER BY month DESC LIMIT ?",
            (advertiser_id, limit),
        )
        return list(reversed(rows))

    def get_interactions(self, advertiser_id: str, limit: int = 5) -> list[dict[str, Any]]:
        return self.query(
            "SELECT * FROM interactions WHERE advertiser_id = ? "
            "ORDER BY date DESC LIMIT ?",
            (advertiser_id, limit),
        )

    def find_by_industry(self, industry: str, limit: int = 5) -> list[dict[str, Any]]:
        return self.query(
            "SELECT advertiser_id, name, industry, plan, spend_30d, roas, cvr "
            "FROM advertisers WHERE industry = ? ORDER BY roas DESC LIMIT ?",
            (industry, limit),
        )

    def search_advertisers(self, keyword: str, limit: int = 5) -> list[dict[str, Any]]:
        like = f"%{keyword}%"
        return self.query(
            "SELECT advertiser_id, name, industry, region, spend_30d FROM advertisers "
            "WHERE name LIKE ? OR industry LIKE ? OR region LIKE ? "
            "ORDER BY spend_30d DESC LIMIT ?",
            (like, like, like, limit),
        )

    # ---------- 批量预取（消除 N+1）----------
    def bulk_related(self, metrics_limit: int = 3, interactions_limit: int = 5) -> dict[str, dict[str, Any]]:
        """一次取回全部客户的档案/计划/月度指标/跟进，按 advertiser_id 分组。

        批量商机名单原来对每个客户跑 4 条 SQL（get_advertiser/campaigns/metrics/
        interactions），42 个客户就是 168 条查询。这里用 4 条全表查询 + 内存分组
        替代，查询次数从 O(N) 降到 O(1)。

        分组内顺序刻意与单客户查询保持一致：
        - advertisers：`SELECT *` 全字段，与 get_advertiser 相同；
        - campaigns：`ORDER BY spend_30d DESC`，SQLite 对同分值的行序与单独查询一致；
        - metrics：取每个客户 `month DESC` 的前 3 条，再 reversed（与 get_metrics 相同）；
        - interactions：取每个客户 `date DESC` 的前 5 条。
        调用方仍可用 `build_evidence(..., prefetched=...)` 走原路径，单客户不受影响。
        """
        grouped: dict[str, dict[str, Any]] = {}

        def bucket(adv_id: str) -> dict[str, Any]:
            return grouped.setdefault(adv_id, {
                "advertiser": None, "campaigns": [], "metrics": [], "interactions": [],
            })

        for row in self.query("SELECT * FROM advertisers"):
            bucket(row["advertiser_id"])["advertiser"] = row
        for row in self.query("SELECT * FROM campaigns ORDER BY spend_30d DESC"):
            bucket(row["advertiser_id"])["campaigns"].append(row)
        for row in self.query("SELECT * FROM metrics ORDER BY month DESC"):
            group = bucket(row["advertiser_id"])["metrics"]
            if len(group) < metrics_limit:
                group.append(row)
        for group in grouped.values():
            group["metrics"].reverse()  # 与 get_metrics 的 reversed(rows) 一致
        for row in self.query("SELECT * FROM interactions ORDER BY date DESC"):
            group = bucket(row["advertiser_id"])["interactions"]
            if len(group) < interactions_limit:
                group.append(row)
        return grouped


def open_store(db_path: str) -> CRMStore:
    return CRMStore(db_path)
