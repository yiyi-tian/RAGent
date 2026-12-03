"""独立文档集合的原子发布与在线查询；man集合不参与发布操作。"""

import hashlib
import os
import re
import uuid

from .documents import VERSION
from .services import Qdrant, ServiceError, request_json

DEFAULT_DOCUMENT_COLLECTION = "linux_documents_v1"


def document_collection() -> str:
    name = os.environ.get("RAGENT_DOCUMENTS_COLLECTION") or DEFAULT_DOCUMENT_COLLECTION
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,60}", name):
        raise ValueError("文档集合别名须为1至60位字母、数字、下划线或横线")
    if name == os.environ.get("RAGENT_QDRANT_COLLECTION", "linux_manual_en_v1"):
        raise ValueError("文档集合不能与man集合同名")
    return name


def configured_document_store(embedding, manual_store):
    return DocumentStore(
        manual_store.base_url,
        document_collection(),
        embedding.model,
        embedding.base_url,
    )


class DocumentStore(Qdrant):
    def __init__(self, base_url, collection, model, embedding_url, timeout=20):
        super().__init__(base_url, collection, model, embedding_url, timeout, strategy="vector")
        self.alias = collection
        self.embedding_url = embedding_url

    def identity(self) -> str:
        value = f"{self.base_url}\n{self.alias}\n{self.embedding_url}\n{self.model}"
        return hashlib.sha256(value.encode()).hexdigest()

    def control(self, method: str, path: str, data=None) -> dict:
        headers = {}
        if os.environ.get("RAGENT_QDRANT_API_KEY"):
            headers["api-key"] = os.environ["RAGENT_QDRANT_API_KEY"]
        result = request_json(method, self.base_url + path, data, headers, self.timeout)
        if result is None or result.get("status") != "ok":
            raise ServiceError("Qdrant文档管理接口返回无效响应")
        return result

    def current(self) -> str | None:
        """尚未导入返回None；接口故障、非法别名或同名普通集合均抛出ServiceError。"""
        name = self.find_generation(self.control("GET", "/aliases"))
        if name is not None:
            return name
        if self._call("GET", allow_missing=True) is not None:
            raise ServiceError("文档逻辑名称已被普通集合占用，不能原子发布")
        return None

    def find_generation(self, result: dict) -> str | None:
        try:
            for item in result["result"]["aliases"]:
                if item["alias_name"] == self.alias:
                    name = item["collection_name"]
                    if (
                        not isinstance(name, str)
                        or re.fullmatch(r"[A-Za-z0-9_-]{1,100}", name) is None
                    ):
                        raise ServiceError("Qdrant文档别名目标格式错误")
                    return name
        except (KeyError, TypeError) as error:
            raise ServiceError("Qdrant别名清单格式错误") from error
        return None

    def generation(self, name: str) -> Qdrant:
        return Qdrant(self.base_url, name, self.model, self.embedding_url, self.timeout)

    def validate(
        self, store: Qdrant, dimension: int | None = None, info: dict | None = None
    ) -> dict:
        if info is None:
            info = store._call("GET")
        try:
            config = info["result"]["config"]
            actual = config["params"]["vectors"]["size"]
            metadata = config["metadata"]
            if (
                metadata["ragent_document_schema"] != VERSION
                or metadata["ragent_document_alias"] != self.alias
                or metadata.get("ragent_manual_scope")
            ):
                raise ServiceError("目标不是由本工具维护的文档集合")
            store._validate_collection(info, actual if dimension is None else dimension)
        except (KeyError, TypeError) as error:
            raise ServiceError("文档集合元数据格式错误") from error
        return info

    def inventory(self, name: str | None) -> dict:
        if name is None:
            return {}
        store = self.generation(name)
        self.validate(store)
        documents = {}
        for point in self.scroll(store, vectors=False):
            payload = point["payload"]
            source = payload["source_path"]
            revision = payload["document_revision"]
            if source in documents and documents[source] != revision:
                raise ServiceError("文档集合含有混合版本")
            documents[source] = revision
        return documents

    def scroll(self, store: Qdrant, *, vectors: bool):
        offset = None
        seen = set()
        while True:
            body = {"limit": 128, "with_payload": True, "with_vector": vectors}
            if offset is not None:
                body["offset"] = offset
            response = store._call("POST", "/points/scroll", body)
            try:
                result = response["result"]
                for point in result["points"]:
                    validate_document_payload(point["payload"])
                    if str(point["id"]) != point["payload"]["chunk_id"]:
                        raise ValueError("文档点ID与分块标识不一致")
                    yield point
                offset = result["next_page_offset"]
                if offset is None:
                    return
                marker = str(offset)
                if marker in seen:
                    raise ValueError("重复分页游标")
                seen.add(marker)
            except (KeyError, TypeError, ValueError) as error:
                raise ServiceError("文档集合分页内容错误") from error

    def search_documents(self, vector, limit=5) -> list[dict]:
        # 每次解析别名并固定物理集合，避免发布切换期间混用两代数据。
        name = self.current()
        if name is None:
            return []
        store = self.generation(name)
        self.validate(store, len(vector))
        return self.select_matches(store.search(vector, max(10, limit)), limit)

    @staticmethod
    def select_matches(matches, limit):
        result = []
        seen = set()
        for match in matches:
            validate_document_payload(match)
            key = (match["document_id"], match["text"])
            if key in seen:
                continue
            seen.add(key)
            result.append(match)
            if len(result) == limit:
                break
        return result

    def check_ready(self):
        info = self._call("GET", allow_missing=True, timeout=2)
        if info is not None:
            self.validate(self, info=info)

    def publish(self, name: str, previous: str | None):
        if self.current() != previous:
            raise ServiceError("文档库已被其他导入进程更新，本次未发布")
        actions = []
        if previous is not None:
            actions.append({"delete_alias": {"alias_name": self.alias}})
        actions.append({"create_alias": {"alias_name": self.alias, "collection_name": name}})
        self.control("POST", "/collections/aliases", {"actions": actions})

    def new_name(self) -> str:
        return self.alias + "_" + uuid.uuid4().hex


def validate_document_payload(payload: dict):
    if not isinstance(payload, dict):
        raise ValueError("文档分块不是对象")
    for key in (
        "source",
        "source_path",
        "text",
        "document_revision",
        "document_sha256",
        "chunk_id",
        "document_id",
    ):
        if not isinstance(payload.get(key), str) or not payload[key] or "\x00" in payload[key]:
            raise ValueError(f"文档分块缺少有效的{key}")
    if payload.get("chunking_version") != VERSION or len(payload["text"].encode()) > 6000:
        raise ValueError("文档分块版本或大小无效")
    for key in ("document_revision", "document_sha256"):
        if re.fullmatch(r"[a-f0-9]{64}", payload[key]) is None:
            raise ValueError("文档摘要无效")
    uuid.UUID(payload["chunk_id"])
    uuid.UUID(payload["document_id"])
    if payload.get("document_type") == "pdf":
        if type(payload.get("page")) is not int or payload["page"] < 1:
            raise ValueError("PDF页码无效")
    elif payload.get("document_type") == "markdown":
        start, end = payload.get("line_start"), payload.get("line_end")
        if type(start) is not int or type(end) is not int or not 1 <= start <= end:
            raise ValueError("Markdown行号无效")
        if not isinstance(payload.get("section"), str):
            raise ValueError("Markdown标题路径无效")
    else:
        raise ValueError("文档类型无效")
