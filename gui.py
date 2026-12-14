import argparse
import socket
import threading
import time
import webbrowser
from contextlib import closing
from http.client import HTTPConnection, HTTPException
from pathlib import Path

import uvicorn

from app.gui.server import create_app


def is_workbench(port: int) -> bool:
    # Use the page title so an already running workbench from an earlier build
    # can be reopened without restarting it or touching its task database.
    try:
        with closing(HTTPConnection("127.0.0.1", port, timeout=0.8)) as connection:
            connection.request("GET", "/")
            response = connection.getresponse()
            html = response.read(4096).decode("utf-8", errors="replace")
            return response.status == 200 and "<title>RepoCoder 工作台</title>" in html
    except (OSError, HTTPException):
        return False


def open_when_ready(server: uvicorn.Server, url: str) -> None:
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and not server.should_exit:
        if server.started:
            webbrowser.open(url)
            return
        time.sleep(0.1)


def main():
    parser = argparse.ArgumentParser(description="打开 RepoCoder 本机工作台")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("端口必须在 1 到 65535 之间")
    url = f"http://127.0.0.1:{args.port}/"
    dist = Path(__file__).resolve().parent / "ui" / "dist-agents"
    if not (dist / "index.html").is_file():
        parser.exit(1, "前端还没有构建。请双击 Start-RepoCoder.cmd 或运行 npm run build --prefix ui。\n")

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            listener.bind(("127.0.0.1", args.port))
        except OSError as error:
            if not is_workbench(args.port):
                parser.exit(1, f"无法使用端口 {args.port}：{error}。请用 --port 指定其他端口。\n")
            print(f"RepoCoder 已在运行：{url}")
            if not args.no_browser:
                webbrowser.open(url)
            return

        server = uvicorn.Server(uvicorn.Config(create_app(dist, detached=True), host="127.0.0.1", port=args.port))
        if not args.no_browser:
            threading.Thread(target=open_when_ready, args=(server, url), daemon=True).start()
        print(f"RepoCoder 工作台：{url}", flush=True)
        server.run(sockets=[listener])


if __name__ == "__main__":
    main()
