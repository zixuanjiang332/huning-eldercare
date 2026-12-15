"""Grounded digital-life answers. Only the current question and public cards leave the device."""
import json
import os
from typing import Literal

from openai import OpenAI, APIConnectionError, APIStatusError, APITimeoutError
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.digital_help_config import ALIASES, ENDPOINT, MODEL, PARAMETERS, PROMPT, TIMEOUT

ERROR_TEXT = {
    "unconfigured": "资料问答尚未连接模型。您可以保留问题稍后重试，也可以先向现场工作人员核对。",
    "timeout": "这次等候超时。问题已保留，您可以重试或先向现场工作人员核对。",
    "refused": "模型未能回答这次提问。您可以换个说法，或向现场工作人员核对。",
    "invalid_output": "这次回答或来源没有通过核对。请稍后重试，或向现场工作人员确认。",
    "connection_failed": "暂时连不上资料问答服务。请稍后重试，或向现场工作人员核对。",
    "provider_error": "资料问答服务暂时不可用。请稍后重试，或向现场工作人员核对。",
}

class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    status: Literal["answered", "needs_information", "insufficient_evidence", "out_of_scope"]
    answer: str = Field(min_length=1, max_length=180)
    citations: list[str] = Field(max_length=3)

def validate_answer(raw: str, hits: list[dict], mode: str) -> Answer:
    answer = Answer.model_validate_json(raw)
    allowed = {card["card_id"] for card in hits} if mode == "rag" else set()
    if len(set(answer.citations)) != len(answer.citations) or not set(answer.citations) <= allowed:
        raise ValueError("引用不在本次检索资料中或重复")
    if mode == "rag" and answer.status == "answered" and not answer.citations:
        raise ValueError("基于资料回答必须有有效引用")
    if answer.status != "answered" and answer.citations:
        raise ValueError("追问、拒答或资料不足不得伪造引用")
    return answer

def search_text(question: str) -> str:
    extra = [keyword for keyword, aliases in ALIASES.items() if any(term in question for term in aliases)]
    return " ".join([question, *extra])

def client_from_environment():
    endpoint = os.environ.get("HUNING_LLM_BASE_URL", "").rstrip("/")
    model = os.environ.get("HUNING_LLM_MODEL", MODEL)
    key = os.environ.get("HUNING_LLM_API_KEY", "")
    if endpoint != ENDPOINT or not key or model != MODEL:
        return None
    return OpenAI(api_key=key, base_url=endpoint, timeout=TIMEOUT, max_retries=0)

def generate(client, model, question, cards):
    if model != MODEL or not question.strip() or len(question) > 1000:
        raise ValueError("模型或问题输入不符合配置")
    material = [{k: getattr(card,k) for k in ("card_id","title","content","limitations")} for card in cards]
    messages = [{"role":"system", "content":PROMPT}, {"role":"user", "content":json.dumps(
        {"question":question,"retrieved_material":material}, ensure_ascii=False, separators=(",",":"))}]
    error, raw, usage, actual_model = None, None, {}, None
    answer = None
    if client is None:
        error = "unconfigured"
    else:
        try:
            response = client.chat.completions.create(model=model, messages=messages, **PARAMETERS)
            actual_model = response.model
            usage = response.usage.model_dump() if response.usage else {}
            choice = response.choices[0]
            raw = choice.message.content or ""
            if getattr(choice.message, "refusal", None) or choice.finish_reason == "content_filter":
                error = "refused"
            elif choice.finish_reason != "stop":
                error = "invalid_output"
            else:
                answer = validate_answer(raw, material, "rag").model_dump()
        except APITimeoutError:
            error = "timeout"
        except APIConnectionError:
            error = "connection_failed"
        except APIStatusError:
            error = "provider_error"
        except (ValidationError, ValueError, IndexError):
            error = "invalid_output"
    if error:
        answer = {"status":"unavailable","answer":ERROR_TEXT[error],"citations":[]}
    return {"answer":answer,"usage":usage,"error":error,"raw":raw,"response_model":actual_model}
