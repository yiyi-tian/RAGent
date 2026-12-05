# 开发工具

- `ragent-evaluate --dataset ./问题.json` 检查用户文档的来源命中。
- `http-load.lua` 为 wrk 构造 HTTP POST 请求，见[验收说明](../docs/testing.md#http接入与压测)。
- `connection_scale.py` 测量连接接入能力，`overload_probe.py` 观测过载响应。
- `http_protocol.py` 提供独立的 HTTP 测试客户端。

- `validate_cmd.py` 验证真实模型的只读命令提案和写操作确认。
- `benchmark_agent.py` 测量真实模型并记录用量预算，文档题须预先导入相关资料。
