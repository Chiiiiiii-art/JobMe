from __future__ import annotations
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple
import requests
from dotenv import load_dotenv

from .models import DimensionScore, Job, ScoredJob
from .rubric import Dimension, RubricConfig, get_corporate_authority_dimension, get_tier_points

load_dotenv(override=True)
logger = logging.getLogger("jobme.jev")


class JevFatalError(RuntimeError):
    """Raised when remote Jev/DeepSeek decision engines fail or return invalid results."""
    pass


def _parse_json_relaxed(content: str) -> dict:
    """Parse JSON from LLM output, repairing missing trailing closing braces if truncated."""
    cleaned = content.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.MULTILINE)
        cleaned = re.sub(r"```\s*$", "", cleaned, flags=re.MULTILINE).strip()
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        m = re.search(r"(\{.*\})", cleaned, re.DOTALL)
        candidate = m.group(1) if m else cleaned
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            # Repair missing trailing '}' when model drops closing brace(s) at end of single-line JSON
            in_str = False
            escaped = False
            depth = 0
            for ch in candidate:
                if escaped:
                    escaped = False
                elif ch == "\\" and in_str:
                    escaped = True
                elif ch == '"':
                    in_str = not in_str
                elif not in_str:
                    if ch == "{":
                        depth += 1
                    elif ch == "}":
                        depth -= 1
            if 0 < depth <= 4:
                return json.loads(candidate + ("}" * depth))
            raise


@dataclass
class JevProvider:
    name: str
    api_key: str
    api_url: str
    model: str
    disabled: bool = False
    disabled_reason: str = ""


