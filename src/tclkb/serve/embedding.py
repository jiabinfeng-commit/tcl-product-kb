"""Embedding settings API. Credentials stay in existing server configuration."""
from __future__ import annotations
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, ConfigDict
from ..retrieve.model_store import get_model_store, BuildBusyError
from ..config.loader import load_settings


class BudgetInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    token_budget: int = Field(..., strict=True, ge=0, le=10**12)


class ProfileInput(BudgetInput):
    name: str = Field(..., min_length=1, max_length=120, pattern=r'^[A-Za-z0-9][A-Za-z0-9._:/-]*$')
    dimensions: int = Field(1024, strict=True, ge=1, le=8192)


class SelectInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    profile_id: str = Field(..., min_length=1, max_length=100)


router = APIRouter(prefix='/api/embedding')


def _action(fn):
    try:
        fn()
        return get_model_store().state()
    except BuildBusyError:
        raise HTTPException(409, '上一项准备仍在结束，请稍后继续当前模型') from None
    except KeyError:
        raise HTTPException(404, '未找到这个模型配置') from None
    except ValueError:
        raise HTTPException(400, '模型设置无效，请检查名称、维度或用量上限') from None
    except (OSError, RuntimeError):
        raise HTTPException(503, '检索设置暂时无法保存，基本查询仍可使用，请稍后重试') from None


@router.get('')
def state():
    return _action(lambda: None)


@router.post('/profiles')
def add_profile(body: ProfileInput):
    cfg = load_settings().models.embedding
    return _action(lambda: get_model_store().add_profile(
        name=body.name, dimensions=body.dimensions, token_budget=body.token_budget,
        base_url=cfg.base_url, api_key_env=cfg.api_key_env,
        batch_size=cfg.batch_size, timeout=cfg.timeout))


@router.post('/select')
def select(body: SelectInput):
    return _action(lambda: get_model_store().select(body.profile_id))


@router.put('/profiles/{profile_id}/budget')
def update_budget(profile_id: str, body: BudgetInput):
    return _action(lambda: get_model_store().update_budget(profile_id, body.token_budget))


@router.post('/prepare')
def prepare():
    # Only this explicit action may start cloud document embeddings.
    return _action(lambda: get_model_store().resume())


@router.post('/pause')
def pause():
    return _action(lambda: get_model_store().pause())
