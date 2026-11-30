"""SocialRadar 单元与集成测试套件."""

import pytest
import os
import sys
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from radar.models import SocialItem, EvaluationResult
from radar.storage import RadarStorage
from radar.llm_evaluator import LLMEvaluator


@pytest.fixture
def temp_storage(tmp_path):
    db_file = str(tmp_path / "test_radar.db")
    return RadarStorage(db_file)


def test_storage_deduplication(temp_storage):
    item_id = "zhihu_test_12345"
    assert not temp_storage.is_processed(item_id)

    temp_storage.record_item(
        item_id=item_id,
        platform="zhihu",
        item_type="question_answer",
        title="存算一体前景",
        author="测试答主",
        url="https://www.zhihu.com/question/123/answer/456",
        value_score=85,
        is_notified=True,
        core_insight="核心技术观点"
    )

    assert temp_storage.is_processed(item_id)


def test_heuristic_evaluator_high_value():
    evaluator = LLMEvaluator(
        base_url="",
        api_key="",
        profile_path="config/user_profile.yaml",
        min_value_score=70,
        enable=False
    )

    high_val_item = SocialItem(
        item_id="test_high_1",
        platform="zhihu",
        item_type="question_answer",
        title="大家对存算一体与CXL近存架构的前景怎么看？",
        author="体系结构专家",
        action="发布了回答",
        url="https://www.zhihu.com/question/123",
        content_snippet="在LLM推理场景下，访存墙瓶颈凸显，CXL近存计算和PIM架构是突破I/O复杂度的关键路径...",
        upvotes=120
    )

    res = evaluator.evaluate(high_val_item)
    assert res.value_score >= 70
    assert res.need_notify
    assert not res.is_noise


def test_heuristic_evaluator_noise():
    evaluator = LLMEvaluator(
        base_url="",
        api_key="",
        profile_path="config/user_profile.yaml",
        min_value_score=70,
        enable=False
    )

    noise_item = SocialItem(
        item_id="test_noise_1",
        platform="zhihu",
        item_type="moment",
        title="八卦：娱乐圈最新大瓜讨论",
        author="娱乐博主",
        action="赞同了回答",
        url="https://www.zhihu.com/question/999",
        content_snippet="今天我们来聊聊某个明星的绯闻八卦...",
        upvotes=5
    )

    res = evaluator.evaluate(noise_item)
    assert res.value_score < 70
    assert not res.need_notify


def test_model_noise_decision_prevents_notification_even_for_a_high_score(monkeypatch):
    evaluator = LLMEvaluator(base_url="http://127.0.0.1:18890/v1", api_key="test-key", min_value_score=70)
    monkeypatch.setattr(evaluator, "_call_chat_completions", lambda *args, **kwargs:
        '{"value_score":95,"is_noise":true,"core_insight":"unsupported claim","value_reason":"not usable evidence","tags":["CXL"]}')
    item = SocialItem(
        item_id="noise-decision", platform="zhihu", item_type="question_answer",
        title="CXL PIM discussion", author="author", action="published",
        url="https://example.com/item", content_snippet="CXL PIM hardware", upvotes=200,
    )
    result = evaluator.evaluate(item)
    assert result.is_noise
    assert result.value_score == 95
    assert not result.need_notify


def test_model_switching_and_status(tmp_path):
    """测试 /llm model 查看状态与模型切换分支."""
    from radar.command_handler import RadarCommandHandler

    class MockEvaluator:
        enable = True
        model = "gemini-3.8-flash"
        base_url = "https://mock.api/v1"
        min_value_score = 70
        def test_model(self, m):
            if m == "good-model":
                return True, "0.3s"
            return False, "503 No Channel"

    class MockService:
        cfg = {"radar": {"quiet_hours": "off"}, "zhihu": {"cookie": ""}, "llm": {"model": "gemini-3.8-flash"}}
        max_days_back = 7
        base_interval_minutes = 20
        jitter_ratio = 0.3
        min_value_score = 70
        evaluator = MockEvaluator()
        storage = RadarStorage(str(tmp_path / "mock.db"))
        monitors = []

    handler = RadarCommandHandler.__new__(RadarCommandHandler)
    handler.service = MockService()
    handler._update_yaml = lambda k, v: None


    # 2. /llm model bad-model 切换失败
    handler.handle_command("/llm model bad-model")
    assert handler.service.evaluator.model == "gemini-3.8-flash"

    # 3. /llm model good-model 切换成功
    handler.handle_command("/llm model good-model")
    assert handler.service.evaluator.model == "good-model"



