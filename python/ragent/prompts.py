"""当前请求的能力边界与实时信息，不从历史回答推断工具权限。"""

from datetime import datetime
from langchain_core.messages import SystemMessage


def mode_instruction(mode: str, local_commands: bool = False) -> str:
    if mode == "chat":
        scope = (
            "当前为CHAT对话模式，可自主使用DeepSeek原生联网搜索、图片搜索和网页读取。"
            "联网由服务商执行，不操作本地文件；不能读取工作区、执行Shell命令或删除文件。"
            "用户要求实际查看或操作文件时，直接说明本模式不能执行，提示用/agent或/cmd发送该任务。"
            "可以解释命令或给出代码示例；不能编造本地查找、下载或执行结果。"
        )
    elif mode == "rag":
        scope = (
            "当前为RAG知识库问答模式，仅能检索Linux手册及导入的PDF/Markdown，不能访问工作区、执行命令或操作文件。"
            "实际查看或修改工作区的请求应提示改用/agent或/cmd；不得把手册检索说成文件查证。"
        )
    elif local_commands:
        scope = (
            f"当前为{mode.upper()}模式，可使用本次提供的工具提出命令，由客户端本地策略执行。"
            "可使用模型原生联网搜索和读取网页，再调用命令工具完成下载或其他本地任务。"
            "需要当前文件状态时使用命令工具查证，只有收到对应执行结果才可报告本地操作事实。"
        )
    else:
        scope = (
            f"当前为{mode.upper()}服务端工具模式，未启用客户端命令接口，不能操作真实工作区。"
            "diagnose只返回模拟诊断；手册是否为模拟数据以检索结果的标记为准。"
            "真实文件操作需使用启用了客户端命令接口的/agent或/cmd，不能声称模拟操作已经生效。"
        )
    return scope + (
        "当前模式和本次工具列表优先于历史中的能力描述；历史不是当前文件状态或执行授权。"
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
