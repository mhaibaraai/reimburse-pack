#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = ["pymupdf>=1.24.0"]
# ///
# -*- coding: utf-8 -*-
"""Unified reimbursement CLI: local/remote scan -> manifest.json -> native A4 printable PDF."""
from __future__ import annotations

import argparse
from datetime import date
import json
import os
from pathlib import Path
import re
import sys
from typing import Mapping

def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


try:
    import pymupdf
except ImportError:
    _configure_stdio()
    sys.exit(
        "缺少唯一依赖 pymupdf。请任选一种方式运行：\n"
        "  1. uv run scripts/reimburse.py ...\n"
        "  2. python3 -m pip install pymupdf && python3 scripts/reimburse.py ..."
    )

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
LOCAL_CONFIG = ROOT / "settings.local.json"
EXAMPLE_CONFIG = ROOT / "assets" / "config.example.json"
USER_LOCAL_CONFIG = ROOT / "user.local.json"
CONFIG_ENV_VAR = "REIMBURSE_PACK_CONFIG"
DEFAULT_REMOTE_TOKEN_ENV = "REIMBURSE_TOKEN"
ROLE_PRIORITY = {"invoice": 0, "itinerary": 1, "attachment": 2}

sys.path.insert(0, str(HERE))
from ingest import (  # noqa: E402
    classify_ticket,
    cn_to_amount,
    norm_date,
    parse_remote_curl,
    scan_local_folder,
    scan_remote,
)
from pdf_engine import CoverLine, compose_bundle_pdf, to_capital_slots  # noqa: E402

__all__ = [
    "aggregate_manifest",
    "classify_ticket",
    "cn_to_amount",
    "load_json",
    "merge_date_spans",
    "parse_remote_curl",
    "resolve_config_path",
    "resolve_remote_token",
    "scan_local_folder",
    "scan_remote",
    "sum_foreign_amounts",
]