def test_cookie_hot_update(monkeypatch, tmp_path):
    """测试 /cookie 热更新与验证成功分支 (防止缺少 os 导入等异常)."""
    import requests
    from radar.command_handler import RadarCommandHandler

    class MockResp:
        status_code = 200
        def json(self):
            return {"name": "Bowen"}

    monkeypatch.setattr(requests, "get", lambda *a, **kw: MockResp())

    class MockMonitor:
        cookie = "old"
        class session:
            headers = {"cookie": "old"}
        def get_platform_name(self):
            return "zhihu"

    class MockService:
        cfg = {"zhihu": {"cookie": "old"}}
        monitors = [MockMonitor()]

    handler = RadarCommandHandler(MockService())
    new_cookie = "z_c0=2|1:0|10:1234567890|4:z_c0|80:abcdefghijklmnopqrst; d_c0=12345"
    reply = handler.handle_command(f"/cookie {new_cookie}")
    assert "知乎 Cookie 热更新成功" in reply
    assert "Bowen" in reply
    assert handler.service.cfg["zhihu"]["cookie"] == new_cookie
    assert handler.service.monitors[0].session.headers["cookie"] == new_cookie


def test_storage_url_deduplication(temp_storage):
    """测试基于 URL 的跨 item_id 去重与查询参数规范化."""
    url = "https://zhuanlan.zhihu.com/p/2101761270542243478"
    temp_storage.record_item(
        item_id="zhihu_moment_old_cursor_12345",
        platform="zhihu",
        item_type="moment",
        title="AI Infra 生产难题",
        author="CSDN",
        url=url,
        value_score=80,
        is_notified=True,
        core_insight="生产级 Agent 架构实操"
    )

    # 1. 相同 URL，不同 item_id 应判定为已处理
    assert temp_storage.is_processed("zhihu_art_2101761270542243478", url=url)
    # 2. 带 UTM 参数的 URL 也应判定为已处理
    assert temp_storage.is_processed("zhihu_art_2101761270542243478", url=f"{url}?utm_source=zhihu&utm_medium=social")
    # 3. 未知 URL 应判定为未处理
    assert not temp_storage.is_processed("zhihu_art_99999", url="https://zhuanlan.zhihu.com/p/99999")


def test_storage_prefix_compatibility(temp_storage):
    """测试历史问答前缀 zhihu_qans_ 与新前缀 zhihu_ans_ 互相兼容去重."""
    temp_storage.record_item(
        item_id="zhihu_qans_2101643646",
        platform="zhihu",
        item_type="question_answer",
        title="Kimi K3.1 评测",
        author="Kitt",
        url="https://www.zhihu.com/question/1/answer/2101643646",
        value_score=75,
        is_notified=True
    )

    assert temp_storage.is_processed("zhihu_ans_2101643646")
    assert temp_storage.is_processed("zhihu_answer_2101643646")


def test_storage_deduplicate_existing_records(temp_storage):
    """测试自动清理历史重复 URL 冗余行，优先保留已推送并保护对话记录."""
    url = "https://zhuanlan.zhihu.com/p/dup123"

    # 插入 3 条同一 URL 的旧记录 (模拟以往每次轮询按 moment cursor 写入)
    temp_storage.record_item("zhihu_moment_c1", "zhihu", "moment", "文章", "作者", url, 50, False)
    temp_storage.record_item("zhihu_moment_c2", "zhihu", "moment", "文章", "作者", url, 88, True)
    temp_storage.record_item("zhihu_moment_c3", "zhihu", "moment", "文章", "作者", url, 60, False)

    with temp_storage._get_connection() as conn:
        cur = conn.execute("SELECT count(*) as cnt FROM processed_items WHERE url = ?", (url,))
        assert cur.fetchone()["cnt"] == 3

    deleted = temp_storage.deduplicate_existing_records()
    assert deleted == 2

    with temp_storage._get_connection() as conn:
        cur = conn.execute("SELECT item_id, is_notified, value_score FROM processed_items WHERE url = ?", (url,))
        remaining = cur.fetchall()
        assert len(remaining) == 1
        # 保留的是已推送且最高分那条
        assert remaining[0]["item_id"] == "zhihu_moment_c2"
        assert remaining[0]["is_notified"] == 1


