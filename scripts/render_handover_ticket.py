#!/usr/bin/env python3
"""Render a handover ticket as a PNG in Chrome."""
from datetime import datetime, timedelta, timezone
from html import escape
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import tempfile


WIDTH, HEIGHT = 1080, 680
NODE = "dn0001"


def _chrome():
    for candidate in ("google-chrome", "chromium", "chromium-browser",
                      "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                      "/Applications/Chromium.app/Contents/MacOS/Chromium"):
        executable = shutil.which(candidate)
        if executable:
            return executable
    raise RuntimeError("Install Google Chrome or Chromium on the rendering host.")


def _ticket_html(request_id, message, timestamp):
    if not re.fullmatch("[0-9a-f]{16}", request_id):
        raise ValueError("request_id must contain 16 lowercase hexadecimal characters")
    if not message.strip() or len(message) > 80 or not message.isprintable():
        raise ValueError("message must be a single line of 1 to 80 printable characters")
    instant = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    if instant.utcoffset() != timedelta(0):
        raise ValueError("timestamp must include a UTC timezone")
    display_time = instant.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<title>会话交接工单</title>
<style>
* {{ box-sizing: border-box }}
body {{ margin: 0; color: #162e33; background: #f3f5f2;
        font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Noto Sans CJK SC", sans-serif }}
main {{ margin: 42px 54px; padding: 28px 38px; background: white;
        border: 1px solid #cad3ce; border-top: 6px solid #1a655c; border-radius: 8px }}
h1 {{ margin: 0 0 22px; font-size: 33px; line-height: 1.4; font-weight: 650 }}
dl, dd {{ margin: 0 }}
dt {{ color: #47655d; font-size: 18px; margin-bottom: 8px; font-weight: 550 }}
dd {{ margin: 0 0 21px; overflow-wrap: anywhere }}
code, time {{ font-family: Menlo, "DejaVu Sans Mono", Consolas, monospace }}
.request {{ font-size: 38px; letter-spacing: 2px; font-variant-ligatures: none }}
.message {{ font-size: 26px; line-height: 1.38 }}
footer {{ border-top: 1px solid #d9e2dc; padding-top: 18px; display: flex; gap: 52px }}
footer dd {{ font-size: 20px; margin: 0 }}
</style></head><body><main>
<h1>OpenTenBase 会话交接工单</h1>
<dl><dt>请求 ID</dt><dd class="request"><code>{request_id}</code></dd>
<dt>交接消息</dt><dd class="message">{escape(message)}</dd></dl>
<footer><dl><dt>数据库节点</dt><dd><code>{NODE}</code></dd></dl>
<dl><dt>交接时间</dt><dd><time>{display_time}</time></dd></dl></footer>
</main></body></html>"""


def render_ticket(output: Path, request_id: str, message: str, timestamp: str) -> None:
    output = Path(output)
    if output.suffix.lower() != ".png" or request_id in output.name:
        raise ValueError("choose a PNG filename that does not disclose the request ID")
    page = _ticket_html(request_id, message, timestamp)
    if output.exists():
        raise FileExistsError(output)
    with tempfile.TemporaryDirectory(dir=output.parent) as folder:
        work = Path(folder).resolve()
        source = work / "ticket.html"
        snapshot = work / "capture.png"
        source.write_text(page, encoding="utf-8")
        subprocess.run([
            _chrome(), "--headless", "--no-first-run", "--disable-background-networking",
            "--disable-component-update", "--disable-sync", "--no-proxy-server",
            "--host-resolver-rules=MAP * ~NOTFOUND", "--hide-scrollbars",
            f"--user-data-dir={work / 'browser-profile'}", "--force-device-scale-factor=1",
            f"--window-size={WIDTH},{HEIGHT}", f"--screenshot={snapshot}", source.as_uri(),
        ], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=30, check=True)
        with snapshot.open("rb") as file:
            header = file.read(24)
        if (header[:8] != b"\x89PNG\r\n\x1a\n" or len(header) != 24
                or struct.unpack(">II", header[16:24]) != (WIDTH, HEIGHT)):
            raise RuntimeError("Chrome did not produce the requested full-size PNG")
        os.link(snapshot, output)
