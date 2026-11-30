"""大语言模型内容价值深度评估与智能降噪过滤 Agent."""

import re
import json
import os
from urllib.parse import urlparse
import yaml
import httpx
from typing import Dict, Any, List, Optional
from openai import OpenAI
from loguru import logger

from .models import SocialItem, EvaluationResult


def _gateway_root_url(base_url: str) -> str:
    root = (base_url or "").strip().rstrip("/")
    for suffix in ("/agent/v1", "/v1"):
        if root.endswith(suffix):
            return root[: -len(suffix)]
    return root


def _format_channel_label(backend: Optional[str], upstream_base_url: str = "") -> str:
    if backend == "openai-compatible":
        host = urlparse(upstream_base_url).netloc if upstream_base_url else ""
        return f"OpenAI 兼容 API (`{host}`)" if host else "OpenAI 兼容 API"
    if backend == "antigravity":
        return "Antigravity OAuth"
    return "共享网关 (未读取到上游通道)"


def _format_model_display(configured_model: str, effective_model: str, gateway_default_model: Optional[str]) -> str:
    if configured_model == "default":
        if effective_model and effective_model != "default":
            return f"`{effective_model}` (跟随全局 `default`)"
        return "`default` (未解析到全局默认模型)"
    if gateway_default_model:
        if effective_model == gateway_default_model:
            return f"`{effective_model}` (独立指定，与全局默认一致)"
        return f"`{effective_model}` (独立指定，全局默认: `{gateway_default_model}`)"
    return f"`{effective_model}`"


