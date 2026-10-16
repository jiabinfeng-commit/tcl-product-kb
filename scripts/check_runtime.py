#!/usr/bin/env python3
"""Offline runtime audit: metadata, real imports, declarations and pip check.

Does not read settings/.env, construct models, connect to a DB or call a cloud API.
Exit 1 for missing/broken required dependencies, incompatible declarations or pip
conflicts; optional OCR failures are informational unless --require-ocr is used.
"""
from __future__ import annotations

import argparse
import ast
from datetime import datetime, timezone
import importlib.metadata as metadata
import json
from pathlib import Path
import re
import subprocess
import sys
import time


# Distribution names and import names differ. Each row is probed in its own process.
LAYERS = {
    "runtime": [
        ("pydantic", ["pydantic"], "配置和接口校验"),
        ("PyYAML", ["yaml"], "品类及模型配置"),
        ("psycopg", ["psycopg"], "PostgreSQL 产品与参数"),
        ("psycopg-binary", ["psycopg", "psycopg_binary"], "已声明的 binary 驱动"),
        ("numpy", ["numpy"], "向量缓存和混合检索"),
        ("fastapi", ["fastapi"], "Web/API 服务"),
        ("uvicorn", ["uvicorn"], "ASGI 启动器"),
        ("python-multipart", ["python_multipart"], "文件上传"),
        ("openai", ["openai"], "云端 glm-5 生成与严格抽取"),
        ("PyMuPDF", ["pymupdf", "fitz"], "PDF 文字、表格和页码"),
    ],
    "ocr_optional": [
        ("rapidocr-onnxruntime", ["rapidocr_onnxruntime"], "扫描件 OCR 入口"),
        ("onnxruntime", ["onnxruntime"], "现有 OCR ONNX 推理"),
        ("opencv-python", ["cv2"], "OCR 图像处理"),
        ("Pillow", ["PIL"], "OCR 图像加载"),
        ("pyclipper", ["pyclipper"], "OCR 间接依赖"),
        ("Shapely", ["shapely"], "OCR 间接依赖"),
        ("six", ["six"], "OCR 间接依赖"),
    ],
    "test_support": [
        ("starlette", ["fastapi.testclient"], "TestClient 实际导入；传递依赖"),
    ],
    "historical_script_optional": [
        ("pypdf", ["pypdf"], "仅早期 step2c_manual_sample.py 使用"),
    ],
}
UNUSED = [
    ("pgvector", "当前无数据库向量扩展客户端调用"),
    ("pymilvus", "当前未使用 Milvus"),
    ("pdfplumber", "PDF 当前使用 PyMuPDF"),
    ("python-docx", "DOCX 当前使用标准库 ZIP/XML"),
    ("openpyxl", "当前未承诺 XLSX 上传"),
    ("camelot-py", "当前使用已有几何表格解析"),
    ("jieba", "BM25 当前使用自带 tokenizer"),
    ("streamlit", "Web 当前使用 FastAPI 与静态页面"),
    ("torch", "云端 LLM/embedding 不调用此包"),
    ("transformers", "云端 LLM/embedding 不调用此包"),
]


def _name(value: str) -> str:
    return re.sub(r"[-_.]+", "-", value).lower()


def _version(dist: str) -> str | None:
    try:
        return metadata.version(dist)
    except metadata.PackageNotFoundError:
        return None


