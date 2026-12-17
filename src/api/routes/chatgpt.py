"""Admin controls for the ChatGPT item-analysis provider. OAuth only runs in the CLI."""
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from src.services import chatgpt_auth as auth, chatgpt_inference as inference, chatgpt_policy as policy

router = APIRouter(prefix="/chatgpt", tags=["settings"])

_MESSAGES = {
    "plan_active": "请先切换到 API 模式再断开账号。",
    "plan_skip": "请先关闭跳过 AI 分析并保存。",
    "plan_test_first": "启用或更换模型前，请先完成当前授权下的模型测试。",
    "plan_busy": "商品分析正在运行，请稍后再试。",
    "plan_limit": "ChatGPT 额度或速率受限，请检查套餐用量。",
    "plan_paused": "当前处于用量或服务保护期，请稍后再试。",
    "plan_daily_limit": "今日请求次数已达上限。",
    "plan_denied": "当前账号或工作区未允许此操作。",
    "plan_changed": "模型或授权已变化，请刷新后再试。",
    "plan_invalid": "请检查模型名称和每日请求上限。",
    "plan_invalid_result": "模型未按要求返回有效的图文分析结果。",
    "plan_unavailable": "暂时无法连接 ChatGPT，请稍后重试。",
    "plan_rejected": "请求未获接受，请确认所选模型支持图文输入。",
    "plan_storage": "无法读取本地模型配置，请检查数据目录。",
    "chatgpt_auth_required": "请在本机完成 ChatGPT 登录授权。",
    "chatgpt_consent_required": "请重新授权并允许使用 ChatGPT 套餐。",
    "chatgpt_auth_storage": "凭据目录不可用，请检查权限。",
    "chatgpt_auth_unavailable": "暂时无法连接授权服务，请稍后再试。",
}


class Probe(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    model: str = Field(min_length=1, max_length=128)


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    provider: Literal["api", "chatgpt"]
    model: str = Field(max_length=128)
    daily_limit: int = Field(ge=1, le=1000)


def _safe(operation, *args):
    try:
        return operation(*args)
    except (policy.PlanError, auth.ChatGPTAuthError) as error:
        code = error.code if isinstance(error, auth.ChatGPTAuthError) else str(error)
        status = 429 if code in ("plan_limit", "plan_paused", "plan_daily_limit") else 409
        raise HTTPException(status, _MESSAGES.get(code, "授权或推理未完成，请检查授权和模型。")) from None
    except Exception:
        raise HTTPException(502, "ChatGPT 服务暂时不可用。") from None


@router.get("")
def get_status():
    return _safe(policy.status)


@router.put("")
def configure(settings: Config):
    return _safe(policy.configure, settings.provider, settings.model, settings.daily_limit)


@router.get("/models")
def get_models():
    return {"models": _safe(inference.models)}


@router.post("/test")
def test(payload: Probe):
    _safe(inference.probe, payload.model)
    return {"ok": True}


@router.post("/disconnect")
def disconnect(request: Request):
    if request.headers.get("X-Goofish-Action") != "disconnect":
        raise HTTPException(403, "请从管理面板确认断开。")
    return {"revoked": _safe(policy.disconnect)}