def test_zhihu_moments_actor_aggregation(monkeypatch):
    """测试知乎动态中多个关注人赞同同一文章/回答时的批内去重与行动者聚合."""
    from radar.zhihu_monitor import ZhihuMonitor

    monitor = ZhihuMonitor(cookie="fake_cookie", check_moments=True, check_questions=False)

    fake_moments_data = {
        "data": [
            {
                "id": "cursor_1",
                "action_text": "张三赞同了文章",
                "actor": {"name": "张三"},
                "target": {
                    "type": "article",
                    "id": "707732711",
                    "title": "视采样为优化问题",
                    "author": {"name": "原作者"},
                    "excerpt": "正文摘要...",
                    "voteup_count": 100,
                    "comment_count": 10,
                    "created_time": 1700000000
                }
            },
            {
                "id": "cursor_2",
                "action_text": "李四赞同了文章",
                "actor": {"name": "李四"},
                "target": {
                    "type": "article",
                    "id": "707732711",
                    "title": "视采样为优化问题",
                    "author": {"name": "原作者"},
                    "excerpt": "正文摘要...",
                    "voteup_count": 120,
                    "comment_count": 12,
                    "created_time": 1700000000
                }
            }
        ]
    }

    class MockResp:
        status_code = 200
        def json(self):
            return fake_moments_data

    monkeypatch.setattr(monitor.session, "get", lambda *a, **kw: MockResp())

    items = monitor._fetch_moments(limit=10)
    # 两个关注人点赞同一篇文章，应聚合成 1 条 SocialItem
    assert len(items) == 1
    item = items[0]
    assert item.item_id == "zhihu_art_707732711"
    assert "张三、李四 赞同了文章" in item.action
    assert item.upvotes == 120
    assert item.url == "https://zhuanlan.zhihu.com/p/707732711"


def test_service_deduplication_prevents_repush(tmp_path, monkeypatch):
    """测试服务在同一动态重复到达时（如不同人赞同）完全去重并不重复推送."""
    from radar.service import SocialRadarService
    import yaml

    cfg = {
        "radar": {"db_path": str(tmp_path / "radar.db"), "min_value_score": 70, "quiet_hours": "off"},
        "wechat": {"corp_id": "cid", "agent_id": 1000004, "corp_secret": "sec"},
        "llm": {"enable": False, "min_value_score": 70},
        "zhihu": {"enabled": False},
        "x_twitter": {"enabled": False}
    }
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(yaml.dump(cfg), encoding="utf-8")

    service = SocialRadarService(config_path=str(cfg_file))

    pushed_messages = []
    monkeypatch.setattr(service.notifier, "send_dual_notification", lambda *a, **kw: pushed_messages.append(kw) or True)
    # 模拟评估得分 90 分（满足阈值需推送）
    monkeypatch.setattr(service.evaluator, "evaluate", lambda item: EvaluationResult(
        item_id=item.item_id,
        value_score=90,
        need_notify=True,
        core_insight="核心见解",
        value_reason="深度解析",
        tags=["#架构"]
    ))

    item1 = SocialItem(
        item_id="zhihu_art_98765",
        platform="zhihu",
        item_type="moment",
        title="大模型系统实践",
        author="技术大牛",
        action="张三 赞同了文章",
        url="https://zhuanlan.zhihu.com/p/98765",
        content_snippet="文章正文..."
    )
    service.process_item(item1)
    assert len(pushed_messages) == 1

    # 模拟第二次收到李四点赞同一文章（同一 URL）
    item2 = SocialItem(
        item_id="zhihu_art_98765",
        platform="zhihu",
        item_type="moment",
        title="大模型系统实践",
        author="技术大牛",
        action="李四 赞同了文章",
        url="https://zhuanlan.zhihu.com/p/98765",
        content_snippet="文章正文..."
    )
    service.process_item(item2)
    # 第二次绝对不应再推送！
    assert len(pushed_messages) == 1


