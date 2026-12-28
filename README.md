# nanocode-web

为极简编码 Agent [`nanocode.py`](./nanocode.py) 提供的 FastAPI + HTML Web 界面，实时展示模型回复、Bash 工具调用及命令输出。

## 快速启动

需要 [Conda](https://docs.conda.io/)（如 Miniforge / Anaconda）和 DeepSeek API Key。

```bash
export DEEPSEEK_API_KEY="你的 DeepSeek API Key"
# 可选：指定模型，默认 deepseek-chat
# export MODEL="deepseek-chat"

conda env create -f environment.yml
conda activate nanocode-web
uvicorn web_server:app --host 127.0.0.1 --port 8001
```

打开 <http://127.0.0.1:8001>。

命令行模式仍可使用：

```bash
python nanocode.py
```

## 功能

- 多轮会话上下文，支持清空会话
- 流式展示 AI 中间回复与最终回复
- 展示 Bash 命令、实时标准输出和完整工具返回值
- 保留原始 `nanocode.py` CLI 交互方式

## 安全提示

该应用允许模型执行 Shell 命令，且 API Key 通过环境变量读取。请仅在本地受信任环境运行，不要将服务直接暴露到公网，也不要将真实密钥提交到仓库。