def _probe(modules: list[str]) -> tuple[bool, str | None]:
    # No model is instantiated. Do not forward arbitrary third-party output, which
    # could contain environmental details. Only classify errors in a controlled JSON.
    code = (
        "import importlib,json\n"
        "try:\n"
        f" for name in {modules!r}: importlib.import_module(name)\n"
        "except Exception as exc:\n"
        " print(json.dumps({'ok':False,'error_type':type(exc).__name__}))\n"
        "else: print(json.dumps({'ok':True}))\n"
    )
    try:
        result = subprocess.run([sys.executable, "-c", code], capture_output=True,
                                text=True, timeout=45)
    except subprocess.TimeoutExpired:
        return False, "ImportTimeout"
    try:
        row = json.loads(result.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return False, "ImportProcessFailed"
    return bool(row.get("ok")) and result.returncode == 0, row.get("error_type")


def _declarations(root: Path) -> list[dict]:
    included: set[Path] = set()

    def visit(path: Path) -> None:
        path = path.resolve()
        if path in included or not path.is_file() or not path.is_relative_to(root.resolve()):
            return
        included.add(path)
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.split("#", 1)[0].strip()
            match = re.fullmatch(r"(?:-r\s*|--requirement(?:=|\s+))(.+)", line)
            if match:
                visit(path.parent / match.group(1).strip())

    visit(root / "requirements.txt")
    rows = []
    for filename in ("requirements.txt", "requirements-retrieval.txt", "requirements-ocr.txt"):
        path = root / filename
        if not path.exists():
            continue
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            line = line.split("#", 1)[0].strip()
            if not line or line.startswith("-"):
                continue
            match = re.fullmatch(r"([A-Za-z0-9_.-]+)(?:\[([^]]+)\])?\s*(.*)", line)
            if not match:
                continue
            dist, extras, spec = match.groups()
            installed = _version(dist)
            compatible = None
            if spec.startswith("==") and not any(c in spec for c in ",*;"):
                compatible = installed == spec[2:].strip()
            row = {"file": filename, "line": lineno, "distribution": dist,
                   "specifier": spec, "installed_version": installed,
                   "exact_pin_matches": compatible,
                   "included_in_base_install": path.resolve() in included}
            if extras:
                row["extras"] = extras
            rows.append(row)
    return rows


def _import_inventory(root: Path) -> dict[str, list[str]]:
    inventory: dict[str, set[str]] = {}
    for folder in ("src", "scripts"):
        for path in (root / folder).rglob("*.py"):
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"))
            except (SyntaxError, UnicodeError):
                continue
            for node in ast.walk(tree):
                names = []
                if isinstance(node, ast.Import):
                    names = [item.name.split(".")[0] for item in node.names]
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    names = [node.module.split(".")[0]]
                for name in names:
                    if name in sys.stdlib_module_names or name == "tclkb":
                        continue
                    inventory.setdefault(name, set()).add(f"{path.relative_to(root)}:{node.lineno}")
    return {name: sorted(paths) for name, paths in sorted(inventory.items())}


def audit(root: Path, manifest_root: Path | None = None) -> dict:
    started = time.monotonic()
    rows = []
    for layer, specifications in LAYERS.items():
        for dist, modules, purpose in specifications:
            installed = _version(dist)
            ok, error = _probe(modules) if installed else (False, "NotInstalled")
            rows.append({"layer": layer, "distribution": dist, "modules": modules,
                         "version": installed, "import_ok": ok,
                         "error_type": error, "purpose": purpose})
    for dist, purpose in UNUSED:
        rows.append({"layer": "unused_in_runtime", "distribution": dist,
                     "version": _version(dist), "purpose": purpose,
                     "import_ok": None})

    # Inspect the actual SDK dependency, rather than incorrectly declaring httpx
    # missing on SDK versions which use httpx2. Metadata is installed local data.
    sdk_requires = metadata.requires("openai") or [] if _version("openai") else []
    for dist, module in (("httpx2", "httpx2"), ("httpx", "httpx")):
        if _version(dist):
            ok, error = _probe([module])
            rows.append({"layer": "sdk_transitive", "distribution": dist,
                         "modules": [module], "version": _version(dist),
                         "import_ok": ok, "error_type": error,
                         "purpose": "当前已安装 SDK 的 HTTP 依赖"})

    try:
        pip = subprocess.run([sys.executable, "-m", "pip", "check"], capture_output=True,
                             text=True, timeout=60)
        pip_check = {"ok": pip.returncode == 0, "returncode": pip.returncode,
                     "summary": "No broken requirements found." if pip.returncode == 0
                                else "pip check failed; run this command locally for package details."}
    except subprocess.TimeoutExpired:
        pip_check = {"ok": False, "returncode": None, "summary": "pip check timed out"}
    declarations = _declarations(manifest_root or root)
    missing_declared = [row["distribution"] for row in declarations
                        if row["included_in_base_install"] and
                        row["installed_version"] is None]
    declared = {_name(row["distribution"]) for row in declarations
                if row["included_in_base_install"]}
    declaration_gaps = [row["distribution"] for row in rows
                        if row["layer"] == "runtime" and
                        _name(row["distribution"]) not in declared and
                        not (row["distribution"] == "psycopg-binary" and "psycopg" in declared)]
    core_ok = all(row["import_ok"] for row in rows if row["layer"] == "runtime")
    pins_ok = all(row["exact_pin_matches"] is not False for row in declarations
                  if row["included_in_base_install"])
    ocr_pins_ok = all(row["exact_pin_matches"] is not False for row in declarations
                      if row["file"] == "requirements-ocr.txt")
    expected_python = Path("/Users/fengjiabin/.workbuddy/binaries/python/envs/tclkb/bin/python3")
    python_ok = Path(sys.prefix).resolve() == expected_python.parents[1].resolve()
    return {"created_at": datetime.now(timezone.utc).isoformat(),
            "python_executable": sys.executable, "python_version": sys.version.split()[0],
            "project_root": str(root), "manifest_root": str(manifest_root or root),
            "expected_python": str(expected_python), "python_environment_ok": python_ok,
            "scope": "offline import/metadata/pip audit; no DB/API/model instantiation",
            "packages": rows, "openai_requires": sdk_requires,
            "declarations": declarations, "runtime_declaration_gaps": declaration_gaps,
            "missing_declared_runtime_packages": missing_declared,
            "external_import_inventory": _import_inventory(root), "pip_check": pip_check,
            "runtime_imports_ok": core_ok, "manifest_pins_ok": pins_ok,
            "ocr_manifest_pins_ok": ocr_pins_ok,
            "elapsed_seconds": round(time.monotonic() - started, 3)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--manifest-root", type=Path,
                        help="Audit staged manifests against an existing project without changing it")
    parser.add_argument("--json", type=Path, help="Also save the structured report")
    parser.add_argument("--require-ocr", action="store_true", help="Treat missing OCR dependencies as fatal")
    args = parser.parse_args()
    report = audit(args.project_root.resolve(), args.manifest_root.resolve() if args.manifest_root else None)
    print(f"Python: {report['python_executable']} ({report['python_version']})")
    if not report["python_environment_ok"]:
        print(f"Wrong project environment; use {report['expected_python']}")
    for layer in LAYERS:
        print(f"[{layer}]")
        for row in report["packages"]:
            if row["layer"] == layer:
                status = "OK" if row["import_ok"] else "MISSING/BROKEN"
                print(f"  {status:14} {row['distribution']}: {row['version'] or 'not installed'}")
    print(f"pip check: {report['pip_check']['summary']}")
    gaps = report["runtime_declaration_gaps"]
    print("Runtime declaration gaps: " + (", ".join(gaps) if gaps else "none"))
    missing_declared = report["missing_declared_runtime_packages"]
    print("Declared but not installed: " + (", ".join(missing_declared) if missing_declared else "none"))
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    ocr_ok = all(row["import_ok"] for row in report["packages"] if row["layer"] == "ocr_optional")
    passed = (report["python_environment_ok"] and report["runtime_imports_ok"] and
              report["pip_check"]["ok"] and report["manifest_pins_ok"] and not gaps and
              not missing_declared and
              ((ocr_ok and report["ocr_manifest_pins_ok"]) or not args.require_ocr))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
