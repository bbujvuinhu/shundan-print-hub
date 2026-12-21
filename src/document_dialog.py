"""Local document-agent requests and the safe portion of conversation history."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import re
from uuid import uuid4

from .document_assistant import DocumentResult
from .document_cloud import ApprovedEvidence


@dataclass(frozen=True)
class AgentStep:
    operation: str
    label: str
    scope: str = ""


_REQUESTS: tuple[tuple[str, AgentStep], ...] = (
    (r"帮助|你能做什么|怎么使用", AgentStep("help", "查看帮助")),
    (r"(?:查看|生成)?(?:摘要|汇总|总结)|(?:现在)?处理了多少(?:页|张)?", AgentStep("summary", "查看摘要")),
    (r"(?:查看|打开|显示)(?:识别|文档|处理)?结果", AgentStep("results", "查看文档结果")),
    (r"(?:导入|打开)(?:本地)?(?:文档|文件|PDF|图片)", AgentStep("import", "导入文档")),
    (r"(?:识别|读取|核对)(?:工作台)?(?:已)?(?:勾选|选中|选定)的?(?:面单|运单)",
     AgentStep("scan", "识别勾选面单", "checked")),
    (r"(?:识别|读取|核对)(?:全部|所有)?(?:待处理|未打印|待打印)的?(?:未打印)?(?:面单|运单)",
     AgentStep("scan", "识别待处理面单", "pending")),
    (r"识别面单|识别运单", AgentStep("scan", "识别面单")),
    (r"(?:识别|重读)(?:当前|选中)页|单张快补", AgentStep("quick", "单张快补")),
    (r"(?:应用)?(?:当前)?排序|(?:给)?待打印面单排序|调整待打印顺序", AgentStep("sort", "应用当前排序")),
    (r"撤销(?:上次)?排序|恢复(?:上次)?顺序", AgentStep("undo", "撤销排序")),
    (r"审查(?:选中|当前)页|审核证据|确认外发区域", AgentStep("review", "审查选中页")),
    (r"(?:读取|核对|识别)(?:已)?审查(?:项|区域|证据)|核对单号", AgentStep("read_approved", "读取审查项")),
    (r"(?:查看|显示)(?:审查|核对)结果|这一页读到了什么", AgentStep("reviewed_result", "查看审查结果")),
    (r"(?:停止|取消)(?:任务|识别|处理)", AgentStep("cancel", "停止任务")),
)


def plan_document_request(message: str) -> tuple[AgentStep, ...]:
    """Recognize an operator request in full before starting any operation."""
    parts = re.split(r"(?:\s*(?:然后|接着|再|并且|并|[，,；;])\s*)+", message.strip().strip("。！？?!"))
    if not 1 <= len(parts) <= 4:
        return ()
    steps = []
    for part in parts:
        if not part.strip() and steps:
            continue
        command = re.sub(r"\s+", "", part)
        command = re.sub(r"^(?:请帮我|能否帮我|麻烦帮我|帮我|请|先)+", "", command)
        command = re.sub(r"(?:一下|吧|好吗|可以吗)$", "", command.strip())
        step = next((step for pattern, step in _REQUESTS if re.fullmatch(pattern, command, re.I)), None)
        if step is None:
            return ()
        steps.append(step)
    return tuple(steps)


@dataclass(frozen=True)
class ConversationTurn:
    text: str
    operator: bool = False
    action: str = ""
    retain: bool = True


@dataclass
class DocumentConversation:
    key: str = field(default_factory=lambda: uuid4().hex)
    title: str = "新对话"
    turns: list[ConversationTurn] = field(default_factory=list)
    results: dict[str, DocumentResult] = field(default_factory=dict)
    approved: dict[str, tuple[DocumentResult, ApprovedEvidence]] = field(default_factory=dict)
    latest: dict[str, dict] = field(default_factory=dict)
    steps: list[AgentStep] = field(default_factory=list)
    waiting: str = ""
    sorted_count: int = 0
    scope: str = "checked"
    selected_key: str = ""


def load_conversations(path: Path) -> tuple[dict[str, DocumentConversation], str]:
    conversations = {}
    try:
        from . import vault
        raw = json.loads(vault.active.read(path) if vault.active else path.read_bytes())
        for item in raw["conversations"]:
            key, title = item["key"], item["title"]
            if not re.fullmatch(r"[0-9a-f]{32}", key) or not isinstance(title, str):
                continue
            turns = [ConversationTurn(turn["text"], turn["operator"]) for turn in item["turns"][-80:]
                     if isinstance(turn.get("text"), str) and isinstance(turn.get("operator"), bool)]
            conversations[key] = DocumentConversation(key, title[:30], turns)
        active = raw["active"]
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        active = ""
    if not isinstance(active, str) or active not in conversations:
        active = next(iter(conversations), "")
    return conversations, active


def save_conversations(path: Path, conversations: dict[str, DocumentConversation], active: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    payload = {"active": active, "conversations": [
        {"key": chat.key, "title": chat.title, "turns": [
            {"text": turn.text, "operator": turn.operator} for turn in chat.turns[-80:] if turn.retain
        ]} for chat in conversations.values()
    ]}
    from . import vault
    if vault.active:
        vault.atomic(path, vault.encode(json.dumps(payload).encode(), vault.active.filekey, path.name.encode()), replace=True)
        return
    try:
        temp.write_text(json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8")
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)