def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def resolve_config_path(
    explicit: str | None = None,
    root: Path = ROOT,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """Pick config by precedence: --config > REIMBURSE_PACK_CONFIG > settings.local.json > assets/config.example.json."""
    env = os.environ if environ is None else environ
    if explicit:
        return Path(explicit).expanduser().resolve()
    env_val = env.get(CONFIG_ENV_VAR, "").strip()
    if env_val:
        return Path(env_val).expanduser().resolve()
    local_cfg = root / "settings.local.json"
    if local_cfg.is_file():
        return local_cfg
    return root / "assets" / "config.example.json"


def resolve_remote_token(
    remote_cfg: dict,
    explicit_token: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Resolve remote auth token from CLI arg, config token, or config token_env (mutually exclusive)."""
    if explicit_token:
        return explicit_token.strip()
    has_token = "token" in remote_cfg and remote_cfg["token"] not in (None, "")
    has_token_env = "token_env" in remote_cfg and remote_cfg["token_env"] not in (None, "")
    if has_token and has_token_env:
        raise ValueError("配置中的 remote.token 与 remote.token_env 不能同时设置")
    if has_token:
        tok = str(remote_cfg["token"]).strip()
        if not tok or any(ch.isspace() for ch in tok) or not tok.isascii():
            raise ValueError("remote.token 必须为不含空白的非空 ASCII 字符串")
        return tok
    env_name = str(remote_cfg.get("token_env") or DEFAULT_REMOTE_TOKEN_ENV).strip()
    env = os.environ if environ is None else environ
    tok = env.get(env_name, "").strip()
    if not tok:
        raise ValueError(f"缺少远程令牌：请设置环境变量 {env_name}、在私有配置填写 remote.token，或传入 --remote-curl")
    return tok


def load_user_defaults(cfg: dict, root: Path = ROOT) -> dict[str, str]:
    defaults: dict[str, str] = {}
    for k in ("dept", "person"):
        v = (cfg.get("defaults") or {}).get(k)
        if v:
            defaults[k] = str(v)
    user_cfg = root / "user.local.json"
    if user_cfg.is_file():
        try:
            for k, v in load_json(user_cfg).items():
                if v:
                    defaults[k] = str(v)
        except Exception:
            pass
    return defaults


def merge_date_spans(dates: list[str]) -> str:
    points: list[str] = []
    for raw in dates:
        d = raw.strip()
        if not d:
            continue
        for p in re.split(r"[～~]|(?<=\d)-(?=\d{4})", d):
            nd = norm_date(p)
            if nd:
                points.append(nd)
    if not points:
        return ""
    lo, hi = min(points), max(points)
    return lo if lo == hi else f"{lo}-{hi}"


def sum_foreign_amounts(values: list[str]) -> str:
    parsed: list[tuple[str, float]] = []
    for v in values:
        s = v.strip()
        if not s:
            continue
        m = re.match(r"^([A-Za-z$￥¥]+)\s*([0-9]+(?:\.[0-9]+)?)$", s)
        if not m:
            return " + ".join(x.strip() for x in values if x.strip())
        cur = "US$" if m.group(1) == "$" else m.group(1)
        parsed.append((cur, float(m.group(2))))
    if not parsed:
        return ""
    currencies = {c for c, _ in parsed}
    if len(currencies) == 1:
        return f"{next(iter(currencies))}{sum(v for _, v in parsed):.2f}"
    return " + ".join(f"{c}{v:.2f}" for c, v in parsed)


def _pair_standalone_attachments(all_items: list[dict]) -> tuple[list[dict], list[str]]:
    active = [dict(it, files=list(it.get("files") or [])) for it in all_items if it.get("include", True)]
    warnings: list[str] = []
    for att in (it for it in all_items if not it.get("include", True)):
        att_files = att.get("files") or []
        amt = float(att.get("invoice_amount") or att.get("reimburse_amount") or 0.0)
        if not att_files or amt <= 0:
            continue
        cands = [it for it in active if abs(float(it.get("invoice_amount") or 0.0) - amt) < 0.005]
        if len(cands) == 1:
            cands[0]["files"].extend(att_files)
        else:
            warnings.append(f"独立附件「{att.get('title')}」（金额 {amt:.2f}）未能匹配唯一主票，未自动并入")
    return active, warnings


def _format_group_content(g: dict) -> str:
    remarks: list[str] = []
    if g["tool"]:
        f_sum = sum_foreign_amounts(g["foreign"])
        remarks.append(f"{g['tool']}，实付{f_sum}" if f_sum else g["tool"])
    elif g["foreign"]:
        remarks.append(f"实付{sum_foreign_amounts(g['foreign'])}")
    if g["note"]:
        remarks.append(g["note"])
    if g["inv_amt"] > 0 and abs(g["reimb_amt"] - g["inv_amt"]) > 0.005:
        remarks.append(f"实际发票金额为{g['inv_amt']:.2f}元")
    return g["cat"] + (f"（{'；'.join(remarks)}）" if remarks else "")


def aggregate_manifest(manifest: dict, base_dir: Path, display: str = "path") -> tuple[list[CoverLine], list[Path], list[str], list[str]]:
    """Aggregate items into cover lines and sort ticket files to strictly match cover order."""
    active, warnings = _pair_standalone_attachments(manifest.get("items") or [])
    if not active:
        raise ValueError("清单中没有可报销条目（include=true）")

    groups: dict[tuple, dict] = {}
    order: list[tuple] = []
    ai_tools_used: list[str] = []

    for it in active:
        cat_raw = (it.get("category") or "").strip()
        if not cat_raw:
            raise ValueError(f"条目 #{it.get('id')}「{it.get('title')}」缺少财务科目 category")
        cat_disp = cat_raw.rsplit("/", 1)[-1] if display == "name" else cat_raw
        tool = (it.get("tool") or "").strip()
        note = (it.get("note") or "").strip()
        key = (cat_disp, tool, note, it.get("id") if it.get("is_substitute") else 0)

        if key not in groups:
            groups[key] = {"cat": cat_disp, "tool": tool, "note": note, "inv_amt": 0.0, "reimb_amt": 0.0, "count": 0, "dates": [], "foreign": [], "files": []}
            order.append(key)
            if tool and tool not in ai_tools_used:
                ai_tools_used.append(tool)

        g = groups[key]
        inv_a = float(it.get("invoice_amount") or it.get("reimburse_amount") or 0.0)
        reimb_a = float(it.get("reimburse_amount") if it.get("reimburse_amount") is not None else inv_a)
        g["inv_amt"] += inv_a
        g["reimb_amt"] += reimb_a
        if it.get("biz_date"):
            g["dates"].append(str(it["biz_date"]))
        if it.get("foreign_amount"):
            g["foreign"].append(str(it["foreign_amount"]))

        bdate = norm_date(str(it.get("biz_date") or ""))
        for fobj in it.get("files") or []:
            cnt = int(fobj.get("count", 1))
            g["count"] += cnt
            if cnt > 0 and fobj.get("path"):
                fp = Path(fobj["path"])
                resolved = fp if fp.is_absolute() else (base_dir / fp)
                g["files"].append((ROLE_PRIORITY.get(fobj.get("role", "invoice"), 0), bdate, resolved))

    cover_lines: list[CoverLine] = []
    ordered_tickets: list[Path] = []
    for key in order:
        g = groups[key]
        cover_lines.append(CoverLine(merge_date_spans(g["dates"]), _format_group_content(g), round(g["reimb_amt"], 2), g["count"]))
        ordered_tickets.extend(x[2] for x in sorted(g["files"], key=lambda x: (x[0], x[1], x[2].name)))

    return cover_lines, ordered_tickets, ai_tools_used, warnings


def print_summary(manifest: dict, base_dir: Path, display: str) -> None:
    items = manifest.get("items") or []
    print(f"报销人: {manifest.get('person') or '(待填)'} | 部门: {manifest.get('dept') or '(待填)'} | 制单日期: {manifest.get('date')}")
    print(f"原始条目 ({len(items)} 条):")
    for it in items:
        flag = "✓" if it.get("include", True) else "附件"
        files_n = sum(int(f.get("count", 1)) for f in (it.get("files") or []))
        f_amt = f" ({it['foreign_amount']})" if it.get("foreign_amount") else ""
        warn = f"  ⚠ {'; '.join(it['warnings'])}" if it.get("warnings") else ""
        print(f"  [{it['id']:02d}] {flag:<2} {it.get('biz_date') or '无日期':<10} ￥{float(it.get('reimburse_amount') or 0):>8.2f}{f_amt} ×{files_n}张 | {it.get('tool') or it.get('category') or '未分类'} | {it.get('title')}{warn}")

    try:
        lines, tickets, _, warns = aggregate_manifest(manifest, base_dir, display)
        total = round(sum(x.amount for x in lines), 2)
        print(f"\n封面合并预览 ({len(lines)} 行，共 {sum(x.ticket_count for x in lines)} 张单据，合计 ￥{total:.2f} / {to_capital_slots(total)}):")
        for i, ln in enumerate(lines, 1):
            print(f"  第{i}行: {ln.date_span:<21} | {ln.content} | ￥{ln.amount:.2f} | {ln.ticket_count}张")
        print(f"排版票据文件数: {len(tickets)} 个")
        for w in warns:
            print(f"  ⚠ {w}")
    except ValueError as e:
        print(f"\n(待补全信息后方可合成封面: {e})")


def render_previews(pdf_path: Path, preview_dir: Path, dpi: int = 150) -> list[Path]:
    preview_dir.mkdir(parents=True, exist_ok=True)
    saved: list[Path] = []
    with pymupdf.open(str(pdf_path)) as doc:
        for i, pg in enumerate(doc, 1):
            out = preview_dir / f"page_{i}.png"
            pg.get_pixmap(dpi=dpi).save(str(out))
            saved.append(out)
    return saved


def _resolve_remote_request(args: argparse.Namespace, cfg: dict) -> tuple[str, dict[str, str]]:
    remote_cfg = cfg.get("remote") or {}
    if args.remote_curl:
        raw_curl = Path(args.remote_curl[1:]).read_text(encoding="utf-8") if args.remote_curl.startswith("@") else args.remote_curl
        base_url, headers = parse_remote_curl(raw_curl, remote_cfg)
    else:
        base_url = str(args.remote_base or remote_cfg.get("base_url") or "").rstrip("/")
        if not base_url or ".example.invalid" in base_url:
            raise SystemExit("缺少有效的远程服务地址：请在私有配置中填写 remote.base_url 或传入 --remote-base")
        headers = {str(k): str(v) for k, v in (remote_cfg.get("default_headers") or {"Content-Type": "application/json", "Accept": "*/*"}).items()}
        auth_header = str(remote_cfg.get("auth_header") or "token")
        try:
            headers[auth_header] = resolve_remote_token(remote_cfg, args.remote_token)
        except ValueError as e:
            raise SystemExit(str(e))
    if ".example.invalid" in base_url:
        raise SystemExit("当前使用的是示例占位地址，请先在私有配置中填写实际远程服务地址")
    return base_url, headers


def cmd_scan(args: argparse.Namespace) -> None:
    cfg = load_json(resolve_config_path(args.config))
    defaults = load_user_defaults(cfg)
    out_dir = Path(args.out).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    founder = ""

    if args.remote or args.remote_curl or args.remote_token:
        base_url, headers = _resolve_remote_request(args, cfg)
        items, founder = scan_remote(base_url, headers, out_dir, cfg)
    elif args.folder:
        folder = Path(args.folder).resolve()
        if not folder.is_dir():
            sys.exit(f"不是有效文件夹: {folder}")
        items = scan_local_folder(folder, out_dir, cfg)
    else:
        sys.exit("请提供本地票据文件夹，或传 --remote / --remote-curl / --remote-token")

    manifest = {
        "dept": args.dept or defaults.get("dept", ""),
        "person": args.person or founder or defaults.get("person", ""),
        "date": args.date or date.today().strftime("%Y年%m月%d日"),
        "items": items,
    }
    manifest_path = out_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"已生成清单: {manifest_path}\n")
    print_summary(manifest, out_dir, cfg.get("display", "path"))


def cmd_build(args: argparse.Namespace) -> None:
    cfg = load_json(resolve_config_path(args.config))
    target = Path(args.manifest).resolve()
    manifest_path = (target / "manifest.json") if target.is_dir() else target
    if not manifest_path.is_file():
        sys.exit(f"找不到清单文件: {manifest_path}")

    base_dir = manifest_path.parent
    manifest = load_json(manifest_path)
    updated = False
    for field, val in (("dept", args.dept), ("person", args.person), ("date", args.date)):
        if val is not None:
            manifest[field] = val
            updated = True
    if updated:
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    lines, tickets, ai_tools, warns = aggregate_manifest(manifest, base_dir, cfg.get("display", "path"))
    out_pdf = Path(args.out).resolve() if args.out else (base_dir / f"{base_dir.name}_报销单.pdf")
    stats = compose_bundle_pdf(
        lines=lines, ticket_paths=tickets, out_pdf=out_pdf,
        dept=manifest.get("dept", ""), person=manifest.get("person", ""),
        made_date=manifest.get("date") or date.today().strftime("%Y年%m月%d日"),
        custom_font=Path(args.font).resolve() if args.font else None,
    )

    total = round(sum(x.amount for x in lines), 2)
    print(f"生成完成: {out_pdf}")
    print(f"封面: {stats['cover_blocks']} 联 ({len(lines)} 行明细) | 票据: {stats['ticket_pages']} 页 | 成品: {stats['total_sheets']} 页 A4 纵向 | 合计: ￥{total:.2f} ({to_capital_slots(total)})")
    for w in warns:
        print(f"⚠ {w}")
    if args.preview:
        previews = render_previews(out_pdf, base_dir / "preview")
        print(f"预览图 ({len(previews)} 张): {', '.join(str(p) for p in previews)}")
    summary_tpl = str(cfg.get("ai_summary_template") or "").strip()
    if ai_tools and summary_tpl:
        tools_str = "、".join(t.replace("/", "（") + "）" if "/" in t else t for t in ai_tools)
        print(f"\n[线上提报事由参考]\n{summary_tpl.format(tools=tools_str)}")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="报销单极速打包工具（原生矢量 PDF 引擎，零 Office 依赖）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_scan = sub.add_parser("scan", help="扫描本地票据文件夹或拉取远程发票夹，生成 manifest.json")
    p_scan.add_argument("folder", nargs="?", default=None, help="本地票据目录（支持 PDF/PNG/JPG/HEIC）")
    p_scan.add_argument("-o", "--out", required=True, help="输出工作目录")
    p_scan.add_argument("--remote", action="store_true", help="使用配置中的 remote.token 或 token_env 拉取远程发票夹")
    p_scan.add_argument("--remote-curl", default=None, help="远程发票夹查询 cURL 字符串（或 @文件路径）")
    p_scan.add_argument("--remote-token", default=None, help="远程发票夹登录令牌")
    p_scan.add_argument("--remote-base", default=None, help="自定义远程发票夹服务地址")
    p_scan.add_argument("--dept", default=None, help="报销部门")
    p_scan.add_argument("--person", default=None, help="报销人")
    p_scan.add_argument("--date", default=None, help="制单日期（默认今天）")
    p_scan.add_argument("--config", default=None, help="配置文件路径（默认读取 settings.local.json 或示例配置）")
    p_scan.set_defaults(func=cmd_scan)

    p_build = sub.add_parser("build", help="根据 manifest.json 原生渲染报销单封面并合成可打印 A4 PDF")
    p_build.add_argument("manifest", help="manifest.json 文件路径或其所在目录")
    p_build.add_argument("-o", "--out", default=None, help="输出 PDF 路径")
    p_build.add_argument("--dept", default=None, help="覆盖报销部门并写回清单")
    p_build.add_argument("--person", default=None, help="覆盖报销人并写回清单")
    p_build.add_argument("--date", default=None, help="覆盖制单日期并写回清单")
    p_build.add_argument("--font", default=None, help="可选自定义宋体 TTF/TTC 路径")
    p_build.add_argument("--preview", action="store_true", help="同时渲染每页 150dpi 预览 PNG 供视觉核验")
    p_build.add_argument("--config", default=None, help="配置文件路径（默认读取 settings.local.json 或示例配置）")
    p_build.set_defaults(func=cmd_build)
    return ap


def main() -> None:
    _configure_stdio()
    args = build_parser().parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
