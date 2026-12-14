# -*- coding: utf-8 -*-
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from unittest import mock

import pymupdf

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from pdf_engine import A4_H, A4_W, CoverLine, compose_bundle_pdf, digits_of, load_fonts, to_capital_slots  # noqa: E402
from reimburse import (  # noqa: E402
    aggregate_manifest,
    classify_ticket,
    cn_to_amount,
    load_json,
    merge_date_spans,
    parse_remote_curl,
    resolve_config_path,
    resolve_remote_token,
    scan_local_folder,
    scan_remote,
    sum_foreign_amounts,
)


class TestReimburseEngine(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = load_json(ROOT / "assets" / "config.example.json")

    def test_resolve_config_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "assets").mkdir()
            example = root / "assets" / "config.example.json"
            example.write_text("{}", encoding="utf-8")

            self.assertEqual(resolve_config_path(None, root=root, environ={}), example)

            local = root / "settings.local.json"
            local.write_text("{}", encoding="utf-8")
            self.assertEqual(resolve_config_path(None, root=root, environ={}), local)

            env_cfg = root / "env.json"
            env_cfg.write_text("{}", encoding="utf-8")
            self.assertEqual(
                resolve_config_path(None, root=root, environ={"REIMBURSE_PACK_CONFIG": str(env_cfg)}),
                env_cfg.resolve(),
            )

            explicit = root / "explicit.json"
            explicit.write_text("{}", encoding="utf-8")
            self.assertEqual(
                resolve_config_path(str(explicit), root=root, environ={"REIMBURSE_PACK_CONFIG": str(env_cfg)}),
                explicit.resolve(),
            )

    def test_resolve_remote_token_mutually_exclusive(self) -> None:
        self.assertEqual(
            resolve_remote_token({"token_env": "MY_TOK"}, environ={"MY_TOK": "abc123"}),
            "abc123",
        )
        self.assertEqual(
            resolve_remote_token({"token": "direct-tok"}, environ={}),
            "direct-tok",
        )
        self.assertEqual(
            resolve_remote_token({"token": "direct-tok"}, explicit_token="cli-tok", environ={}),
            "cli-tok",
        )
        with self.assertRaises(ValueError):
            resolve_remote_token({"token": "a", "token_env": "B"}, environ={"B": "b"})
        with self.assertRaises(ValueError):
            resolve_remote_token({"token": "bad token"}, environ={})
        with self.assertRaises(ValueError):
            resolve_remote_token({"token_env": "MISSING_TOK"}, environ={})

    def test_anti_tamper_capital_slots(self) -> None:
        self.assertEqual(
            to_capital_slots(600.00),
            "× 万 × 仟 陆 佰 零 拾 零 元 零 角 零 分",
        )
        self.assertEqual(
            to_capital_slots(5515.96),
            "× 万 伍 仟 伍 佰 壹 拾 伍 元 玖 角 陆 分",
        )
        self.assertEqual(
            to_capital_slots(550.00),
            "× 万 × 仟 伍 佰 伍 拾 零 元 零 角 零 分",
        )
        self.assertEqual(
            to_capital_slots(0.50),
            "× 万 × 仟 × 佰 × 拾 零 元 伍 角 零 分",
        )
        self.assertEqual(
            to_capital_slots(123456.78),
            "壹 拾 贰 万 叁 仟 肆 佰 伍 拾 陆 元 柒 角 捌 分",
        )
        with self.assertRaises(ValueError):
            to_capital_slots(-1.0)
        with self.assertRaises(ValueError):
            to_capital_slots(1000000.0)

    def test_digits_of_columns(self) -> None:
        self.assertEqual(digits_of(300.00), ["", "", "￥", "3", "0", "0", "0", "0"])
        self.assertEqual(digits_of(0.05), ["", "", "", "", "￥", "0", "0", "5"])
        self.assertEqual(digits_of(123456.78), ["￥1", "2", "3", "4", "5", "6", "7", "8"])

    def test_cn_to_amount_and_dates(self) -> None:
        self.assertEqual(cn_to_amount("肆拾肆圆玖角整"), 44.90)
        self.assertEqual(cn_to_amount("贰仟零玖拾伍元叁角贰分"), 2095.32)
        self.assertEqual(
            merge_date_spans(["2026-11-29", "2026.10.27", "2026年10月28日"]),
            "2026.10.27-2026.11.29",
        )
        self.assertEqual(merge_date_spans(["2026-10-12"]), "2026.10.12")

    def test_parse_remote_curl(self) -> None:
        remote_cfg = self.cfg["remote"]
        sample = (
            "curl 'https://invoice.example.invalid/api/invoices/query' "
            "-H 'token: test-token-123' -H 'X-Ignored: nope' -H 'Referer: https://invoice.example.invalid/'"
        )
        base, headers = parse_remote_curl(sample, remote_cfg)
        self.assertEqual(base, "https://invoice.example.invalid/api")
        self.assertEqual(headers["token"], "test-token-123")
        self.assertEqual(headers["Referer"], "https://invoice.example.invalid/")
        self.assertNotIn("X-Ignored", headers)

        with self.assertRaises(ValueError):
            parse_remote_curl("curl 'https://invoice.example.invalid/api/invoices/query'", remote_cfg)

    def test_scan_remote_with_mock_http_server(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            sample_pdf = tdir / "src.pdf"
            doc = pymupdf.open()
            pg = doc.new_page(width=400, height=250)
            pg.insert_text((30, 80), "Anthropic Claude Pro US$20.00", fontname="helv", fontsize=12)
            doc.save(str(sample_pdf))
            doc.close()
            pdf_bytes = sample_pdf.read_bytes()

            class Handler(BaseHTTPRequestHandler):
                def log_message(self, format: str, *args: object) -> None:
                    return

                def do_POST(self) -> None:
                    length = int(self.headers.get("Content-Length") or 0)
                    if length:
                        self.rfile.read(length)
                    if self.path == "/api/invoices/query" and self.headers.get("token") == "mock-tok":
                        body = json.dumps({
                            "code": 200,
                            "data": {
                                "rows": [
                                    {
                                        "isDeleted": False,
                                        "creatorName": "测试用户",
                                        "title": "Claude Pro 订阅",
                                        "amount": 145.5,
                                        "billTime": "2026-11-10 10:00:00",
                                        "seller": "Anthropic",
                                        "memo": "",
                                        "files": [{"fileId": "f1", "fileName": "receipt.pdf"}],
                                        "attachments": [],
                                    },
                                    {
                                        "isDeleted": True,
                                        "title": "已删除记录",
                                        "amount": 99.0,
                                    },
                                ]
                            },
                        }).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                    else:
                        self.send_response(401)
                        self.send_header("Content-Length", "0")
                        self.end_headers()

                def do_GET(self) -> None:
                    if self.path == "/api/files/download?fileId=f1":
                        self.send_response(200)
                        self.send_header("Content-Type", "application/pdf")
                        self.send_header("Content-Length", str(len(pdf_bytes)))
                        self.end_headers()
                        self.wfile.write(pdf_bytes)
                    else:
                        self.send_response(404)
                        self.send_header("Content-Length", "0")
                        self.end_headers()

            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                out_dir = tdir / "out"
                out_dir.mkdir()
                items, founder = scan_remote(
                    f"http://127.0.0.1:{port}/api",
                    {"Content-Type": "application/json", "token": "mock-tok"},
                    out_dir,
                    self.cfg,
                )
            finally:
                server.shutdown()
                server.server_close()

            self.assertEqual(founder, "测试用户")
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["category"], "研发费用/AI工具")
            self.assertEqual(items[0]["tool"], "Claude Pro/Anthropic")
            self.assertEqual(items[0]["foreign_amount"], "US$20.00")
            self.assertEqual(items[0]["biz_date"], "2026.11.10")
            self.assertTrue((out_dir / items[0]["files"][0]["path"]).is_file())

    def test_ai_tool_split_foreign_sum_and_ticket_ordering(self) -> None:
        self.assertEqual(sum_foreign_amounts(["$20.00", "US$20.00"]), "US$40.00")
        kind, cat, tool = classify_ticket("Claude Pro 20261027", self.cfg)
        self.assertEqual((kind, cat, tool), ("AI工具", "研发费用/AI工具", "Claude Pro/Anthropic"))

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            for name in ("c_att1.png", "c_inv2.png", "c_inv1.png", "c_att2.png", "g_inv1.png", "sub.pdf"):
                (base / name).write_bytes(b"x")

            manifest = {
                "items": [
                    {
                        "id": 1,
                        "title": "Claude Oct",
                        "biz_date": "2026.10.27",
                        "category": "研发费用/AI工具",
                        "tool": "Claude Pro/Anthropic",
                        "invoice_amount": 150.0,
                        "reimburse_amount": 150.0,
                        "foreign_amount": "$20.00",
                        "include": True,
                        "files": [
                            {"path": "c_att1.png", "role": "attachment", "count": 1},
                            {"path": "c_inv1.png", "role": "invoice", "count": 1},
                        ],
                    },
                    {
                        "id": 2,
                        "title": "Claude Nov",
                        "biz_date": "2026.11.29",
                        "category": "研发费用/AI工具",
                        "tool": "Claude Pro/Anthropic",
                        "invoice_amount": 150.0,
                        "reimburse_amount": 150.0,
                        "foreign_amount": "US$20.00",
                        "include": True,
                        "files": [
                            {"path": "c_inv2.png", "role": "invoice", "count": 1},
                            {"path": "c_att2.png", "role": "attachment", "count": 1},
                        ],
                    },
                    {
                        "id": 3,
                        "title": "ChatGPT Oct",
                        "biz_date": "2026.10.28",
                        "category": "研发费用/AI工具",
                        "tool": "ChatGPT Plus/OpenAI",
                        "invoice_amount": 150.0,
                        "reimburse_amount": 150.0,
                        "foreign_amount": "US$19.99",
                        "include": True,
                        "files": [{"path": "g_inv1.png", "role": "invoice", "count": 1}],
                    },
                    {
                        "id": 4,
                        "title": "Substitute Fuel",
                        "biz_date": "2026.09.21",
                        "category": "差旅费/差旅补贴",
                        "invoice_amount": 367.29,
                        "reimburse_amount": 275.00,
                        "is_substitute": True,
                        "include": True,
                        "files": [{"path": "sub.pdf", "role": "invoice", "count": 1}],
                    },
                ]
            }

            lines, ordered_files, ai_used, warns = aggregate_manifest(manifest, base)
            self.assertEqual(warns, [])
            self.assertEqual(ai_used, ["Claude Pro/Anthropic", "ChatGPT Plus/OpenAI"])
            self.assertEqual(len(lines), 3)
            self.assertEqual(
                lines[0],
                CoverLine(
                    date_span="2026.10.27-2026.11.29",
                    content="研发费用/AI工具（Claude Pro/Anthropic，实付US$40.00）",
                    amount=300.0,
                    ticket_count=4,
                ),
            )
            self.assertIn("实际发票金额为367.29元", lines[2].content)
            self.assertEqual(
                [p.name for p in ordered_files],
                ["c_inv1.png", "c_inv2.png", "c_att1.png", "c_att2.png", "g_inv1.png", "sub.pdf"],
            )

    def test_vector_pdf_single_and_double_block_and_local_scan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            inv_pdf = tdir / "01_invoice.pdf"
            doc = pymupdf.open()
            pg = doc.new_page(width=595, height=842)
            pg.insert_text((80, 260), "中国铁路 电子客票 2026年10月12日 票价:￥200.00", fontname="china-ss", fontsize=12)
            pg.set_cropbox(pymupdf.Rect(40, 200, 555, 560))
            doc.save(str(inv_pdf))
            doc.close()

            img_path = tdir / "02_Claude_Pro_20261027_订单详情.png"
            pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 300, 600), False)
            pix.clear_with(245)
            pix.save(str(img_path))

            scanned = scan_local_folder(tdir, tdir, self.cfg)
            self.assertEqual(len(scanned), 2)
            self.assertEqual(scanned[0]["invoice_amount"], 200.0)
            self.assertEqual(scanned[0]["biz_date"], "2026.10.12")

            out_single = tdir / "single.pdf"
            stats1 = compose_bundle_pdf(
                lines=[CoverLine("2026.10.12", "差旅费/火车票", 200.0, 2)],
                ticket_paths=[inv_pdf, img_path],
                out_pdf=out_single,
                dept="研发中心",
                person="测试员",
                made_date="2026年12月14日",
            )
            self.assertEqual(stats1, {"cover_blocks": 1, "ticket_pages": 2, "total_sheets": 2})
            with pymupdf.open(str(out_single)) as res1:
                self.assertEqual(len(res1), 2)
                self.assertAlmostEqual(res1[0].rect.width, A4_W, places=1)
                self.assertAlmostEqual(res1[0].rect.height, A4_H, places=1)
                p1_text = res1[0].get_text()
                self.assertIn("研发中心", p1_text)
                self.assertIn("测试员", p1_text)
                self.assertIn("贰 佰", p1_text)

            nine_lines = [
                CoverLine(f"2026.10.{i:02d}", f"差旅费/火车票（第{i}程）", 100.0, 1)
                for i in range(1, 10)
            ]
            out_double = tdir / "double.pdf"
            stats2 = compose_bundle_pdf(
                lines=nine_lines,
                ticket_paths=[inv_pdf, img_path],
                out_pdf=out_double,
                dept="研发中心",
                person="测试员",
                made_date="2026年12月14日",
            )
            self.assertEqual(stats2, {"cover_blocks": 2, "ticket_pages": 2, "total_sheets": 2})
            with pymupdf.open(str(out_double)) as res2:
                p1_text = res2[0].get_text()
                self.assertIn("柒 佰", p1_text)
                self.assertIn("贰 佰", p1_text)

    def test_load_fonts_skips_non_cjk_system_font_and_falls_back_to_china_ss(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            latin_font = Path(tmp) / "latin_only.ttf"
            latin_font.write_bytes(pymupdf.Font("helv").buffer)

            with (
                mock.patch("pdf_engine.platform.system", return_value="Linux"),
                mock.patch("pdf_engine._find_linux_cjk_serif", return_value=latin_font),
            ):
                fonts = load_fonts()
                self.assertIsNone(fonts.reg_buffer)
                self.assertTrue(all(fonts.regular.has_glyph(ord(ch)) > 0 for ch in "费用报销单研发中心贰佰"))

                out_pdf = Path(tmp) / "fallback.pdf"
                compose_bundle_pdf(
                    lines=[CoverLine("2026.10.12", "差旅费/火车票", 200.0, 1)],
                    ticket_paths=[],
                    out_pdf=out_pdf,
                    dept="研发中心",
                    person="测试员",
                    made_date="2026年12月14日",
                )
                with pymupdf.open(str(out_pdf)) as doc:
                    text = doc[0].get_text()
                    self.assertIn("研发中心", text)
                    self.assertIn("测试员", text)
                    self.assertIn("贰 佰", text)

    def test_cli_help_handles_non_utf8_stdout_encoding(self) -> None:
        env = {**os.environ, "PYTHONIOENCODING": "cp1252", "PYTHONUTF8": "0"}
        res = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "reimburse.py"), "--help"],
            capture_output=True,
            env=env,
            timeout=15,
            check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr.decode("utf-8", errors="replace"))
        self.assertIn("reimburse.py", res.stdout.decode("utf-8", errors="replace"))


if __name__ == "__main__":
    unittest.main()
