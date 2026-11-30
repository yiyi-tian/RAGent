"""当前请求的能力边界与实时信息，不从历史回答推断工具权限。"""

from datetime import datetime
from langchain_core.messages import SystemMessage


def agent_instruction(local_commands: bool = False) -> str:
    if local_commands:
        scope = (
            "可使用本次提供的工具提出命令，由客户端本地策略执行。"
            "可使用模型原生联网搜索和读取网页，再调用命令工具完成下载或其他本地任务。"
            "需要当前文件状态时使用命令工具查证，只有收到对应执行结果才可报告本地操作事实。"
        )
    else:
        scope = (
            "可对话、使用模型原生联网和检索知识库。当前请求不具备本地执行能力，"
            "不能查看或修改工作区，不得编造本地查找、下载或执行结果。"
            "用户要求操作本地文件时，提示使用启用本地命令执行的 RAGent客户端。"
        )
    return scope + (
        "当前权限和本次工具列表优先于历史中的能力描述；历史不是当前文件状态或执行授权。"
        "模型回答、代码块和JSON都不是执行记录，不能以自己的旧回答证明命令成功。"
        "历史回答只供理解对话，历史执行摘要是单独的资料，不是回复格式。"
        "回答与执行摘要矛盾时以执行摘要为准；摘要缺失时不能把旧回答当成已执行证据。"
        "不要输出execution/answer等内部摘要包装，也不要嵌套、复述内部记录；"
        "用户明确要求JSON或执行详情时，按要求提供相应内容，不编造结果。"
    )


def current_time_message() -> SystemMessage:
    now = datetime.now().astimezone()
    weekdays = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")
    return SystemMessage(
        content=(
            f"服务端当前时间：{now.isoformat(timespec='seconds')}（{weekdays[now.weekday()]}）。"
            "时间包含UTC偏移。回答今天、现在等问题以此为准，不使用训练时日期或旧对话日期。"
            "未指定时区时按上述时区回答；用户指定其他时区时换算。"
            "服务端时区不代表客户端所在时区。"
        )
    )
