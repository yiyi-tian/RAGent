"""文档检索的查询边界。"""

MAX_QUERY_LENGTH = 4096


def validate_query(query):
    if not isinstance(query, str) or not query.strip() or len(query) > MAX_QUERY_LENGTH:
        raise ValueError("查询必须为 1 至 4096 字符的非空字符串")

EMPTY_KNOWLEDGE = (
    "知识库为空。请选择资料下载后导入：\n"
    "The Linux Command Line（命令与 Shell）：https://linuxcommand.org/tlcl.php\n"
    "Debian Reference（系统管理）："
    "https://www.debian.org/doc/manuals/debian-reference/debian-reference.en.pdf\n"
    "也可使用自己的文本型 PDF 或 UTF-8 Markdown。"
    "下载后运行 /docs import ./文件名.pdf。"
)
