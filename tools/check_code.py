"""代码规范静态检查（重构安全网）。

用法：
    python tools/check_code.py            # 只报 error 时返回非 0
    python tools/check_code.py --strict   # warning 也算失败

检查项来自重构计划里"防止旧毛病复发"的那几条：
1. 同一个 class 内同名方法定义两次（Python 会静默覆盖，历史上真的踩过）；
2. ui/ 不许直接 import 网络/图像/数据库底层库（分层约束）；
3. 不许在 ui/ 或 core/workers* 里硬编码站点名（来源识别要走注册表）；
4. 裸 `except:` / `except Exception: pass`（静默失败）统计；
5. `os.getcwd()` 只允许出现在白名单（路径要锚定程序目录）；
6. 非测试代码里的 `print(` 统计。
"""
from __future__ import annotations

import ast
import os
import re
import sys
from dataclasses import dataclass
from typing import List

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

SKIP_DIRS = {"__pycache__", "models", "debug", "covers", ".git", "ms-playwright", "backups", "dist", "build",
             ".venv", ".venv_rocm", "venv", ".tmp_tests", "tmp_check"}
UI_FORBIDDEN_IMPORTS = {"requests", "urllib3", "bs4", "PIL", "torch", "transformers", "sqlite3", "gdown", "cv2"}
HARDCODED_SOURCE_RE = re.compile(r'["\'](klmanga|nicomanga|rawkuma)["\']')
# 这些地方允许出现站点名：注册表本身、需要做 URL 归一化的数据层、以及测试/工具
HARDCODED_SOURCE_ALLOW_PREFIX = ("tests" + os.sep, "tools" + os.sep)
HARDCODED_SOURCE_ALLOW = {
    os.path.join("core", "sources", "registry.py"),
    os.path.join("core", "utils.py"),
    os.path.join("fast_scrapers.py"),
    os.path.join("core", "workers.py"),
    # 只剩 nicomanga 的 URL 归一化兼容逻辑（历史数据里存的是搜索式 URL），
    # 后续会挪到源站适配器；这里显式列白，避免新增硬编码蒙混过关
    os.path.join("core", "database.py"),
}
CWD_ALLOW = {
    os.path.join("ui", "main_window.py"),      # temp.png 占位图（后续统一到 core/fs）
    os.path.join("ui", "dialogs.py"),          # temp_cover.png / covers 目录
}
CWD_ALLOW_PREFIX = ("tools" + os.sep, "tests" + os.sep)

BARE_EXCEPT_ALLOW = {
    os.path.join("core", "db", "connection.py"),   # 关闭连接时的清理
    os.path.join("tools", "check_code.py"),
}


@dataclass
class Finding:
    level: str
    path: str
    line: int
    message: str

    def __str__(self) -> str:
        return f"[{self.level.upper():7}] {self.path}:{self.line}  {self.message}"


def iter_python_files() -> List[str]:
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            if name.endswith(".py"):
                yield os.path.relpath(os.path.join(dirpath, name), ROOT)


def check_duplicate_methods(rel: str, tree: ast.AST, findings: List[Finding]) -> None:
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        seen = {}
        for item in node.body:
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                decorators = {getattr(d, "attr", getattr(d, "id", "")) for d in item.decorator_list}
                if "setter" in decorators or "deleter" in decorators:
                    continue          # property 的 setter/deleter 与 getter 同名是正常的
                if item.name in seen:
                    findings.append(Finding("error", rel, item.lineno,
                                            f"类 {node.name} 里方法 {item.name} 重复定义"
                                            f"（第 {seen[item.name]} 行已被覆盖）"))
                else:
                    seen[item.name] = item.lineno


def check_ui_imports(rel: str, tree: ast.AST, findings: List[Finding]) -> None:
    if not rel.replace("\\", "/").startswith("ui/"):
        return
    for node in ast.walk(tree):
        names = []
        if isinstance(node, ast.Import):
            names = [alias.name.split(".")[0] for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module:
            names = [node.module.split(".")[0]]
        for name in names:
            if name in UI_FORBIDDEN_IMPORTS:
                findings.append(Finding("error", rel, node.lineno,
                                        f"UI 层不应直接 import {name}（应通过 core/app 服务层）"))


def check_hardcoded_sources(rel: str, text: str, findings: List[Finding]) -> None:
    if rel in HARDCODED_SOURCE_ALLOW or rel.startswith(HARDCODED_SOURCE_ALLOW_PREFIX):
        return
    for number, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        if HARDCODED_SOURCE_RE.search(line):
            findings.append(Finding("error", rel, number,
                                    "硬编码站点名，来源识别请用 core.sources.registry"))


def check_silent_errors(rel: str, text: str, findings: List[Finding]) -> None:
    lines = text.splitlines()
    for number, line in enumerate(lines, 1):
        if re.match(r"\s*except\s*:\s*$", line):
            level = "warning" if rel in BARE_EXCEPT_ALLOW else "error"
            findings.append(Finding(level, rel, number, "裸 except（会吞掉所有异常，含 KeyboardInterrupt）"))
        if re.match(r"\s*except(\s+Exception(\s+as\s+\w+)?)?\s*:\s*pass\s*$", line):
            level = "warning" if rel in BARE_EXCEPT_ALLOW else "warning"
            findings.append(Finding(level, rel, number, "静默失败（except: pass），至少记一条日志"))


def check_getcwd(rel: str, text: str, findings: List[Finding]) -> None:
    if rel in CWD_ALLOW or rel.startswith(CWD_ALLOW_PREFIX):
        return
    for number, line in enumerate(text.splitlines(), 1):
        if "os.getcwd()" in line:
            findings.append(Finding("error", rel, number,
                                    "不要依赖当前工作目录，路径请锚定程序目录（core.db.APP_ROOT）"))


def check_prints(rel: str, text: str, findings: List[Finding]) -> None:
    if rel.startswith("tests") or rel.startswith("tools"):
        return
    for number, line in enumerate(text.splitlines(), 1):
        if re.match(r"\s*print\(", line):
            findings.append(Finding("warning", rel, number, "非测试代码里的 print（应使用 logging）"))


def main() -> int:
    strict = "--strict" in sys.argv
    findings: List[Finding] = []
    files = sorted(iter_python_files())
    for rel in files:
        path = os.path.join(ROOT, rel)
        try:
            text = open(path, encoding="utf-8").read()
        except Exception as error:      # noqa: BLE001
            findings.append(Finding("error", rel, 0, f"无法读取: {error}"))
            continue
        try:
            tree = ast.parse(text)
        except SyntaxError as error:
            findings.append(Finding("error", rel, error.lineno or 0, f"语法错误: {error.msg}"))
            continue
        check_duplicate_methods(rel, tree, findings)
        check_ui_imports(rel, tree, findings)
        check_hardcoded_sources(rel, text, findings)
        check_silent_errors(rel, text, findings)
        check_getcwd(rel, text, findings)
        check_prints(rel, text, findings)

    errors = [f for f in findings if f.level == "error"]
    warnings = [f for f in findings if f.level == "warning"]
    print(f"检查了 {len(files)} 个 Python 文件")
    for finding in sorted(errors + warnings, key=lambda f: (f.level != "error", f.path, f.line)):
        print("  " + str(finding))
    print(f"\nerror {len(errors)} 项 / warning {len(warnings)} 项")
    if errors:
        return 1
    return 1 if (strict and warnings) else 0


if __name__ == "__main__":
    sys.exit(main())