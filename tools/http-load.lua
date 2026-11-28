-- 用于固定响应HTTP接入压测；业务语义由项目压测工具单独校验。
wrk.method = "POST"
wrk.body = '{"query":"hello"}'
wrk.headers["Content-Type"] = "application/json"
