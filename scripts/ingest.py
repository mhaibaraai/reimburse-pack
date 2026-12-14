# -*- coding: utf-8 -*-
"""Ticket ingestion: local folder scanner (PDF/Image/HEIC) and configurable remote invoice downloader."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any
import urllib.parse
import urllib.request

import pymupdf

IMG_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
HEIC_EXTS = {".heic", ".heif"}
ALL_TICKET_EXTS = {".pdf"} | IMG_EXTS | HEIC_EXTS
HTTP_TIMEOUT = 30

CN_DIGIT = {"零": 0, "壹": 1, "贰": 2, "叁": 3, "肆": 4, "伍": 5, "陆": 6, "柒": 7, "捌": 8, "玖": 9}
CN_UNIT = {"拾": 10, "佰": 100, "仟": 1000}

DEFAULT_REMOTE_FIELDS = {
    "deleted": "isDeleted",
    "founder": "creatorName",
    "title": "title",
    "amount": "amount",
    "bill_time": "billTime",
    "seller": "seller",
    "memo": "memo",
    "invoice_files": "files",
    "attachment_files": "attachments",
    "file_id": "fileId",
    "file_name": "fileName",
}


def nat_sort_key(p: Path) -> tuple[int, str]:
    m = re.match(r"(\d+)", p.name)
    return (int(m.group(1)) if m else 9999, p.name)


def norm_date(raw: str) -> str:
    s = raw.strip()
    if not s:
        return ""
    m8 = re.match(r"^(\d{4})(\d{2})(\d{2})$", s)
    if m8:
        return f"{m8.group(1)}.{m8.group(2)}.{m8.group(3)}"
    m = re.match(r"(\d{4})[-./年](\d{1,2})[-./月](\d{1,2})", s)
    if m:
        return f"{m.group(1)}.{int(m.group(2)):02d}.{int(m.group(3)):02d}"
    return s.replace("年", ".").replace("月", ".").replace("日", "").replace("-", ".").strip(".")


def convert_heic_to_png(src: Path, dst: Path | None = None) -> Path:
    """Convert .heic/.heif to .png across platforms without mandatory extra packages."""
    target = dst or src.with_suffix(".png")
    try:
        import pillow_heif  # type: ignore
        from PIL import Image  # type: ignore

        heif = pillow_heif.read_heif(str(src))
        Image.frombytes(heif.mode, heif.size, heif.data, "raw").save(str(target), format="PNG")
        return target
    except ImportError:
        pass

    sips = shutil.which("sips")
    if sips:
        subprocess.run(
            [sips, "-s", "format", "png", str(src), "--out", str(target)],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20,
        )
        return target

    for tool in ("magick", "heif-convert"):
        exe = shutil.which(tool)
        if exe:
            subprocess.run([exe, str(src), str(target)], check=True, stdout=subprocess.DEVNULL, timeout=20)
            return target

    raise RuntimeError(f"无法转换 HEIC 图片 {src.name}：请安装 `pip install pillow-heif` 或转为 PNG/JPG")


def cn_to_amount(s: str) -> float | None:
    s = s.replace("整", "").replace("正", "").replace("圆", "元")
    yuan_s, frac_s = s.split("元", 1) if "元" in s else (s, "")
    total = section = num = 0
    for ch in yuan_s:
        if ch in CN_DIGIT:
            num = CN_DIGIT[ch]
        elif ch in CN_UNIT:
            section += (num or 1) * CN_UNIT[ch]
            num = 0
        elif ch == "万":
            total += (section + num) * 10000
            section = num = 0
        elif ch == "亿":
            total = (total + section + num) * 100000000
            section = num = 0
    total += section + num
    if not total and not frac_s:
        return None
    frac = 0
    m_jiao = re.search(r"([零壹贰叁肆伍陆柒捌玖])角", frac_s)
    m_fen = re.search(r"([零壹贰叁肆伍陆柒捌玖])分", frac_s)
    if m_jiao:
        frac += CN_DIGIT[m_jiao.group(1)] * 10
    if m_fen:
        frac += CN_DIGIT[m_fen.group(1)]
    return round(total + frac / 100.0, 2)


def _match_pdf_amount(text: str) -> tuple[float | None, bool]:
    m = re.search(r"票\s*价\s*[:：]?\s*[￥¥]\s*([0-9]+(?:\.[0-9]{1,2})?)", text)
    if m:
        return float(m.group(1)), False
    m_pj = re.search(r"票\s*价", text)
    if m_pj:
        amts = re.findall(r"[￥¥]\s*([0-9]+(?:\.[0-9]{1,2})?)", text[m_pj.start() :])
        if amts:
            return float(amts[-1]), False
    m_cap = re.search(r"价税合计[（(]大写[)）]\s*([零壹贰叁肆伍陆柒捌玖拾佰仟万亿元圆角分整正]{2,30})", text)
    if m_cap:
        val = cn_to_amount(m_cap.group(1))
        if val is not None:
            return val, False
    for pat in (
        r"[(（]\s*小\s*写\s*[)）]\s*[￥¥]\s*([0-9]+(?:\.[0-9]{1,2})?)",
        r"合\s*计\s*([0-9]+(?:\.[0-9]{1,2})?)\s*元",
    ):
        m2 = re.search(pat, text)
        if m2:
            return float(m2.group(1)), False
    all_amts = re.findall(r"[￥¥]\s*([0-9]+(?:\.[0-9]{1,2})?)", text)
    return (float(all_amts[-1]), True) if all_amts else (None, False)


def extract_pdf_fields(pdf: Path) -> dict:
    with pymupdf.open(str(pdf)) as doc:
        text = re.sub(r"[ \t]+", " ", " ".join(pg.get_text("text", sort=True) for pg in doc))

    amount, guessed = _match_pdf_amount(text)
    biz_date = inv_date = ""
    for dm in re.finditer(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日", text):
        d = f"{dm.group(1)}.{int(dm.group(2)):02d}.{int(dm.group(3)):02d}"
        if "开票日" in text[max(0, dm.start() - 14) : dm.start()]:
            inv_date = inv_date or d
        else:
            biz_date = biz_date or d
    if not biz_date:
        rm = re.search(r"(\d{4})-(\d{2})-(\d{2})\s*至\s*(\d{4})-(\d{2})-(\d{2})", text)
        if rm:
            biz_date = f"{rm.group(1)}.{rm.group(2)}.{rm.group(3)}-{rm.group(4)}.{rm.group(5)}.{rm.group(6)}"

    names = re.findall(
        r"名称[:：]\s*([\u4e00-\u9fa5A-Za-z0-9（）()·]{4,40}?(?:公司|中心|酒店|宾馆|店|厂|院|所))",
        text,
    )
    fm = re.search(r"((?:US\$|\$|USD\s*|EUR\s*|HK\$)\s*[0-9]+(?:\.[0-9]{2}))", text)
    foreign = fm.group(1).replace(" ", "") if fm else ""
    if foreign.startswith("$"):
        foreign = "US" + foreign

    return {
        "text": text,
        "amount": amount,
        "guessed": guessed,
        "biz_date": biz_date or inv_date,
        "seller": names[-1] if names else "",
        "foreign_amount": foreign,
    }


def classify_ticket(haystack: str, cfg: dict) -> tuple[str, str, str]:
    """Return (kind, category_path, ai_tool_label)."""
    low = re.sub(r"[_-]+", " ", haystack.lower())
    kind, cat = "待定", ""
    for rule in cfg.get("rules", []):
        if any(kw.lower() in low for kw in rule.get("keywords", [])):
            kind = rule.get("kind") or rule.get("票种", "待定")
            cat = rule.get("category", "")
            break

    ai_cat = cfg.get("ai_category", "")
    is_ai = kind == "AI工具" or (ai_cat and cat == ai_cat) or cat.endswith("/AI工具")
    tool_label = ""
    if is_ai:
        for t in cfg.get("ai_tools", []):
            if any(kw.lower() in low for kw in t.get("keywords", [])):
                tool_label = t["label"]
                cat = cat or ai_cat
                kind = "AI工具"
                break
    return kind, cat, tool_label


def _resolve_path(obj: Any, path: str) -> Any:
    cur = obj
    for part in path.split("."):
        if isinstance(cur, list) and part.isdigit():
            idx = int(part)
            cur = cur[idx] if 0 <= idx < len(cur) else None
        elif isinstance(cur, dict):
            cur = cur.get(part)
        else:
            return None
        if cur is None:
            return None
    return cur


def _extract_base_from_url(raw_url: str, query_path: str) -> str:
    clean = raw_url.split("?", 1)[0].rstrip("/")
    qpath = query_path.strip()
    if qpath and clean.endswith(qpath.rstrip("/")):
        return clean[: -len(qpath.rstrip("/"))].rstrip("/")
    parsed = urllib.parse.urlsplit(clean)
    return f"{parsed.scheme}://{parsed.netloc}"


def parse_remote_curl(curl_str: str, remote_cfg: dict) -> tuple[str, dict[str, str]]:
    """Extract base server URL and allowed headers from a pasted cURL command."""
    default_base = str(remote_cfg.get("base_url") or "").rstrip("/")
    base_pattern = remote_cfg.get("base_pattern")
    query_path = str(remote_cfg.get("query_path") or "")

    base_url = ""
    if base_pattern:
        m = re.search(base_pattern, curl_str)
        if m:
            base_url = m.group(0).rstrip("/")
    if not base_url:
        url_m = re.search(r"https?://[^\s'\"]+", curl_str)
        if url_m:
            base_url = _extract_base_from_url(url_m.group(0), query_path)
    base_url = base_url or default_base
    if not base_url:
        raise ValueError("未能在 cURL 或配置中确定远程服务地址 base_url")

    headers = {str(k): str(v) for k, v in (remote_cfg.get("default_headers") or {"Content-Type": "application/json", "Accept": "*/*"}).items()}
    auth_header = str(remote_cfg.get("auth_header") or "token")
    allowed = {str(h).lower() for h in (remote_cfg.get("allowed_headers") or ["token", "authorization", "cookie", "referer", "user-agent"])}
    allowed.add(auth_header.lower())

    for hm in re.finditer(r"(?:-H|--header)\s+['\"]([^:'\"]+):\s*([^'\"]+)['\"]", curl_str):
        k, v = hm.group(1).strip(), hm.group(2).strip()
        if k.lower() in allowed:
            headers[k] = v

    if auth_header.lower() not in {k.lower() for k in headers}:
        raise ValueError(f"未在 cURL 中识别到 `-H '{auth_header}: ...'` 认证请求头")
    return base_url, headers


def _http_bytes(url: str, headers: dict[str, str], payload: bytes | None = None) -> bytes:
    req = urllib.request.Request(url, data=payload, headers=headers, method="POST" if payload is not None else "GET")
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
        return resp.read()


def _download_remote_files(
    rows: list[dict],
    base_url: str,
    headers: dict[str, str],
    out_dir: Path,
    remote_cfg: dict,
    fields: dict[str, str],
) -> dict[int, list[dict]]:
    tickets_dir = out_dir / "tickets"
    tickets_dir.mkdir(parents=True, exist_ok=True)
    dl_headers = {k: v for k, v in headers.items() if k.lower() != "content-type"}
    dl_tpl = str(remote_cfg.get("download_path") or "/file/download?fileId={file_id}")

    tasks: list[tuple[int, str, str, Path]] = []
    seq = 1
    for r_idx, row in enumerate(rows):
        raw_title = str(row.get(fields["title"]) or f"ticket_{r_idx + 1}").strip()
        safe = re.sub(r"[^\w\u4e00-\u9fa5.-]+", "_", raw_title)
        for role, field_key in (("invoice", fields["invoice_files"]), ("attachment", fields["attachment_files"])):
            for fobj in row.get(field_key) or []:
                fid = fobj.get(fields["file_id"])
                if fid:
                    fname = str(fobj.get(fields["file_name"]) or ".png")
                    ext = Path(fname).suffix.lower() or ".png"
                    tasks.append((r_idx, role, str(fid), tickets_dir / f"{seq:02d}_{safe}_{role}{ext}"))
                    seq += 1

    def _fetch(task: tuple[int, str, str, Path]) -> tuple[int, str, Path]:
        r_idx, role, fid, dest = task
        url = base_url.rstrip("/") + dl_tpl.format(file_id=urllib.parse.quote(fid, safe=""))
        dest.write_bytes(_http_bytes(url, dl_headers))
        if dest.suffix.lower() in HEIC_EXTS:
            png = convert_heic_to_png(dest)
            dest.unlink(missing_ok=True)
            dest = png
        return r_idx, role, dest

    grouped: dict[int, list[dict]] = {i: [] for i in range(len(rows))}
    if not tasks:
        return grouped
    with ThreadPoolExecutor(max_workers=min(8, max(1, len(tasks)))) as pool:
        for r_idx, role, saved in pool.map(_fetch, tasks):
            grouped[r_idx].append({"path": str(saved.relative_to(out_dir)), "role": role, "count": 1})
    return grouped


def scan_remote(base_url: str, headers: dict[str, str], out_dir: Path, cfg: dict) -> tuple[list[dict], str]:
    """Query remote invoice folder via config-driven protocol and download attachments concurrently."""
    remote_cfg = cfg.get("remote") or {}
    query_path = str(remote_cfg.get("query_path") or "")
    if not query_path:
        raise ValueError("配置缺少 remote.query_path，请参考 references/configuration.md 完成远程配置")

    fields = {**DEFAULT_REMOTE_FIELDS, **(remote_cfg.get("fields") or {})}
    payload_obj = remote_cfg.get("query_payload")
    payload = json.dumps(payload_obj).encode("utf-8") if payload_obj is not None else None
    raw = json.loads(_http_bytes(f"{base_url.rstrip('/')}{query_path}", headers, payload).decode("utf-8"))

    code_field = remote_cfg.get("code_field")
    success_code = remote_cfg.get("success_code")
    if code_field and success_code is not None and raw.get(code_field) != success_code:
        msg_field = str(remote_cfg.get("message_field") or "msg")
        raise RuntimeError(f"远程发票夹查询失败: {raw.get(msg_field) or raw}")

    rows_path = str(remote_cfg.get("rows_path") or "rows")
    raw_rows = _resolve_path(raw, rows_path)
    if not isinstance(raw_rows, list):
        raise RuntimeError(f"远程响应中未在路径 `{rows_path}` 找到列表数据")

    deleted_key = fields["deleted"]
    rows = [r for r in raw_rows if isinstance(r, dict) and not r.get(deleted_key)]
    rows.sort(key=lambda r: (str(r.get(fields["bill_time"]) or ""), str(r.get(fields["title"]) or "")))
    if not rows:
        raise SystemExit("远程发票夹中没有待报销的票据记录")

    downloaded = _download_remote_files(rows, base_url, headers, out_dir, remote_cfg, fields)
    founder = ""
    items: list[dict] = []
    for idx, row in enumerate(rows, 1):
        founder = founder or str(row.get(fields["founder"]) or "").strip()
        title = str(row.get(fields["title"]) or f"票据{idx}").strip()
        amt = float(row.get(fields["amount"]) or 0.0)
        bdate = norm_date(str(row.get(fields["bill_time"]) or "").split(" ")[0])
        seller = str(row.get(fields["seller"]) or "").strip()
        files = downloaded[idx - 1]

        pdf_text = foreign = ""
        for f in files:
            fp = out_dir / f["path"]
            if fp.suffix.lower() == ".pdf":
                info = extract_pdf_fields(fp)
                pdf_text += " " + info["text"]
                foreign = foreign or info["foreign_amount"]
                bdate = bdate or info["biz_date"]

        kind, cat, tool = classify_ticket(f"{title} {seller} {pdf_text}", cfg)
        only_img = bool(files) and all(Path(f["path"]).suffix.lower() != ".pdf" for f in files)
        warns = ([] if cat else ["未能自动匹配财务科目，请指定 category"]) + (
            ["海外 AI 工具截图请核对并补充实付外币金额（foreign_amount，如 US$20.00）"]
            if kind == "AI工具" and only_img and not foreign else []
        )
        items.append({
            "id": idx, "title": title, "kind": kind, "biz_date": bdate,
            "seller": seller, "invoice_amount": amt, "reimburse_amount": amt,
            "foreign_amount": foreign, "category": cat, "tool": tool, "is_substitute": False,
            "note": str(row.get(fields["memo"]) or "").strip(), "include": True, "needs_vision": only_img,
            "files": files, "warnings": warns,
        })
    return items, founder


def _scan_one_local_file(idx: int, fpath: Path, out_dir: Path, conv_dir: Path, cfg: dict) -> dict:
    actual = fpath
    if fpath.suffix.lower() in HEIC_EXTS:
        conv_dir.mkdir(parents=True, exist_ok=True)
        actual = convert_heic_to_png(fpath, conv_dir / f"{fpath.stem}.png")
    try:
        rel_str = str(actual.resolve().relative_to(out_dir.resolve()))
    except ValueError:
        rel_str = str(actual.resolve())

    att_kws = cfg.get("attachment_keywords", [])
    if actual.suffix.lower() != ".pdf":
        is_att = any(k in fpath.stem for k in att_kws)
        kind, cat, tool = classify_ticket(fpath.stem, cfg)
        dm = re.search(r"(20\d{6})", fpath.stem)
        return {
            "id": idx, "title": fpath.stem, "kind": kind, "biz_date": norm_date(dm.group(1)) if dm else "",
            "seller": "", "invoice_amount": 0.0, "reimburse_amount": 0.0, "foreign_amount": "",
            "category": cat, "tool": tool, "is_substitute": False, "note": "", "include": not is_att,
            "needs_vision": True, "files": [{"path": rel_str, "role": "attachment" if is_att else "invoice", "count": 1}],
            "warnings": ["图片凭证无文本层，请核对日期、金额与是否并入主票"],
        }

    info = extract_pdf_fields(actual)
    hay = f"{fpath.stem} {info['text']}"
    is_att = any(k in hay for k in att_kws)
    kind, cat, tool = classify_ticket(hay, cfg)
    warns: list[str] = []
    if info["amount"] is None and not is_att:
        warns.append("PDF 未提取到金额，请核对补填")
    elif info["guessed"]:
        warns.append("金额按备选规则提取，请核对")
    if not cat and not is_att:
        warns.append("未能自动匹配财务科目，请确认")
    amt = info["amount"] or 0.0
    return {
        "id": idx, "title": fpath.stem, "kind": "行程单/附件" if is_att else kind,
        "biz_date": info["biz_date"], "seller": info["seller"], "invoice_amount": amt, "reimburse_amount": amt,
        "foreign_amount": info["foreign_amount"], "category": cat, "tool": tool, "is_substitute": False,
        "note": "", "include": not is_att, "needs_vision": False,
        "files": [{"path": rel_str, "role": "itinerary" if is_att else "invoice", "count": 1}], "warnings": warns,
    }


def scan_local_folder(folder: Path, out_dir: Path, cfg: dict) -> list[dict]:
    raw_files = sorted(
        (p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in ALL_TICKET_EXTS and not p.name.startswith((".", "~$"))),
        key=nat_sort_key,
    )
    if not raw_files:
        raise SystemExit(f"目录 {folder} 中未找到票据文件（支持 PDF / PNG / JPG / WEBP / HEIC）")
    conv_dir = out_dir / "converted"
    return [_scan_one_local_file(i, fp, out_dir, conv_dir, cfg) for i, fp in enumerate(raw_files, 1)]
