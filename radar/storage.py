"""SQLite 社交雷达动态记录与去重模块."""

import os
import sqlite3
from typing import Optional, Dict, Any, List
from datetime import datetime
from loguru import logger


class RadarStorage:
    """本地 SQLite 数据库管理，用于已爬取动态去重与历史记录."""

    def __init__(self, db_path: str = "data/social_radar.db"):
        self.db_path = db_path
        os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
        self._init_db()

    def _get_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=20.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self):
        """初始化数据表."""
        with self._get_connection() as conn:
            cur = conn.cursor()
            cur.execute("""
            CREATE TABLE IF NOT EXISTS processed_items (
                item_id TEXT PRIMARY KEY,     -- 动态/回答唯一标识
                platform TEXT NOT NULL,       -- 'zhihu', 'x_twitter'
                item_type TEXT NOT NULL,       -- 'moment', 'question_answer', 'tweet'
                title TEXT,
                author TEXT,
                url TEXT,
                value_score INTEGER DEFAULT 0,
                is_notified INTEGER DEFAULT 0,
                core_insight TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """)
            cur.execute("""
            CREATE TABLE IF NOT EXISTS radar_chat_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                item_id TEXT NOT NULL,
                from_user TEXT,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """)
            cur.execute("CREATE INDEX IF NOT EXISTS idx_radar_platform ON processed_items(platform)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_radar_score ON processed_items(value_score)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_radar_created ON processed_items(created_at)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_radar_chat_id ON radar_chat_history(item_id)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_radar_url ON processed_items(url)")
            conn.commit()
            logger.debug(f"[Storage] SQLite 数据库就绪: {self.db_path}")

    def is_processed(self, item_id: str, url: Optional[str] = None) -> bool:
        """检查条目是否已处理过 (支持 item_id 历史别名与 URL 维度精准去重)."""
        if not item_id and not url:
            return False
        with self._get_connection() as conn:
            cur = conn.cursor()

            # 1. 检查 item_id (包含历史版本前缀兼容)
            if item_id:
                candidates = [item_id]
                # 问答 ID 兼容: zhihu_ans_ <-> zhihu_qans_ <-> zhihu_answer_
                if item_id.startswith("zhihu_answer_"):
                    suffix = item_id[len("zhihu_answer_"):]
                    candidates.extend([f"zhihu_ans_{suffix}", f"zhihu_qans_{suffix}"])
                elif item_id.startswith("zhihu_ans_"):
                    suffix = item_id[len("zhihu_ans_"):]
                    candidates.extend([f"zhihu_qans_{suffix}", f"zhihu_answer_{suffix}"])
                elif item_id.startswith("zhihu_qans_"):
                    suffix = item_id[len("zhihu_qans_"):]
                    candidates.extend([f"zhihu_ans_{suffix}", f"zhihu_answer_{suffix}"])
                elif item_id.startswith("zhihu_article_"):
                    suffix = item_id[len("zhihu_article_"):]
                    candidates.extend([f"zhihu_art_{suffix}"])
                elif item_id.startswith("zhihu_art_"):
                    suffix = item_id[len("zhihu_art_"):]
                    candidates.extend([f"zhihu_article_{suffix}"])

                placeholders = ",".join("?" for _ in candidates)
                cur.execute(f"SELECT 1 FROM processed_items WHERE item_id IN ({placeholders}) LIMIT 1", candidates)
                if cur.fetchone() is not None:
                    return True

            # 2. 检查 URL (多关注人点赞同一文章/回答，或同一 URL 历史已记录)
            if url:
                clean_url = url.split("?")[0].rstrip("/")
                cur.execute(
                    """
                    SELECT 1 FROM processed_items
                    WHERE url = ? OR url = ? OR url LIKE ? OR url LIKE ?
                    LIMIT 1
                    """,
                    (url, clean_url, f"{clean_url}?%", f"{clean_url}/?%")
                )
                if cur.fetchone() is not None:
                    return True

            return False
    def record_item(
        self,
        item_id: str,
        platform: str,
        item_type: str,
        title: str,
        author: str,
        url: str,
        value_score: int,
        is_notified: bool,
        core_insight: str = ""
    ):
        """记录已处理的动态."""
        with self._get_connection() as conn:
            cur = conn.cursor()
            cur.execute("""
            INSERT OR REPLACE INTO processed_items
            (item_id, platform, item_type, title, author, url, value_score, is_notified, core_insight, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                item_id,
                platform,
                item_type,
                title,
                author,
                url,
                value_score,
                1 if is_notified else 0,
                core_insight,
                datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            ))
            conn.commit()
    def deduplicate_existing_records(self) -> int:
        """清理历史记录中重复 URL 的冗余行，优先保留已推送(is_notified=1)或评分最高的一条."""
        with self._get_connection() as conn:
            cur = conn.cursor()
            # 保护已产生追问对话的 item_id 不被误删
            cur.execute("SELECT DISTINCT item_id FROM radar_chat_history")
            protected_ids = {r["item_id"] for r in cur.fetchall()}

            cur.execute("""
            SELECT url FROM processed_items
            WHERE url IS NOT NULL AND url != ''
            GROUP BY url
            HAVING count(*) > 1
            """)
            dup_urls = [r["url"] for r in cur.fetchall()]
            if not dup_urls:
                return 0

            deleted_count = 0
            for u in dup_urls:
                # 查出该 URL 的所有记录，优先按 is_notified 降序，value_score 降序，created_at 升序
                cur.execute("""
                SELECT item_id, is_notified, value_score FROM processed_items
                WHERE url = ?
                ORDER BY is_notified DESC, value_score DESC, created_at ASC
                """, (u,))
                rows = cur.fetchall()
                if len(rows) <= 1:
                    continue
                # 如果首选记录在 protected_ids 中，则直接保留；否则检查后续是否有 protected_ids
                keep_id = rows[0]["item_id"]
                remove_ids = [r["item_id"] for r in rows[1:] if r["item_id"] not in protected_ids]
                if not remove_ids:
                    continue
                placeholders = ",".join("?" for _ in remove_ids)
                cur.execute(f"DELETE FROM processed_items WHERE item_id IN ({placeholders})", remove_ids)
                deleted_count += len(remove_ids)

            conn.commit()
            if deleted_count > 0:
                logger.info(f"[Storage] 已清理 {deleted_count} 条历史重复动态记录")
            return deleted_count
    def add_chat_message(self, item_id: str, from_user: str, role: str, content: str):
        """记录动态追问历史."""
        with self._get_connection() as conn:
            cur = conn.cursor()
            cur.execute("""
            INSERT INTO radar_chat_history (item_id, from_user, role, content)
            VALUES (?, ?, ?, ?)
            """, (item_id, from_user, role, content))
            conn.commit()

    def get_chat_history(self, item_id: str, limit: int = 6) -> List[Dict[str, str]]:
        """获取指定动态的追问历史."""
        with self._get_connection() as conn:
            cur = conn.cursor()
            cur.execute("""
            SELECT role, content FROM radar_chat_history
            WHERE item_id = ?
            ORDER BY id DESC
            LIMIT ?
            """, (item_id, limit))
            return [{"role": r["role"], "content": r["content"]} for r in reversed(cur.fetchall())]
