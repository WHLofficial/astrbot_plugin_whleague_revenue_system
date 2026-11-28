#!/usr/bin/env python3
"""v16 迁移演练：只读复制生产库 → 在副本上跑 v16 → 打印核对表。

用法（在插件仓根目录）：
    python scripts/rehearse_v16.py "D:/path/revenue_system.db"
    python scripts/rehearse_v16.py "D:/path/revenue_system.db" --expect-matches 226 --expect-season 9
    python scripts/rehearse_v16.py "D:/path/revenue_system.db" --workdir D:/tmp/rehearsal --keep

安全边界与 v15 脚本一致：源库只读、迁移只作用于副本、前后比对源库 SHA256。
"""

from __future__ import annotations

import argparse
import asyncio
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
PLUGINS_DIR = PLUGIN_ROOT.parent
SCRIPTS_DIR = Path(__file__).resolve().parent
for path in (str(PLUGIN_ROOT), str(PLUGINS_DIR), str(SCRIPTS_DIR)):
    if path not in sys.path:
        sys.path.insert(0, path)

from rehearse_v15 import (  # noqa: E402
    CORE_TABLES,
    OLD_TABLES,
    _check,
    _columns,
    _copy_readonly,
    _fmt_dist,
    _migrate_copy,
    _print_snapshot,
    _sha256,
    _snapshot,
)


def _stage_snapshot(conn: sqlite3.Connection) -> dict:
    snap = _snapshot(conn)
    cols = _columns(conn, "matches")
    if not {"stage_id", "stage_kind", "stage_round"} <= cols:
        snap["stage_ids"] = []
        snap["stage_kinds"] = []
        snap["stage_rounds"] = []
        snap["bad_stage"] = -1
        snap["round_mismatch"] = -1
        return snap
    snap["stage_ids"] = list(
        conn.execute("SELECT stage_id, COUNT(*) FROM matches GROUP BY stage_id ORDER BY stage_id")
    )
    snap["stage_kinds"] = list(
        conn.execute("SELECT stage_kind, COUNT(*) FROM matches GROUP BY stage_kind ORDER BY stage_kind")
    )
    snap["stage_rounds"] = list(
        conn.execute(
            "SELECT stage_id, stage_round, COUNT(*) FROM matches "
            "GROUP BY stage_id, stage_round ORDER BY stage_id, stage_round"
        )
    )
    snap["bad_stage"] = conn.execute(
        "SELECT COUNT(*) FROM matches WHERE stage_id IS NULL OR stage_kind IS NULL OR stage_round IS NULL"
    ).fetchone()[0]
    snap["round_mismatch"] = conn.execute(
        "SELECT COUNT(*) FROM matches WHERE round_no != stage_round"
    ).fetchone()[0]
    return snap


