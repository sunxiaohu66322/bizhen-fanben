"""源文清洗（确定性、行数不变）：广告行清理 + 年龄锚定器接入。

为什么单开一层（2026-12-21）：
  · 拆书空间此前在拆之前只做了「原文切章」—— 广告行（「下载自搜书吧：xxx」「备用地址：xxx」）
    会被切进章节，进而被当成文风样本 / 方法证据；
  · 年龄描写含糊会被下游判成未成年，任务直接停住。

所以切章前先过两道：
  ① 年龄锚定器（本机已有 年龄锚定器/age_anchor.py；默认只用本地词表 + 岁数规则，--no-llm）；
  ② 广告行清理（纯正则、零模型）。

硬约束：
  · 原文文件只读，绝不回写；清洗结果另存到 work_dir/cleaned.txt；
  · 行数保持不变（广告行置空、逐词替换不换行），切章的行号仍对应源文件物理行；
  · 年龄锚定器找不到 / 失败时照常往下走，meta 里写 status=failed（不阻塞拆书）；
  · 广告清理只删明显是站点水印 / 网址 / 引流的行，宁可漏不可错删正文。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

VERSION = "1.0.0"

_AD_INLINE_URL_RE = re.compile(
    r"(?:https?://|www\.)[^\s\u4e00-\u9fff]{3,}"
    r"|(?:[0-9a-z][0-9a-z\-]{1,62}\.)+(?:com|net|org|cc|me|tv|xyz|top|info|club|vip|cn|io)"
    r"(?:/[^\s\u4e00-\u9fff]*)?",
    re.I,
)
_AD_MARKERS = (
    "搜书吧", "搜书网", "备用地址", "备用域名", "最新地址", "永久地址", "发布页",
    "防走失", "防屏蔽", "加入书签", "扫二维码", "本书下载自", "下载自", "下载于",
)
_AD_HEAD_RE = re.compile(
    r"^\s*[-—\-*●•◆]?\s*(?:下载自|本书下载自|下载于|本书来自|来源|出处|备用地址|"
    r"备用域名|最新地址|永久地址|发布页|防走失|防屏蔽|本站)\s*[:：]"
)

_AGE_SCRIPTS = (
    os.environ.get("NOVEL_AGE_ANCHOR_SCRIPT", ""),
    str(Path(__file__).resolve().with_name("age_anchor.py")),
    "/mnt/g/Users/Administrator/Documents/deepseek-harness/default-workspace/年龄锚定器/age_anchor.py",
    r"G:\Users\Administrator\Documents\deepseek-harness\default-workspace\年龄锚定器\age_anchor.py",
)


def _ad_core(line: str) -> str:
    """去掉网址 / 空白 / 标点后剩下的字 —— 用来看这行是不是纯广告。"""
    rest = _AD_INLINE_URL_RE.sub("", line or "")
    return re.sub(r"[\s\u3000:：,，.。;；!！?？\-—()（）\[\]【】<>《》/\\|]+", "", rest)


def is_ad_line(line: str) -> bool:
    """整行是站点水印 / 备用地址 / 引流网址 → True（只删这种，不动正文）。"""
    s = (line or "").strip()
    if not s or len(s) > 160:
        return False
    if any(m in s for m in _AD_MARKERS):
        return bool(_AD_INLINE_URL_RE.search(s)) or len(_ad_core(s)) <= 14
    if _AD_HEAD_RE.match(s):
        return True
    if _AD_INLINE_URL_RE.search(s):
        return _ad_core(s) == "" or _AD_HEAD_RE.match(_ad_core(s))
    return False


def clean_ad_text(text: str) -> tuple[str, dict[str, Any]]:
    """广告行置空（不删行、不换行），返回 (清洗后文本, 统计)。"""
    lines = (text or "").split("\n")
    kept: list[str] = []
    removed: list[dict[str, Any]] = []
    for index, line in enumerate(lines, 1):
        if is_ad_line(line):
            kept.append("")
            removed.append({"line": index, "text": line.strip()[:80]})
        else:
            kept.append(line)
    removed_chars = sum(len(item["text"]) for item in removed)
    return "\n".join(kept), {
        "ad_lines_removed": len(removed),
        "ad_chars_removed": removed_chars,
        "samples": removed[:20],
        "line_count": len(lines),
        "line_count_preserved": len(kept) == len(lines),
    }


def age_anchor_script() -> Path | None:
    for raw in _AGE_SCRIPTS:
        if raw and Path(raw).is_file():
            return Path(raw)
    return None


def llm_settings() -> dict[str, str]:
    """本地模型（默认 PolyStrata 的 gemma4-26b-uncensored）—— 环境变量可覆盖。"""
    base = (os.environ.get("NOVEL_AGE_ANCHOR_BASE") or "").strip()
    if not base:
        base = (os.environ.get("LLM_SMALL_BASE_URL") or "http://host.docker.internal:8082/v1").strip()
    model = (os.environ.get("NOVEL_AGE_ANCHOR_MODEL") or "gemma4-26b-uncensored").strip()
    key = (os.environ.get("NOVEL_AGE_ANCHOR_KEY") or "ollama").strip()
    return {"base": base, "model": model, "key": key}


def _read_text(path: Path) -> str:
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return path.read_text(encoding=encoding)
        except (UnicodeDecodeError, OSError):
            continue
    return path.read_text(encoding="utf-8", errors="replace")


def run_age_anchor(text: str, work_dir: str | Path, *, use_llm: bool = True,
                   adult_age: str = "22", floor: int = 18,
                   timeout: int = 600, llm_base: str = "",
                   llm_model: str = "", llm_key: str = "") -> tuple[str, dict[str, Any]]:
    """跑本机 年龄锚定器。默认：确定性词表/岁数规则 + 本地模型（qwen3）看残留句；
    模型不可用时自动退回纯规则（规则先跑，模型只补残局）。失败时原文不动、不阻塞。"""
    script = age_anchor_script()
    if script is None:
        return text, {"status": "missing", "script": "", "line_count_preserved": True}
    base = Path(work_dir)
    base.mkdir(parents=True, exist_ok=True)
    work = base / "age_anchor"
    work.mkdir(parents=True, exist_ok=True)
    inp = work / "input.txt"
    inp.write_text(text, encoding="utf-8")
    args = [
        sys.executable, str(script), str(inp), "-o", str(work),
        "--adult-age", str(adult_age), "--floor", str(floor),
        "--out-encoding", "utf-8", "--quiet",
    ]
    llm = llm_settings()
    if use_llm:
        args += ["--llm-base", llm_base or llm["base"],
                 "--llm-model", llm_model or llm["model"],
                 "--llm-key", llm_key or llm["key"]]
    else:
        args.append("--no-llm")
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        completed = subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                                   encoding="utf-8", errors="replace", creationflags=flags)
    except Exception as exc:  # noqa: BLE001 - 锚定器失败不许阻塞拆书
        return text, {"status": "failed", "error": str(exc)[:300],
                      "script": str(script), "line_count_preserved": True}
    out_txt = work / f"{inp.stem}_ageclean.txt"
    if completed.returncode != 0 or not out_txt.is_file():
        return text, {
            "status": "failed", "returncode": completed.returncode,
            "error": (completed.stderr or completed.stdout or "")[-300:],
            "script": str(script), "line_count_preserved": True,
        }
    anchored = _read_text(out_txt)
    if anchored.startswith("\ufeff"):
        anchored = anchored[1:]
    anchored = anchored.replace("\r\n", "\n").replace("\r", "\n")
    # 锚定器用 splitlines/join 写回，会吞掉文件末尾换行 —— 补回以保持行号对齐
    if text.endswith("\n") and not anchored.endswith("\n"):
        anchored += "\n"
    preserved = anchored.count("\n") == text.count("\n")
    if not preserved:
        # 锚定器写回时会吃掉文件末尾的空行（行内改动正常）—— 按原文尾部换行数补齐后再校验
        tail_in = len(text) - len(text.rstrip("\n"))
        tail_out = len(anchored) - len(anchored.rstrip("\n"))
        if tail_in > tail_out:
            cand = anchored.rstrip("\n") + "\n" * tail_in
            if cand.count("\n") == text.count("\n"):
                anchored = cand
                preserved = True
    if not preserved:
        return text, {"status": "failed", "error": "行数变化，拒绝采用锚定稿",
                      "script": str(script), "line_count_preserved": False}
    reports = sorted(work.glob("报告_*.txt"))
    report_path = str(reports[-1]) if reports else ""
    ledgers = sorted(work.glob("变更台账_*.csv"))
    changes = 0
    if ledgers:
        changes = max(0, len(ledgers[-1].read_text(encoding="utf-8").splitlines()) - 1)
    info: dict[str, Any] = {
        "status": "done", "script": str(script), "use_llm": use_llm,
        "llm_model": (llm_model or llm["model"]) if use_llm else "",
        "changes": changes, "report": report_path,
        "ledger": str(ledgers[-1]) if ledgers else "",
        "output": str(out_txt), "line_count_preserved": True,
    }
    return anchored, info


def prepare_source(text: str, *, work_dir: str | Path, use_llm: bool = True,
                   enabled: bool = True, adult_age: str = "22",
                   floor: int = 18, llm_base: str = "",
                   llm_model: str = "", llm_key: str = "") -> tuple[str, dict[str, Any]]:
    """切章前清洗：年龄锚定器（规则 + 本地模型）→ 广告行清理。返回 (文本, meta)。"""
    if not enabled:
        return text, {"version": VERSION, "enabled": False, "status": "disabled"}
    base = Path(work_dir)
    base.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    # 缓存键带上清洗配置：同一份原文，纯规则与模型版结果不同，不能互相命中
    llm = llm_settings()
    model_tag = (llm_model or llm["model"]) if use_llm else "no-llm"
    cache_key = hashlib.sha256(
        f"{digest}|{model_tag}|{adult_age}|{floor}".encode("utf-8")
    ).hexdigest()[:24]
    cache = base / "cache" / f"{cache_key}.json"
    cleaned_path = base / "cache" / f"{cache_key}.txt"
    if cache.is_file() and cleaned_path.is_file():
        try:
            cached = json.loads(cache.read_text(encoding="utf-8"))
            cached["cached"] = True
            return cleaned_path.read_text(encoding="utf-8"), cached
        except Exception:  # noqa: BLE001
            pass
    anchored_text, age_info = run_age_anchor(
        text, base, use_llm=use_llm, adult_age=adult_age, floor=floor,
        llm_base=llm_base, llm_model=llm_model, llm_key=llm_key)
    cleaned, ad_info = clean_ad_text(anchored_text)
    cleaned_path.parent.mkdir(parents=True, exist_ok=True)
    cleaned_path.write_text(cleaned, encoding="utf-8")
    info: dict[str, Any] = {
        "version": VERSION, "enabled": True,
        "source_sha256": digest,
        "input_line_count": text.count("\n") + 1,
        "output_line_count": cleaned.count("\n") + 1,
        "line_count_preserved": cleaned.count("\n") == text.count("\n"),
        "age_anchor": age_info,
        "ad_clean": ad_info,
        "cleaned_text_path": str(cleaned_path),
        "cleaned_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    cache.write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
    return cleaned, info