class LLMEvaluator:
    """基于大模型的内容价值甄别器 (识别体系结构/芯片/软硬件深度前沿，过滤口水娱乐帖)."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str = "default",
        temperature: float = 0.2,
        proxy: Optional[str] = None,
        profile_path: str = "config/user_profile.yaml",
        min_value_score: int = 70,
        enable: bool = True
    ):
        api_key = os.environ.get("LLM_GATEWAY_KEY") or api_key
        self.enable = enable and bool(api_key) and api_key != "YOUR_LLM_API_KEY"
        self.model = model
        self.temperature = temperature
        self.min_value_score = min_value_score
        self.profile = self._load_profile(profile_path)

        self.base_url = base_url
        self.api_key = api_key
        self.proxy = proxy
        self.client: Optional[OpenAI] = None
        self.last_error: Optional[str] = None
        self.last_resolved_model: Optional[str] = None

        if self.enable:
            self.client = OpenAI(
                base_url=base_url, api_key=api_key, max_retries=0,
                http_client=httpx.Client(timeout=50.0, proxy=proxy, trust_env=False),
            )
            logger.info(f"[Evaluator] 共享网关直接请求引擎就绪 (模型: {model})")
        else:
            logger.warning("[Evaluator] LLM 引擎停用或未配置 API Key，将采用规则降级评估")

    def _call_chat_completions(self, messages: List[Dict[str, str]], response_format: Optional[Dict[str, str]] = None) -> str:
        """实时评估直接请求共享网关，不启动 agent 或切换账号."""
        if not self.client:
            raise RuntimeError("LLM 未启用")
        kwargs = {"model": self.model, "messages": messages, "temperature": self.temperature}
        if response_format:
            kwargs["response_format"] = response_format
        response = self.client.chat.completions.create(**kwargs)
        resolved = getattr(response, "model", None)
        if resolved:
            self.last_resolved_model = str(resolved)
        content = response.choices[0].message.content or ""
        if not content.strip():
            raise RuntimeError("模型未返回有效回答")
        return content

    def available_models(self) -> List[str]:
        if not self.client:
            return []
        return sorted(model.id for model in self.client.models.list().data)

    def fetch_gateway_settings(self) -> Optional[Dict[str, Any]]:
        """读取本机共享网关的当前通道、全局默认模型与推理深度配置."""
        root = _gateway_root_url(self.base_url)
        if not root or not self.api_key:
            return None
        try:
            with httpx.Client(timeout=5.0, trust_env=False) as client:
                resp = client.get(f"{root}/settings", headers={"Authorization": f"Bearer {self.api_key}"})
            if resp.status_code == 200:
                payload = resp.json()
                settings = payload.get("settings") if isinstance(payload, dict) else None
                if isinstance(settings, dict):
                    return settings
        except Exception as error:
            logger.debug(f"[Evaluator] 读取共享网关配置失败: {error}")
        return None

    def get_runtime_model_info(self, configured_model: Optional[str] = None, gateway_settings: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """解析实际生效模型、上游通道与直连推理深度 (Effort)."""
        cfg_model = (configured_model if configured_model is not None else self.model or "default").strip() or "default"
        gw = gateway_settings if gateway_settings is not None else self.fetch_gateway_settings()
        gw_default = (gw.get("default_model") or "").strip() if isinstance(gw, dict) else ""
        gw_default_opt = gw_default or None
        follows_default = cfg_model == "default"
        effective_model = (gw_default_opt or self.last_resolved_model or "default") if follows_default else cfg_model
        backend = gw.get("backend") if isinstance(gw, dict) else None
        upstream_base_url = str(gw.get("base_url") or "") if isinstance(gw, dict) else ""
        direct_effort = str(gw.get("direct_effort") or "low") if isinstance(gw, dict) else None
        agent_effort = str(gw.get("agent_effort") or "high") if isinstance(gw, dict) else None
        models: List[str] = []
        if isinstance(gw, dict) and isinstance(gw.get("models"), list) and gw["models"]:
            models = sorted(str(m) for m in set(gw["models"]))
        return {
            "configured_model": cfg_model,
            "effective_model": effective_model,
            "gateway_default_model": gw_default_opt,
            "follows_default": follows_default,
            "backend": backend,
            "upstream_base_url": upstream_base_url,
            "channel_label": _format_channel_label(backend, upstream_base_url),
            "direct_effort": direct_effort,
            "agent_effort": agent_effort,
            "model_display": _format_model_display(cfg_model, effective_model, gw_default_opt),
            "effort_display": f"`{direct_effort}` (直连 `/v1`)" if direct_effort else "未知 (网关未返回)",
            "effort_short": f"Effort: `{direct_effort}`" if direct_effort else "Effort: 未知",
            "route_display": f"`{self.base_url}` (直连)",
            "models": models,
        }

    def test_model(self, model_name: str) -> tuple[bool, str]:
        if not self.client:
            return False, "LLM 未启用或未配置网关凭据"
        import time
        start = time.monotonic()
        try:
            response = self.client.chat.completions.create(
                model=model_name, messages=[{"role": "user", "content": "Reply OK"}],
                max_tokens=16, timeout=30.0,
            )
            resolved = getattr(response, "model", None)
            if resolved:
                self.last_resolved_model = str(resolved)
            if response.choices[0].message.content:
                return True, f"{time.monotonic() - start:.2f}s"
            return False, "模型未返回回答"
        except Exception as error:
            return False, str(error)[:160]

    def _load_profile(self, path: str) -> Dict[str, Any]:
        try:
            with open(path, "r", encoding="utf-8") as f:
                return yaml.safe_load(f) or {}
        except Exception as e:
            logger.warning(f"[Evaluator] 加载用户画像失败 ({path}): {e}")
            return {}

    def evaluate(self, item: SocialItem) -> Optional[EvaluationResult]:
        """对动态或回答进行多维度价值评测与降噪.

        - 已启用大模型时：调用大模型评估；失败时返回 None（由调用方保留至待重试队列），不降级覆盖去重记录。
        - 未启用大模型时：使用本地规则启发式评分。
        """
        if self.enable and self.client:
            return self._evaluate_with_llm(item)

        self.last_error = None
        return self._heuristic_evaluate(item)

    def _evaluate_with_llm(self, item: SocialItem) -> Optional[EvaluationResult]:
        targets_desc = "\n".join([f"- {t}" for t in self.profile.get("target_topics", [])])
        keywords_desc = ", ".join(self.profile.get("keywords", []))
        excludes_desc = "\n".join([f"- {e}" for e in self.profile.get("exclude_patterns", [])])

        system_prompt = f"""你是一位敏锐的计算机体系结构资深研究员与技术雷达首席分析师。