def _print_stage_snapshot(label: str, snap: dict) -> None:
    _print_snapshot(label, snap)
    print(f"  stage_id      : {_fmt_dist(snap['stage_ids'])}")
    print(f"  stage_kind    : {_fmt_dist(snap['stage_kinds'])}")
    print(f"  stage_round   : {len(snap['stage_rounds'])} 组")
    print(f"  bad_stage     : {snap['bad_stage']}")
    print(f"  round_mismatch: {snap['round_mismatch']}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="v16 迁移演练（只读源库，只迁移副本）")
    parser.add_argument("source", help="生产 SQLite 文件路径")
    parser.add_argument("--workdir", help="副本目录（默认系统临时目录）")
    parser.add_argument("--keep", action="store_true", help="结束后保留副本")
    parser.add_argument("--expect-matches", type=int, help="期望迁移后 matches 行数")
    parser.add_argument("--expect-season", type=int, help="期望迁移后 season_number")
    args = parser.parse_args(argv)

    src = Path(args.source).expanduser().resolve()
    if not src.is_file():
        print(f"❌ 源库不存在：{src}")
        return 2
    if src.stat().st_size == 0:
        print(f"❌ 源库是 0 字节空库：{src}")
        return 2

    workdir = Path(args.workdir).expanduser().resolve() if args.workdir else Path(
        tempfile.mkdtemp(prefix="whl-v16-rehearsal-")
    )
    workdir.mkdir(parents=True, exist_ok=True)
    copy_path = workdir / "revenue_system.rehearsal.db"
    if copy_path.resolve() == src:
        print("❌ 副本路径不能等于源库")
        return 2
    if copy_path.exists():
        copy_path.unlink()

    before_hash = _sha256(src)
    print("=== v16 迁移演练 ===")
    print(f"源库   : {src}")
    print(f"副本   : {copy_path}")
    print(f"SHA256 : {before_hash}")

    try:
        _copy_readonly(src, copy_path)
    except Exception as e:
        print(f"❌ 只读复制失败：{type(e).__name__}: {e}")
        return 1

    with sqlite3.connect(str(copy_path)) as conn:
        before = _stage_snapshot(conn)
    _print_stage_snapshot("迁移前（副本）", before)

    print("\n[迁移] 正在对副本执行 init_schema() …")
    try:
        asyncio.run(_migrate_copy(copy_path))
    except Exception as e:
        print(f"❌ 迁移失败：{type(e).__name__}: {e}")
        print(f"副本保留在：{copy_path}")
        return 1

    with sqlite3.connect(str(copy_path)) as conn:
        after = _stage_snapshot(conn)
    _print_stage_snapshot("迁移后（副本）", after)

    print("\n[校验]")
    ok = True
    ok &= _check("schema_version", str(after["schema_version"]) == "16", str(after["schema_version"]))
    ok &= _check(
        "核心表",
        set(after["tables"]) == CORE_TABLES,
        f"{sorted(after['tables'])}",
    )
    ok &= _check(
        "旧表已删",
        not (set(after["tables"]) & OLD_TABLES),
        f"残留={sorted(set(after['tables']) & OLD_TABLES) or '无'}",
    )
    ok &= _check(
        "matches 行数不变",
        before["matches"] == after["matches"],
        f"{before['matches']} -> {after['matches']}",
    )
    ok &= _check("stage 字段无 NULL", after["bad_stage"] == 0, str(after["bad_stage"]))
    ok &= _check(
        "round_no == stage_round",
        after["round_mismatch"] == 0,
        str(after["round_mismatch"]),
    )
    ok &= _check(
        "weather 计数不变",
        before["weather"] == after["weather"],
        f"{before['weather']} -> {after['weather']}",
    )
    ok &= _check(
        "result 计数不变",
        before["results"] == after["results"],
        f"{before['results']} -> {after['results']}",
    )
    if before["tour_match_ids"] is not None:
        ok &= _check(
            "tour_match_id 计数不变",
            before["tour_match_ids"] == after["tour_match_ids"],
            f"{before['tour_match_ids']} -> {after['tour_match_ids']}",
        )
    ok &= _check(
        "tournament_id 无 NULL",
        not any(k is None for k, _ in after["tournaments"]),
        _fmt_dist(after["tournaments"]),
    )
    ok &= _check(
        "leg 无 NULL",
        not any(k is None for k, _ in after["legs"]),
        _fmt_dist(after["legs"]),
    )
    ok &= _check("integrity_check", after["integrity"] == "ok", str(after["integrity"]))
    ok &= _check("foreign_key_check", after["fk_violations"] == 0, str(after["fk_violations"]))

    if args.expect_matches is not None:
        ok &= _check(
            "期望 matches 行数",
            after["matches"] == args.expect_matches,
            f"{after['matches']} (期望 {args.expect_matches})",
        )
    if args.expect_season is not None:
        seasons = [k for k, _ in after["seasons"]]
        ok &= _check(
            "期望 season_number",
            seasons == [args.expect_season],
            f"{seasons} (期望 [{args.expect_season}])",
        )

    after_hash = _sha256(src)
    source_unchanged = before_hash == after_hash
    print(f"\n源库 SHA256 {'未变' if source_unchanged else '已变'}：{after_hash}")
    if not source_unchanged:
        print("  ⚠️ 源库在演练期间被外部写入（生产流量）；脚本只以 mode=ro 打开源库，未写源库。")

    if ok and not args.keep:
        shutil.rmtree(workdir, ignore_errors=True)
        print("\n结论：✅ 演练通过；副本已清理。")
        return 0
    if ok:
        print(f"\n结论：✅ 演练通过；副本保留在：{copy_path}")
        return 0
    print(f"\n结论：❌ 有校验未通过；副本保留在：{copy_path}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
