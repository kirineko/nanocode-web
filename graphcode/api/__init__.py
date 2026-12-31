"""HTTP 服务模块(FastAPI):把 Agent 包成流式 API 给前端用。

启动: uv run uvicorn graphcode.api.app:app --host 127.0.0.1 --port 8001
(根目录的 web_server.py 是同一个 app 的别名,老的启动命令仍然可用)

  app.py               装配:中间件 + 各路由 + 前端静态文件
  schemas.py           请求体模型 + 图片 data URL 校验
  runtime.py           进程内 Session 表(锁/停止信号)、会话工作区、图配置
  snapshot.py          从 checkpoint 读快照(消息/摘要/挂起任务/审批)+ 还原成 turns
  stream.py            NDJSON 流式响应与错误流
  worker.py            worker:跑图、把图事件翻成前端协议、收尾释放锁
  routes_chat.py       发消息 / 停止 / 恢复 / 压缩 / 审批(含起 worker 的公共流程)
  routes_sessions.py   会话列表 / 详情 / 删除 + 会话级设置(工作区、思考强度、审批开关)
  routes_config.py     健康检查、模型服务(provider)配置
  routes_jobs.py       后台任务管理

流式事件协议 (NDJSON, 每行一个事件):
  meta       {"type":"meta","session_id","model","cwd"}
  reasoning  {"type":"reasoning","content"}      # 思考模式的思维链增量
  token      {"type":"token","content"}          # 助手文本增量
  tool_start {"type":"tool_start","id","name","args"}
  tool_end   {"type":"tool_end","id","result"}
  context    {"type":"context","context":{...},"usage":{...}}  # 上下文占用(tokens/百分比/条数)
             # usage = 本会话累计用量(缓存命中率):每次模型调用后累加,压缩不影响
  compacting {"type":"compacting","manual":bool,"focus":str}  # 开始压缩历史
  compaction {"type":"compaction",...}           # 压缩完成(前后 token、保留条数)
  approval_request {"type":"approval_request","id","name","args"}  # 待人工审批
  stopped    {"type":"stopped","resumable":bool} # 用户停止,状态已保存在 checkpoint
  error      {"type":"error","content"}
  done       {"type":"done"}

停止/恢复: /api/stop 暂停当前运行(通过 LangGraph interrupt 保存挂起点,正在执行的工具
进程会被中止,未完成的 tool_call 不会写入结果);/api/resume 以 input=None 从挂起任务继续。
后台任务(服务): jobs.JOBS 维护 Agent 用 job_start/job_stop/job_logs/job_list 启动的常驻
进程,前端顶栏「▶ 服务」按钮打开右侧抽屉管理;删除会话时会一并停掉该会话的 job。
配置(模型服务 + 搜索服务): providers.py 是两张服务表(模型:deepseek / local;
搜索:deepseek),config.py 持久化在 ~/.graphcode/config.json(权限 600):模型每家一份
api_key/base_url/model/context_window + 一个「当前用哪家」,优先级 本地保存 > 环境变量 >
provider 默认值。搜索跟同名模型服务**共用同一份凭据**(DeepSeek 的 key 就一个,环境变量
还是 DEEPSEEK_API_KEY),config 里只多存一个 enabled 开关:有 key 默认开,开了才把
web_search / web_fetch 绑给模型(agent/tools/__init__.py: active_tools)。
"""