def test_llm_model_status_displays_resolved_model_and_direct_effort(monkeypatch, tmp_path):
    """测试 SocialRadar 的 /llm model 与 /status 显示实际生效模型、通道和直连 Effort."""
    from radar.command_handler import RadarCommandHandler

    gw_settings = {
        "backend": "openai-compatible",
        "base_url": "https://api.example.com/v1",
        "default_model": "gemini-4-hydrogen",
        "direct_effort": "medium",
        "agent_effort": "high",
        "models": ["gemini-4-hydrogen", "gemini-3.8-flash"],
    }
    evaluator = LLMEvaluator(
        base_url="http://127.0.0.1:18890/v1",
        api_key="test-key",
        model="default",
        enable=False,
    )
    monkeypatch.setattr(evaluator, "fetch_gateway_settings", lambda: gw_settings)
    monkeypatch.setattr(evaluator, "test_model", lambda m: (True, "0.51s"))

    class DummyService:
        cfg = {"radar": {"quiet_hours": "off"}, "zhihu": {"cookie": ""}, "llm": {"model": "default"}}
        max_days_back = 7
        base_interval_minutes = 20
        jitter_ratio = 0.3
        min_value_score = 70
        storage = RadarStorage(str(tmp_path / "mock2.db"))
        monitors = []

    svc = DummyService()
    svc.evaluator = evaluator
    handler = RadarCommandHandler.__new__(RadarCommandHandler)
    handler.service = svc
    handler._update_yaml = lambda k, v: None

    board = handler.handle_command("/llm model")
    assert "OpenAI 兼容 API (`api.example.com`)" in board
    assert "`gemini-4-hydrogen` (跟随全局 `default`)" in board
    assert "`medium` (直连 `/v1`)" in board
    assert "• `gemini-4-hydrogen` (当前)" in board

    status = handler.handle_command("/status")
    assert "`gemini-4-hydrogen` (跟随全局 `default`)" in status
    assert "Effort: `medium`" in status


def test_llm_failure_retains_item_in_pending_and_auto_retries_on_recovery(tmp_path):
    """测试 SocialRadar 在 LLM 失败时不写入已处理去重库、保留待重试队列，并在恢复后自动补评推送."""
    from radar.service import SocialRadarService
    from radar.models import EvaluationResult

    storage = RadarStorage(str(tmp_path / "retry_radar.db"))
    pushed = []
    alerts = []

    class FlakyEvaluator:
        enable = True
        client = object()
        model = "default"
        last_error = None
        fail = True

        def evaluate(self, item):
            if self.fail:
                self.last_error = "503 upstream down"
                return None
            self.last_error = None
            return EvaluationResult(
                item_id=item.item_id,
                value_score=88,
                need_notify=True,
                core_insight="CXL 池化内存新架构",
                value_reason="强相关前沿架构",
                tags=["#CXL"],
                is_noise=False,
            )

    class DummyNotifier:
        def send_dual_notification(self, **kwargs):
            pushed.append(kwargs["title"])
            return True

        def send_alert(self, **kwargs):
            alerts.append(kwargs["title"])
            return True

    svc = SocialRadarService.__new__(SocialRadarService)
    svc.storage = storage
    svc.evaluator = FlakyEvaluator()
    svc.notifier = DummyNotifier()
    svc.quiet_hours = "off"
    svc.min_value_score = 70
    svc.monitors = []

    item = SocialItem(
        item_id="zhihu_ans_777888",
        platform="zhihu",
        item_type="question_answer",
        title="CXL 内存池化架构权衡",
        author="架构师",
        action="发布了回答",
        url="https://www.zhihu.com/question/1/answer/777888",
        content_snippet="详细推导了带宽与延迟权衡...",
    )

    # 1. LLM 故障：不写入 processed_items、不降级推送、写入 pending_items
    assert svc.process_item(item) == "failed"
    assert not storage.is_processed(item.item_id, url=item.url)
    assert storage.get_pending_count() == 1
    assert len(pushed) == 0
    assert len(alerts) == 1

    # 2. LLM 恢复：自动重试成功、推送通知、落库 processed_items 并清空 pending_items
    svc.evaluator.fail = False
    res = svc.retry_pending_items(force=True)
    assert res["succeeded"] == 1
    assert res["remaining"] == 0
    assert storage.is_processed(item.item_id, url=item.url)
    assert len(pushed) == 1
