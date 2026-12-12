"""Human-facing confirmation, preview and release messages for CLI and MCP."""

from __future__ import annotations

from heapq import nsmallest
from pathlib import Path, PureWindowsPath
import re
from urllib.parse import quote, unquote

from .core import (
    _is_ignored_artifact, must, parse_fields, processed_requirements, read_json, strip_html_comments,
)


def _label(text: str) -> str:
    return re.sub(r"([\\\[\]*_\x60<>])", r"\\\1", " ".join(text.splitlines()))


def main_file(text: str) -> str:
    """Only an explicitly agreed main file is a delivery constraint."""
    value = parse_fields(strip_html_comments(text)).get("主文件", "").replace("\\", "/")
    if not value:
        return ""
    must(not PureWindowsPath(value).anchor and not any(s in ("", ".", "..") for s in value.split("/"))
         and not _is_ignored_artifact(value), 26, "主文件请填写相对产物目录的文件名，例如 报告.pdf")
    return value


def confirmation(text: str) -> str:
    fields = parse_fields(strip_html_comments(text))
    goals = [re.sub(r"\s*来源\s*[:：]?\s*Input\s+\d+[。.]?$", "", item["text"])
             for item in processed_requirements(text).values() if item["status"] == "ACTIVE"]
    goal = fields.get("交付目标") or "、".join(goals)
    name = main_file(text)
    lines = [_label(goal)] if goal else []
    if name:
        lines.append(f"文件名用 **{_label(name)}**。")
    if fields.get("交付边界"):
        lines.append(_label(fields["交付边界"]))
    if fields.get("验收方式"):
        lines.append("我会核对" + _label(fields["验收方式"]))
    lines.append("这样可以吗？回复 **开工**，或直接告诉我要改的地方。")
    return "\n".join(lines)


def _regular(root: Path, path: Path) -> bool:
    return path.is_relative_to(root) and path.resolve() == path and path.is_file()


def require_main_file(rdir: Path, text: str) -> None:
    name = main_file(text)
    if name:
        folder = rdir / "artifact"
        must(_regular(folder, folder / name), 74, f"缺少已确认的主文件 {name}，请按约定名称交付")


def entry_files(folder: Path, text: str, external: list[str]) -> list[str]:
    """Keep only a few entry points. Names stay relative to the staged release."""
    primary = main_file(text)
    base = folder / "artifact"
    if primary and _regular(base, base / primary):
        return ["artifact/" + primary]
    entries = []
    for path in base.rglob("*"):
        name = path.relative_to(base).as_posix()
        if not _is_ignored_artifact(name) and path.is_file() and not path.is_symlink():
            entries.append("artifact/" + name)
    entries.extend("external/" + name for name in external if not _is_ignored_artifact(name))

    def order(name):
        path = Path(name)
        important = path.name.lower() in ("index.html", "readme.md") or path.suffix.lower() in (
            ".pdf", ".docx", ".pptx", ".xlsx", ".html", ".csv", ".mp4",
        )
        return (not important, len(path.parts), name)
    return nsmallest(3, entries, key=order)


def file_links(root: Path, folder: Path, entries: list[str], *, preview: bool) -> str:
    """Reports use portable links relative to 4_review. Chat links use local file URIs."""
    links, parents = [], set()
    names = [Path(entry).name for entry in entries]
    for entry in entries:
        path = folder / entry
        if preview and entry.startswith("external/"):
            path = root / entry[len("external/"):]
        if not _regular(root if preview else folder, path):
            continue
        parents.add(path.parent)
        label = path.name if names.count(path.name) == 1 else entry.split("/", 1)[-1]
        target = "../" + quote(path.relative_to(root).as_posix()) if preview else path.as_uri()
        links.append(f"[{_label(label)}]({target})")
    if links and (len(parents) == 1 or all(e.startswith("artifact/") for e in entries)):
        directory = next(iter(parents)) if len(parents) == 1 else folder / "artifact"
        url = "../" + quote(directory.relative_to(root).as_posix()) if preview else directory.as_uri()
        links.append(f"[所在文件夹]({url}/)")
    return " · ".join(links)


def review_message(root: Path, paragraph: str) -> dict:
    """Rebase only the generated local links, including after a task directory moves."""
    paths = []

    def expand(match):
        name = match[1]
        if name == "REVIEW.md":
            path = root / "4_review/REVIEW.md"
        else:
            path = root / unquote(name[3:])
            if not path.is_relative_to(root) or path.resolve() != path:
                return "]"
            if path.is_file():
                paths.append(str(path))
        return "](" + path.as_uri() + ("/" if name.endswith("/") else "") + ")"

    chat = re.sub(r"\]\((REVIEW\.md|\.\./[a-zA-Z0-9_./~%\-]+)\)", expand, paragraph)
    return {"chat_summary": chat, "deliverables": paths}


def release_message(root: Path, release: str) -> dict:
    """Point to the published copy, never the working copy or the next pending report."""
    if not re.fullmatch(r"5_release/release_\d{3,}", release):
        return {}
    folder = root / release
    proof = folder / "vsa.json"
    if not _regular(root, proof):
        return {"chat_summary": "已记录发布，但找不到对应的发布凭证，请核对发布目录。"}
    try:
        entries = read_json(proof).get("entry_files", [])
        if not isinstance(entries, list) or not all(isinstance(item, str) and
                item.startswith(("artifact/", "external/")) and ".." not in Path(item).parts for item in entries):
            raise ValueError("invalid entry files")
    except (OSError, ValueError, AttributeError):
        return {"chat_summary": "已记录发布，但无法读取正式文件清单，请核对发布目录。"}
    links = file_links(root, folder, entries, preview=False)
    paths = [str(folder / name) for name in entries if _regular(folder, folder / name)]
    if len(paths) != len(entries):
        return {"chat_summary": f"已记录发布，但部分文件缺失，请检查[发布目录]({folder.as_uri()})。"}
    if not links:
        links = f"[打开发布目录]({folder.as_uri()})"
    return {"chat_summary": f"已发布 {links}\n核验通过，已按你的确认保存正式版本。", "deliverables": paths}
