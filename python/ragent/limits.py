"""单次任务的模型调用预算，最后一次保留给收尾。"""

import os


def model_call_limit() -> int:
    value = os.environ.get("RAGENT_MAX_MODEL_CALLS", "8")
    try:
        limit = int(value)
    except ValueError as error:
        raise ValueError("RAGENT_MAX_MODEL_CALLS必须为1至16的整数") from error
    if not 1 <= limit <= 16:
        raise ValueError("RAGENT_MAX_MODEL_CALLS必须为1至16的整数")
    return limit


FINAL_INSTRUCTION = (
    "这是本任务最后一次模型调用，不再提供工具。根据已有证据简洁收尾："
    "说明已完成、未完成及原因，明确实际保存的文件或查到的链接。"
    "证据不足就说明未知，不猜链接、不声称未执行的操作成功，也不提出新的工具调用。"
)