class JevClient:
    def __init__(
        self,
        api_key: Optional[str] = None,
        api_url: Optional[str] = None,
        model: Optional[str] = None,
        notifier: Optional[Any] = None,
    ):
        self.notifier = notifier
        self.has_degraded = False
        self._provider_degraded_warned: set = set()
        self.session = requests.Session()

        # Build prioritized provider chain:
        # Priority 1: OpenRouter (paid, fast, typesafe/jev-1.14)
        # Priority 2: TypeSafe native (if configured)
        # Priority 3: DeepSeek structured decision fallback
        self.providers: List[JevProvider] = []

        openrouter_key = os.getenv("OPENROUTER_API_KEY")
        if openrouter_key:
            self.providers.append(
                JevProvider(
                    name="OpenRouter",
                    api_key=openrouter_key,
                    api_url=api_url or "https://openrouter.ai/api/alpha/decisions",
                    model=model or "typesafe/jev-1.14",
                )
            )

        typesafe_key = os.getenv("TYPESAFE_API_KEY") or api_key
        if typesafe_key and not any(p.api_key == typesafe_key for p in self.providers):
            self.providers.append(
                JevProvider(
                    name="TypeSafe",
                    api_key=typesafe_key,
                    api_url=api_url or os.getenv("JEV_API_URL") or "https://api.typesafe.ai/v1/systemone",
                    model=model or os.getenv("JEV_MODEL") or "jev-latest",
                )
            )

        # DeepSeek structured decision fallback
        self.deepseek_key = os.getenv("DEEPSEEK_API_KEY")
        self.deepseek_url = os.getenv("DEEPSEEK_API_URL") or "https://api.deepseek.com"

        active_names = [p.name for p in self.providers]
        if self.deepseek_key:
            active_names.append("DeepSeek-Fallback")
        chain_desc = " -> ".join(active_names) if active_names else "(無可用遠端供應商)"
        logger.info(f"[Jev] 決策引擎啟動，多級容錯鏈: {chain_desc}")

    def _warn_degradation(self, provider_name: str, reason: str) -> None:
        if provider_name not in self._provider_degraded_warned:
            self._provider_degraded_warned.add(provider_name)
            if self.notifier:
                self.notifier.notify_error(
                    title=f"Jev 供應商切換備援 ({provider_name})",
                    error_msg=f"供應商 {provider_name} 額度超限或不可用：{reason}。\n系統已自動無縫切換至備援決策鏈，巡檢持續進行中。",
                    domain="llm_quota",
                )

    def _post_decision(self, payload: dict) -> dict:
        """Try providers in priority order; fail fast with JevFatalError if all remote engines fail."""
        errors: List[str] = []
        failed_primary: Optional[Tuple[str, str]] = None

        for p in self.providers:
            if p.disabled:
                errors.append(f"{p.name}: {p.disabled_reason}")
                continue

            headers = {
                "Authorization": f"Bearer {p.api_key}",
                "Content-Type": "application/json",
            }
            p_payload = dict(payload)
            p_payload["model"] = p.model

            # OpenRouter score questions criteria must be an array (list)
            if "openrouter.ai" in p.api_url:
                q_copy = {}
                for qk, qv in p_payload.get("questions", {}).items():
                    qc = dict(qv)
                    if qc.get("type") == "score" and isinstance(qc.get("criteria"), dict):
                        sorted_items = sorted(qc["criteria"].items(), key=lambda kv: int(kv[0]) if kv[0].isdigit() else kv[0])
                        qc["criteria"] = [val for _, val in sorted_items]
                    q_copy[qk] = qc
                p_payload["questions"] = q_copy

            try:
                for attempt in range(2):
                    try:
                        resp = self.session.post(p.api_url, json=p_payload, headers=headers, timeout=25)
                        if resp.status_code == 200:
                            data = resp.json()
                            if isinstance(data, dict) and "answers" in data:
                                if failed_primary:
                                    self._warn_degradation(*failed_primary)
                                return data
                            errors.append(f"{p.name}: 回應缺少 answers 欄位")
                            break

                        err_text = resp.text
                        is_quota_err = (
                            resp.status_code in (401, 402, 403, 429)
                            or "FreeUsageLimitError" in err_text
                            or "insufficient" in err_text.lower()
                            or "credit" in err_text.lower()
                        )
                        if is_quota_err:
                            p.disabled = True
                            p.disabled_reason = f"HTTP {resp.status_code}: {err_text[:120]}"
                            self.has_degraded = True
                            logger.warning(
                                f"[Jev] 供應商 {p.name} 額度超限或不可用 ({p.disabled_reason})，自動封鎖並切換至下一備援供應商。"
                            )
                            failed_primary = (p.name, p.disabled_reason)
                            errors.append(f"{p.name}: {p.disabled_reason}")
                            break

                        msg = f"HTTP {resp.status_code}: {err_text[:120]}"
                        logger.warning(f"[Jev] 供應商 {p.name} {msg}")
                        if attempt == 0 and resp.status_code in (500, 502, 503, 504):
                            time.sleep(1.5)
                            continue
                        errors.append(f"{p.name}: {msg}")
                        break
                    except (requests.exceptions.RequestException, requests.exceptions.Timeout) as ex:
                        if attempt == 0:
                            time.sleep(1.5)
                            continue
                        logger.warning(f"[Jev] 供應商 {p.name} 連線超時: {ex}")
                        errors.append(f"{p.name}: {ex}")
                        break
            except Exception as e:
                logger.warning(f"[Jev] 供應商 {p.name} 呼叫異常: {e}")
                errors.append(f"{p.name}: {e}")
                continue

        # If all Jev providers fail, attempt DeepSeek structured JSON decision fallback
        if self.deepseek_key:
            try:
                ds_res = self._call_deepseek_decision(payload)
                if ds_res:
                    self.has_degraded = True
                    if not getattr(self, "_deepseek_fallback_warned", False):
                        self._deepseek_fallback_warned = True
                        if self.notifier:
                            self.notifier.notify_error(
                                title="Jev 主決策鏈不可用 (已切換至 DeepSeek 備援)",
                                error_msg="主決策供應商額度超限或未配置，系統已自動降級至 DeepSeek 結構化決策備援。",
                                domain="llm_quota",
                            )
                    return ds_res
                errors.append("DeepSeek: 回應為空或缺少 answers")
            except Exception as ex:
                self.has_degraded = True
                logger.warning(f"[Jev] DeepSeek 結構化決策備援調用失敗: {ex}")
                errors.append(f"DeepSeek: {ex}")

        raise JevFatalError("遠端決策引擎全數失敗: " + ("; ".join(errors) if errors else "未配置任何 API 金鑰"))

    def _call_deepseek_decision(self, payload: dict) -> Optional[dict]:
        if not self.deepseek_key:
            return None

        state_str = payload.get("state", "")
        questions = payload.get("questions", {})
        if not questions:
            return None

        q_descriptions = []
        for q_id, q_info in questions.items():
            q_type = q_info.get("type", "choice")
            instructions = q_info.get("instructions", "")
            criteria = q_info.get("criteria", {})
            if q_type == "score" and isinstance(criteria, list):
                criteria_obj = {str(i): c for i, c in enumerate(criteria)}
                crit_str = json.dumps(criteria_obj, ensure_ascii=False)
            elif isinstance(criteria, (dict, list)):
                crit_str = json.dumps(criteria, ensure_ascii=False)
            else:
                crit_str = str(criteria)
            q_descriptions.append(f"- Question ID: '{q_id}' (Type: {q_type})\n  Instructions: {instructions}\n  Criteria: {crit_str}")

        joined_q = "\n".join(q_descriptions)
        prompt = f"""You are a recruitment decision engine acting as Jev System One.
Given the target position facts and candidate profile below, evaluate each question strictly according to the criteria.

[CONTEXT & TARGET]
{state_str[:6000]}

[QUESTIONS TO EVALUATE]
{joined_q}

Return ONLY a valid single JSON object matching this schema.
For "score" questions, "probabilities" keys MUST be the string indices "0", "1", ... from Criteria.
For "choice" questions, "probabilities" keys MUST match the choice keys from Criteria.
{{
  "answers": {{
    "<question_id>": {{
      "choice": "<best choice or level index>",
      "score": <numeric index or score>,
      "confidence": <float 0.0 to 1.0>,
      "probabilities": {{
        "<choice or level_idx>": <probability 0.0 to 1.0>
      }}
    }}
  }}
}}
"""
        headers = {
            "Authorization": f"Bearer {self.deepseek_key}",
            "Content-Type": "application/json",
        }
        req_body = {
            "model": "deepseek-chat",
            "messages": [{"role": "user", "content": prompt}],
            "response_format": {"type": "json_object"},
            "temperature": 0.0,
        }
        resp = self.session.post(f"{self.deepseek_url}/chat/completions", json=req_body, headers=headers, timeout=20)
        if resp.status_code != 200:
            raise ValueError(f"HTTP {resp.status_code}: {resp.text[:150]}")
        content = resp.json()["choices"][0]["message"]["content"].strip()
        parsed = _parse_json_relaxed(content)
        if not isinstance(parsed, dict) or "answers" not in parsed:
            raise ValueError(f"DeepSeek 回應缺少 answers: {content[:120]}")
        return parsed

    def build_state(self, job: Job, profile_text: str = "") -> str:
        parts = [
            f"【職缺標題】{job.title}",
            f"【公司名稱】{job.company}",
            f"【薪資待遇】{job.salary or '面議'}",
            f"【工作地點】{job.location or '未填'}",
            f"【標籤類別】{', '.join(job.tags) if job.tags else '無'}",
        ]
        if job.description:
            parts.append(f"【工作內容 (JD)】\n{job.description.strip()}")
        if job.requirements:
            parts.append(f"【職缺要求/條件】\n{job.requirements.strip()}")
        if profile_text:
            parts.append(f"【求職者背景/履歷 (Profile)】\n{profile_text.strip()}")

        return "\n\n".join(parts)

    def evaluate_profile_fit(
        self,
        job: Job,
        profile_text: str,
        dry_run: bool = False,
    ) -> Tuple[str, float, dict]:
        """
        Evaluate candidate profile alignment against job description as an independent gatekeeper.
        Returns: (fit_level, confidence, probabilities) where fit_level in ['high', 'medium', 'low', 'unrelated']
        """
        if not profile_text:
            return "high", 1.0, {}

        if dry_run:
            return "medium", 1.0, {"medium": 1.0}

        if not (self.providers or self.deepseek_key):
            raise JevFatalError("未配置任何 Jev 或 DeepSeek 決策金鑰，無法執行 Stage 1 適配度評估。")

        state_parts = [
            f"# JOB EVALUATION TARGET\n- Title: {job.title}\n- Company: {job.company}",
            f"- Location: {job.location}\n- Category/Tags: {', '.join(job.tags) if job.tags else 'N/A'}",
        ]
        if job.description:
            state_parts.append(f"## JOB DESCRIPTION\n{job.description[:4000]}")
        if job.requirements:
            state_parts.append(f"## JOB REQUIREMENTS\n{job.requirements[:3000]}")
        state_parts.append(f"## CANDIDATE BACKGROUND (PROFILE)\n{profile_text}")
        state_str = "\n\n".join(state_parts)

        payload = {
            "model": "typesafe/jev-1.14",
            "state": state_str,
            "questions": {
                "candidate_fit": {
                    "type": "choice",
                    "instructions": "Evaluate the professional alignment between the job requirements/tasks and the applicant's profile. Note: Generic talent pools, open resume intake, or posts lacking specific defined day-to-day job responsibilities must be rated unrelated.",
                    "criteria": {
                        "unrelated": "Completely unrelated to applicant's field of study and skills, OR a generic talent pool/recruitment drive/agency registration lacking specific identifiable job duties and technical requirements.",
                        "low": "Minimal connection, purely administrative or only superficial mention of technology/business without substantive overlap.",
                        "medium": "Transferable domain skills, partial alignment with applicant's technical or business analysis background.",
                        "high": "Direct and strong alignment with applicant's core skills, background, and career direction.",
                    },
                }
            },
        }

        data = self._post_decision(payload)
        ans = data.get("answers", {}).get("candidate_fit", {})
        probs = ans.get("probabilities", {})
        confidence = float(ans.get("confidence", 1.0))
        valid_fits = {"unrelated", "low", "medium", "high"}
        if probs:
            best_choice = str(max(probs.items(), key=lambda kv: float(kv[1]))[0]).lower()
            if best_choice in valid_fits:
                return best_choice, confidence, probs
        choice = str(ans.get("choice") or ans.get("answer") or "").lower()
        if choice in valid_fits:
            return choice, confidence, probs
        raise JevFatalError(f"Stage 1 回傳無效適配度結果: {ans}")

    @staticmethod
    def _map_score_probabilities(dim: Any, ans: dict) -> Tuple[Dict[int, float], int]:
        """Map provider probability dict (by index, point value, or criterion label) to level indices."""
        probs_dict = ans.get("probabilities") or {}
        n = len(dim.level_points)
        parsed_probs: Dict[int, float] = {i: 0.0 for i in range(n)}

        if isinstance(probs_dict, dict) and probs_dict:
            str_keys = {str(k).strip(): float(v) for k, v in probs_dict.items()}
            if all(k.isdigit() and 0 <= int(k) < n for k in str_keys):
                for k, v in str_keys.items():
                    parsed_probs[int(k)] = v
            else:
                # Match point keys (e.g. "15", "20", "25") or criterion title strings
                pt_map = {}
                for i, pts in enumerate(dim.level_points):
                    pt_map[str(pts)] = i
                    if pts == int(pts):
                        pt_map[str(int(pts))] = i

                if any(k in pt_map for k in str_keys):
                    for k, v in str_keys.items():
                        if k in pt_map:
                            parsed_probs[pt_map[k]] += v
                else:
                    crit_titles = [
                        c.split(":", 1)[0].split("(", 1)[0].strip().lower()
                        for c in dim.criteria
                    ]
                    for k, v in str_keys.items():
                        kl = k.split("(", 1)[0].strip().lower()
                        for i, ct in enumerate(crit_titles):
                            if kl and (kl == ct or kl in ct or ct in kl):
                                parsed_probs[i] += v
                                break

        best_idx = max(range(n), key=lambda i: parsed_probs[i]) if n else 0
        best_prob = parsed_probs.get(best_idx, 0.0)

        if best_prob <= 0.0 and n:
            choice_str = str(ans.get("choice") or "").split("(", 1)[0].strip().lower()
            if choice_str:
                for i, c in enumerate(dim.criteria):
                    ct = c.split(":", 1)[0].split("(", 1)[0].strip().lower()
                    if choice_str == ct or choice_str in ct or ct in choice_str:
                        parsed_probs[i] = 1.0
                        return parsed_probs, i
            raise JevFatalError(f"維度 '{dim.name}' 回傳無法映射的機率分佈: {ans}")

        return parsed_probs, best_idx

    def evaluate_job(
        self,
        job: Job,
        config: RubricConfig,
        state: str = "",
        dry_run: bool = False,
        company_profile: Optional[Any] = None,
        profile_fit: Optional[str] = None,
    ) -> ScoredJob:
        if not state:
            state = self.build_state(job)

        # 1. Deterministic Corporate Authority evaluation from company tier
        auth_dim = get_corporate_authority_dimension(config)
        auth_dim_score: Optional[DimensionScore] = None
        other_dims = [d for d in config.dimensions if auth_dim is None or d.id != auth_dim.id]

        if auth_dim:
            tier_str = "Tier 3"
            if company_profile and hasattr(company_profile, "tier"):
                tier_str = company_profile.tier
            else:
                state_lower = state.lower()
                if "tier classification: tier 1" in state_lower or "tier 1" in job.company.lower():
                    tier_str = "Tier 1"
                elif "tier classification: tier 2" in state_lower or "tier 2" in job.company.lower():
                    tier_str = "Tier 2"
                elif "tier classification: tier 4" in state_lower or "tier 4" in job.company.lower():
                    tier_str = "Tier 4"
                elif "tier classification: tier 3" in state_lower or "tier 3" in job.company.lower():
                    tier_str = "Tier 3"

            tier_points = get_tier_points(config)
            score = tier_points.get(tier_str, 15.0)
            levels = auth_dim.level_points
            matched_idx = levels.index(score) if score in levels else 0

            auth_dim_score = DimensionScore(
                name=auth_dim.name,
                max_points=auth_dim.max_points,
                score=score,
                confidence=1.0,
                probabilities={matched_idx: 1.0},
                level_points=levels,
            )

        # 2. Evaluate remaining dimensions via decision providers
        evaluated_other_scores: Dict[str, DimensionScore] = {}

        if dry_run:
            for dim in other_dims:
                evaluated_other_scores[dim.id] = DimensionScore(
                    name=dim.name,
                    max_points=dim.max_points,
                    score=0.0,
                    confidence=1.0,
                    probabilities={0: 1.0},
                    level_points=dim.level_points,
                )
        elif not other_dims:
            evaluated_other_scores = {}
        else:
            if not (self.providers or self.deepseek_key):
                raise JevFatalError("未配置任何 Jev 或 DeepSeek 決策金鑰，無法執行 Stage 2 評分。")

            questions: Dict[str, Any] = {}
            for dim in other_dims:
                dim_prompt = dim.name_en or dim.name
                questions[dim.id] = {
                    "type": "score",
                    "instructions": f"Rate the position on '{dim_prompt}' according to the provided level criteria.",
                    "criteria": dim.criteria,
                }

            payload = {
                "model": "typesafe/jev-1.14",
                "state": state,
                "questions": questions,
            }

            data = self._post_decision(payload)
            answers = data.get("answers", {})
            for dim in other_dims:
                ans = answers.get(dim.id)
                if not isinstance(ans, dict):
                    raise JevFatalError(f"決策回應缺少維度 '{dim.id}' ({dim.name}) 結果: {answers}")
                confidence = float(ans.get("confidence", 1.0))
                parsed_probs, best_idx = self._map_score_probabilities(dim, ans)
                discrete_score = dim.level_points[best_idx] if dim.level_points else 0.0

                evaluated_other_scores[dim.id] = DimensionScore(
                    name=dim.name,
                    max_points=dim.max_points,
                    score=discrete_score,
                    confidence=confidence,
                    probabilities=parsed_probs,
                    level_points=dim.level_points,
                )

        # 3. Assemble all dimensions in rubric definition order
        dim_scores: List[DimensionScore] = []
        total_score = 0.0
        for dim in config.dimensions:
            if auth_dim and dim.id == auth_dim.id and auth_dim_score:
                dim_scores.append(auth_dim_score)
                total_score += auth_dim_score.score
            elif dim.id in evaluated_other_scores:
                ds = evaluated_other_scores[dim.id]
                dim_scores.append(ds)
                total_score += ds.score

        return ScoredJob(
            job=job,
            total_score=total_score,
            is_qualified=(total_score >= config.notify_threshold),
            dimension_scores=dim_scores,
            profile_fit=profile_fit,
        )
