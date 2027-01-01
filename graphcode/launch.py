"""命令行入口:`graphcode` 起 Web 服务(随机空闲端口 + 自动开浏览器),`graphcode chat` 走终端。

为什么默认随机端口:本机可能同时开好几个服务,固定端口容易撞车;启动时先自己 bind 一个
空闲端口再把 socket 交给 uvicorn,不存在「查完端口又被别人抢走」的竞态。
"""

import argparse
import logging
import os
import socket
import sys
import threading
import time
import webbrowser
from urllib.parse import urlencode

import uvicorn

from graphcode.settings import MAX_TASK_SEGMENTS

DEFAULT_HOST = "127.0.0.1"
NO_BROWSER_ENV = "GRAPHCODE_NO_BROWSER"


def bind_socket(host: str, port: int) -> socket.socket:
    """占住一个监听 socket(port=0 时由系统挑一个空闲端口)。"""
    # 带冒号的是 IPv6 地址(如 `--host ::`):之前一律按 AF_INET 建 socket,
    # 传 `::` 会 bind 失败,还被 main() 的报错文案说成「端口可能被占用」。
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if family == socket.AF_INET6:
        # 双栈:监听 `::` 时 serve() 拼给浏览器的地址仍是 127.0.0.1(macOS 默认
        # IPV6_V6ONLY=1,不关掉的话那个地址连不上自己的服务)
        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
    sock.bind((host, port))
    sock.listen(128)
    return sock


def open_browser_when_ready(server: uvicorn.Server, url: str, timeout: float = 20.0):
    # url 里带的 token(query)也要保留:它是本进程的门票,前端读一次后从地址栏清掉
    """等 uvicorn 真正起来之后再开浏览器,免得浏览器先打开看到「无法连接」。"""

    def run() -> None:
        deadline = time.monotonic() + timeout
        while not server.started and not server.should_exit:
            if time.monotonic() >= deadline:
                return
            time.sleep(0.05)
        if server.should_exit:
            return
        try:
            webbrowser.open(url)
        except Exception:
            # 没有图形环境(服务器/容器)时打不开浏览器不影响服务,但日志里留一条线索
            logging.getLogger(__name__).debug("打开浏览器失败", exc_info=True)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


class GraphcodeServer(uvicorn.Server):
    """收到退出信号时先通知流式响应收尾,避免优雅关闭一直等长连接。"""

    def handle_exit(self, sig: int, frame) -> None:
        super().handle_exit(sig, frame)
        from graphcode.api.runtime import SHUTDOWN

        SHUTDOWN.set()


def serve(host: str = DEFAULT_HOST, port: int = 0, open_browser: bool = True) -> int:
    """启动 Web 服务;port=0 表示随机空闲端口。返回进程退出码。"""
    from graphcode import config
    from graphcode.api.app import DIST_DIR, app
    from graphcode.api.security import current_token
    from graphcode.common.logging_setup import setup_logging

    log_path = setup_logging()
    sock = bind_socket(host, port)
    actual_port = int(sock.getsockname()[1])
    # 监听 0.0.0.0 时浏览器要访问 127.0.0.1(0.0.0.0 不是可访问的地址)
    browse_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    # 自定义 token 可能带 +、& 等保留字符,必须按查询参数编码。
    address = f"[{browse_host}]" if ":" in browse_host else browse_host
    entry_url = f"http://{address}:{actual_port}/?{urlencode({'token': current_token()})}"

    # 只打印自己的两行信息:uvicorn 的访问日志会刷屏,降到 warning
    # timeout_graceful_shutdown 是兜底:万一还有别的连接关不掉,最多等 3 秒就退
    uv_config = uvicorn.Config(
        app, log_level="warning", lifespan="on", timeout_graceful_shutdown=3
    )
    server = GraphcodeServer(uv_config)
    active = config.active_provider()
    print(f"graphcode | {active.label} / {config.model_name()}")
    print(f"➜  {entry_url}" + (f"  (监听 {host}:{actual_port})" if browse_host != host else ""))
    print(f"   数据目录 {config.DATA_DIR}  ·  Ctrl+C 停止")
    if log_path:
        print(f"   日志     {log_path}  (GRAPHCODE_LOG_LEVEL=debug 看细节)")
    if DIST_DIR is None:
        print("   注意:没有找到前端构建产物,只有接口可用(/docs)")
    sys.stdout.flush()

    if open_browser and not os.environ.get(NO_BROWSER_ENV):
        open_browser_when_ready(server, entry_url)
    try:
        server.run(sockets=[sock])
    finally:
        sock.close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="graphcode", description="极简编码 Agent:默认启动 Web 界面"
    )
    parser.add_argument(
        "command",
        nargs="?",
        default="web",
        choices=("web", "chat", "version"),
        help="web = 起 Web 界面(默认);chat = 终端里交互;version = 打印版本号后退出",
    )
    parser.add_argument("--host", default=DEFAULT_HOST, help=f"监听地址(默认 {DEFAULT_HOST})")
    parser.add_argument(
        "--port", type=int, default=0, help="端口,0 = 随机空闲端口(默认;指定后撞端口会报错退出)"
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help=f"不自动打开浏览器(也可用环境变量 {NO_BROWSER_ENV}=1)",
    )
    parser.add_argument(
        "--max-segments", type=int, choices=range(1, MAX_TASK_SEGMENTS + 1), default=1,
        help="chat 每个任务授权的总段数,含首段(默认 1)",
    )
    return parser


def print_version() -> None:
    """打印版本号与它的来源。

    为什么连来源一起打:本机常常同时存在「uv tool 装的分发」和「仓库 .venv 里的
    开发版」两个 graphcode(实测 PATH 里命中的是 .venv 那个,版本却比 PyPI 上的旧),
    只报一个数字分不清自己跑的是哪份。
    """
    from graphcode import __version__

    print(f"graphcode {__version__}")
    try:
        import graphcode

        origin = os.path.dirname(os.path.abspath(graphcode.__file__))
    except Exception:
        origin = ""
    print(f"   代码位置 {origin or '未知'}")
    print(f"   Python   {sys.version.split()[0]}  ({sys.executable})")


def main(argv: list[str] | None = None) -> int:
    """`graphcode` 的总入口:默认起 Web,`chat` 走终端 REPL,`version` 打印版本。"""
    args = build_parser().parse_args(argv)
    if args.command == "version":
        print_version()
        return 0
    if args.command == "chat":
        from graphcode.cli import main as chat_main

        chat_main(max_segments=args.max_segments)
        return 0
    try:
        return serve(host=args.host, port=args.port, open_browser=not args.no_browser)
    except OSError as err:
        print(f"启动失败: {err}", file=sys.stderr)
        print("端口可能被占用,去掉 --port 用随机端口即可。", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 0