请阅读用户在知乎或社交平台关注的人发布的动态或最新回答，评估其【对当前技术研究者的专业参考价值】，并严格过滤无营养的口水灌水内容。

【用户重点关注的研究领域】
{targets_desc}

【强相关核心技术关键词】
{keywords_desc}

【严厉降噪/一票否决的排除领域】
{excludes_desc}

【评分与判定标准 (0-100分)】:
- 85-100分 (极高价值/必读): 针对体系结构、存算一体(PIM/PNM)、CXL近存、大模型AI加速器芯片、编译器、RISC-V/向量架构有深度推导、真实流片/实测数据或深刻权衡(Trade-off)分析。
- 70-84分 (高价值/推荐): 有明确技术干货、专业行业动态或高质量深度讨论。
- 40-69分 (普通内容): 泛计算机科普、普通新闻转述、常规观点，无需专门打扰。
- 0-39分 (纯噪音/水帖): 影视娱乐八卦、无营养玩梗段子、纯情绪撕逼吐槽。直接标记 is_noise: true。

请严格输出标准 JSON 格式：
{{
  "value_score": 0到100的整数,
  "is_noise": true 或 false,
  "core_insight": "1~2句话精炼提炼作者的核心观点、论据或技术亮点",
  "value_reason": "说明为什么值得关注，或与用户研究方向有何启发",
  "tags": ["#标签1", "#标签2"]
}}"""

        user_prompt = f"""平台: {item.platform}
类型: {item.item_type} ({item.action})
主题/问题: {item.title}
作者/答主: {item.author} (赞同: {item.upvotes})
链接: {item.url}

内容截取:
{item.content_snippet[:3500]}"""

        try:
            raw = self._call_chat_completions(
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt}
                ],
                response_format={"type": "json_object"}
            )
            self.last_error = None
            data = self._parse_json(raw)
            if "value_score" not in data or not isinstance(data.get("tags"), list):
                raise ValueError("模型未返回有效雷达评估 JSON")

            score = int(data.get("value_score", 40))
            is_noise = bool(data.get("is_noise", False))
            need_notify = (score >= self.min_value_score) and not is_noise
            tags = [t if t.startswith("#") else f"#{t}" for t in data.get("tags", [])]

            return EvaluationResult(
                item_id=item.item_id,
                value_score=score,
                need_notify=need_notify,
                core_insight=data.get("core_insight", ""),
                value_reason=data.get("value_reason", ""),
                tags=tags[:3],
                is_noise=is_noise
            )
        except Exception as e:
            self.last_error = str(e)
            logger.error(f"[Evaluator] 大模型评估异常: {e}")
            return None

    def _heuristic_evaluate(self, item: SocialItem) -> EvaluationResult:
        """基于关键词与赞同数的快速规则降级评分."""
        combined = f"{item.title} {item.content_snippet}".lower()
        matched = [kw for kw in self.profile.get("keywords", []) if kw.lower() in combined]

        score = 30
        if matched:
            score += min(len(matched) * 15, 50)
        if item.upvotes > 50:
            score += 15

        need_notify = score >= self.min_value_score
        return EvaluationResult(
            item_id=item.item_id,
            value_score=score,
            need_notify=need_notify,
            core_insight=item.content_snippet[:120] + "...",
            value_reason=f"命中关键词: {', '.join(matched)}" if matched else "常规关注动态",
            tags=matched[:2] if matched else ["#关注动态"],
            is_noise=len(matched) == 0 and score < 40
        )

    def _parse_json(self, text: str) -> Dict[str, Any]:
        text = text.strip()
        m = re.search(r'```(?:json)?\s*([\s\S]*?)\s*```', text)
        if m:
            text = m.group(1).strip()
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            m2 = re.search(r'\{[\s\S]*\}', text)
            if m2:
                try:
                    return json.loads(m2.group(0))
                except Exception:
                    pass
            return {}
