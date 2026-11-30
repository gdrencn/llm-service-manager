"""Client endpoints and reversible edits of the runtime user's Bash settings."""

import json
import re
import shlex
from pathlib import Path
from urllib.request import ProxyHandler, build_opener

from .config import Error, address, value
from .storage import atomic

BEGIN = b"# >>> llmsm >>>"
END = b"# <<< llmsm <<<"


def environment(c):
    endpoint = address(value(c, "host"), value(c, "port"), True)
    return {"OLLAMA_HOST": endpoint, "STRATA_URL": "http://" + endpoint}


def is_ollama(endpoint):
    try:
        opener = build_opener(ProxyHandler({}))
        with opener.open(f"http://{endpoint}/api/tags", timeout=2) as response:
            return isinstance(json.load(response).get("models"), list)
    except (OSError, ValueError, AttributeError):
        return False


def pull_host(c, managed):
    endpoint = environment(c)["OLLAMA_HOST"]
    if is_ollama(endpoint):
        return endpoint
    default = "127.0.0.1:11434"
    if not managed and endpoint != default and is_ollama(default):
        return default
    raise Error(f"无法连接 Ollama（{endpoint}）；请先启动 Ollama 服务。")


def block(c):
    exports = [
        f"export {key}={shlex.quote(val)}" for key, val in environment(c).items()
    ]
    return b"\n".join([BEGIN, *(line.encode() for line in exports), END, b""]).decode()


def update_rc(path, action, change):
    """Executed as the owning user. Journal only our block, never other shell text."""
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise Error(f"无法安全更新 {path}：需要普通文件")
    exists = path.exists()
    data = path.read_bytes() if exists else b""
    markers = list(re.finditer(rb"(?m)^(?:" + BEGIN + b"|" + END + rb")\r?$", data))
    start = stop = len(data)
    if markers:
        if [m.group().rstrip(b"\r") for m in markers] != [BEGIN, END]:
            raise Error(f"{path} 的 llmsm 标记不完整或重复")
        start, stop = markers[0].start(), markers[1].end()
        stop += data[stop : stop + 1] == b"\n"
    current = data[start:stop].decode()
    if action == "plan":
        return dict(
            old=current,
            new=change,
            created=not exists,
            separator=bool(not current and data and not data.endswith(b"\n")),
        )
    old, new = change["old"], change["new"]
    if action == "restore":
        old, new = new, old
    if current == new:
        return
    if current != old:
        raise Error(f"{path} 的 llmsm 区块已被另一操作修改")
    prefix = data[:start]
    if change["separator"]:
        if action == "apply" and prefix and not prefix.endswith(b"\n"):
            prefix += b"\n"
        elif action == "restore" and not data[stop:] and prefix.endswith(b"\n"):
            prefix = prefix[:-1]
    result = prefix + new.encode() + data[stop:]
    if action == "restore" and change["created"] and not result:
        path.unlink(missing_ok=True)
    else:
        atomic(path, result)


def shell_entry():
    import sys

    action, raw = sys.argv[1:]
    result = update_rc(Path.home() / ".bashrc", action, json.loads(raw))
    if action == "plan":
        print(json.dumps(result))
