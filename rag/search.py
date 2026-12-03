"""Linux 手册检索接口，供业务入口和开发工具共同使用。"""

from .chunking import VERSION, distinct_matches

MAX_QUERY_LENGTH = 4096


def validate_query(query):
    if not isinstance(query, str) or not query.strip() or len(query) > MAX_QUERY_LENGTH:
        raise ValueError("查询必须为 1 至 4096 字符的非空字符串")


def search_linux_manual(query, embedding, store, limit=5, documents=None):
    """检索块和来源；异常表示服务不可用或响应无效。"""
    validate_query(query)
    if not 1 <= limit <= 50:
        raise ValueError("检索条数必须在 1 至 50 之间")
    vector = embedding.embed([query])[0]
    matches = search_manual_vector(vector, store, limit)
    if documents is not None:
        matches += documents.search_documents(vector, limit)
    return bound_joint_evidence(matches)


def bound_joint_evidence(matches):
    """混合证据限制在60 KiB；保留各路顺序，并为首条文档证据预留空间。"""
    first_document = next((match for match in matches if match.get("document_type")), None)
    if first_document is None or not any(not match.get("document_type") for match in matches):
        return matches
    reserve = len((first_document["source"] + first_document["text"]).encode()) + 16
    remaining = 60 * 1024
    selected = []
    for match in matches:
        size = len((match["source"] + match["text"]).encode()) + 16
        available = remaining if match.get("document_type") else remaining - reserve
        if size <= available:
            selected.append(match)
            remaining -= size
            if match.get("document_type"):
                reserve = 0
    return selected


def search_manual_vector(vector, store, limit):
    """查询向量由调用方生成；保持原man排序，不与文档库的余弦分数混排。"""
    store.ensure_collection(len(vector))
    if getattr(store, "retrieval_strategy", "vector") == "context":
        store.prepare_search()
        if getattr(store, "lazy_context", False):
            return store.search_context(vector, limit)
        if store.search_index.multigrain:
            coarse, fine = store.search_multigrain(vector, max(20, limit))
            return store.search_index.select_multigrain(coarse, fine, limit)
        matches = store.search(vector, max(20, limit))
        return store.search_index.select(matches, limit)
    matches = store.search(vector, max(10, limit))
    if matches and matches[0].get("chunking_version") in (VERSION, "entry-v3"):
        return distinct_matches(matches, limit)
    return matches[:limit]
