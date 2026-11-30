"""Coordinate reversible configuration changes; backend lifecycle is delegated."""

import copy
import json
import tempfile
import time
from pathlib import Path

from .adapters import native
from .client_env import block
from .config import Error, model, value
from .config_document import encode, for_backend
from .execution import report_outcome
from .paths import CONFIG, UNITS
from .preflight import preflight
from .presentation import t
from .services import Services as Ops
from .storage import atomic, locked, revision
from .transaction import read_recovery, restore_file, snapshot


def running_backends(ops=None):
    """Report actual service state, independent of saved model selection/files."""
    active = (ops or Ops(quiet=True)).active()
    return [backend for backend, unit in UNITS.items() if unit in active]


def stop(ops=None, *, backend=None):
    """One locked stop operation shared by CLI and interactive bindings."""
    ops = ops or Ops()
    with locked(ops.state):
        if backend is None:
            ops.stop()
        else:
            ops.stop(backend=backend)
        report_outcome(ops, "services-stopped", backend=backend)


def release(ops=None, config_path=CONFIG):
    from .model_lifecycle import release as release_models
    from .storage import read_config

    ops = ops or Ops()
    with locked(ops.state):
        release_models(read_config(config_path), ops)


def switch(c, b, expected, ops=None, config_path=CONFIG):
    c = for_backend(c, b)
    ops = ops or Ops()
    state = ops.state
    with locked(state):
        if revision(config_path) != expected:
            raise Error("配置已被另一个操作修改，请重新打开")
        pending = state / "pending.json"
        if pending.exists():
            raise Error("上次切换未完成，请先运行 llmsm recover")
        ops.event(
            "progress",
            message=t(
                "检查配置、模型文件及当前服务状态…",
                "Checking configuration, model files and current services…",
            ),
        )
        errors, notes = preflight(c, b)
        if errors:
            raise Error("\n".join(errors))
        for text in notes:
            ops.event("warning", message=text)
        if b == "llama.cpp":
            ops.check_router(c)
        files = native(c, backends=[b])
        c = copy.deepcopy(c)
        c["target"] = {"backend": b, "model": model(c, b)["id"]}
        files[str(config_path)] = (
            json.dumps(encode(c), ensure_ascii=False, indent=2) + "\n"
        )
        # Verify the selected generated unit before touching the live services.
        unit_path = "/etc/systemd/system/" + UNITS[b]
        if unit_path in files:
            with tempfile.TemporaryDirectory(prefix="llm-unit-check-") as td:
                check = Path(td) / UNITS[b]
                ops.write(check, files[unit_path])
                ops.run(["systemd-analyze", "verify", "--man=no", str(check)])
        previous = ops.active()
        if len(previous) > 1:
            raise Error("检测到多个底座同时运行，请先停止后再切换")
        backup, metadata = snapshot(files)
        txn = {
            "files": backup,
            "metadata": metadata,
            "config_path": str(config_path),
            "active": previous,
            "enabled": ops.enabled(),
            "target": c["target"],
            "started": time.time(),
            "runtime": ops.snapshot_runtime(config_path, previous),
        }
        atomic(pending, json.dumps(txn))
        try:
            ops.event("transaction-start", target=c["target"])
            ops.event(
                "progress",
                message=t(
                    "停止当前底座，检查监听端口…",
                    "Stopping the current backend and checking the listening port…",
                ),
            )
            ops.stop()
            ops.check_bind(c)
            ops.event(
                "progress",
                message=t("写入底座原生配置…", "Writing native backend configuration…"),
            )
            for p, text in files.items():
                if p != str(config_path):
                    ops.write(p, text)
            ops.run(["systemctl", "daemon-reload"])
            ops.prepare_runtime(c, files)
            ops.event(
                "progress",
                message=t(
                    "启动模型并检查加载状态：",
                    "Starting model and checking load status: ",
                )
                + b
                + " / "
                + model(c, b)["name"],
            )
            startup_started = time.time()
            try:
                ops.run(["systemctl", "start", UNITS[b]], timeout=900)
                if b == "ollama":
                    txn["ollama_model"] = ops.snapshot_ollama(c)
                    atomic(pending, json.dumps(txn))
                ops.ready(c, b)
            except (Error, OSError, ValueError) as ex:
                from .startup_failure import capture

                raise capture(ops, c, b, ex, startup_started) from ex
            if ops.active() != [UNITS[b]]:
                raise Error("底座互斥检查未通过")
            ops.event(
                "progress",
                message=t(
                    "设置自启动并保存配置…",
                    "Applying boot settings and saving configuration…",
                ),
            )
            ops.boot_target(b, value(c, "autostart"))
            user = c["runtime"]["user"]
            change = ops.client_shell(user, "plan", block(c))
            if change["old"] != change["new"]:
                txn["client_shell"] = {"user": user, "change": change}
                atomic(pending, json.dumps(txn))
                ops.client_shell(user, "apply", change)
            ops.write(config_path, files[str(config_path)])
            atomic(state / "last-success.json", json.dumps(txn))
            pending.unlink()
        except BaseException as failure:
            rollback_error = None
            try:
                recover(ops, lock=False)
            except BaseException as ex:
                rollback_error = ex
                report_outcome(ops, "rollback-failed", error=str(ex))
            from .startup_failure import StartupFailure

            if isinstance(failure, StartupFailure):
                outcome = (
                    t(
                        "回滚未完成；请运行 llmsm recover。",
                        "Rollback incomplete; run llmsm recover.",
                    )
                    if rollback_error is not None
                    else t(
                        "已恢复切换前的配置和服务。",
                        "Configuration and services restored to their previous state.",
                    )
                )
                raise StartupFailure(str(failure) + "\n\n" + outcome) from failure
            raise
        report_outcome(ops, "transaction-committed", target=c["target"])


def recover(ops=None, lock=True):
    ops = ops or Ops()
    if lock:
        with locked(ops.state):
            return recover(ops, False)
    p = ops.state / "pending.json"
    if not p.exists():
        raise Error("没有待恢复事务")
    txn, restored = read_recovery(p)
    ops.event(
        "progress",
        message=t(
            "正在回滚：恢复切换前的配置、服务和自启动状态…",
            "Rolling back configuration, services and boot settings…",
        ),
    )
    ops.stop()
    if txn.get("ollama_model") and not txn.get("ollama_restored"):
        ops.restore_ollama(txn["ollama_model"])
        # Durable compensation marker: a later recovery retry must not start
        # Ollama with candidate addresses after original files were restored.
        txn["ollama_restored"] = True
        atomic(p, json.dumps(txn))
        ops.stop()
    if "client_shell" in txn:
        shell = txn["client_shell"]
        ops.client_shell(shell["user"], "restore", shell["change"])
    ops.clear_new_boot_links(txn)
    for path, data in restored.items():
        ops.event("restore", path=path)
        restore_file(path, data, txn.get("metadata", {}).get(path))
    ops.run(["systemctl", "daemon-reload"])
    ops.restore_boot(txn)
    for u in txn["active"]:
        ops.run(["systemctl", "start", u], timeout=900)
    ops.restored(txn)
    atomic(ops.state / "last-rollback.json", json.dumps(txn))
    p.unlink()
    report_outcome(ops, "rollback-completed")
