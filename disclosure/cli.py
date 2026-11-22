"""命令行入口。

示例：
  python3 -m disclosure review draft-a
  python3 -m disclosure review draft-a --json
  python3 -m disclosure audit
  python3 -m disclosure audit --groups draft-a,draft-b --json
  python3 -m disclosure published --scope newjoint
  python3 -m disclosure cross-table p24
  python3 -m disclosure rereview draft-a
  python3 -m disclosure exposures
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .data import DEFAULT_DATA_DIR, Dataset
from .errors import DisclosureError
from .review import Registry, ReviewEngine, render_decision


def _engine(args: argparse.Namespace) -> ReviewEngine:
    dataset = Dataset.load(Path(args.data) if args.data else DEFAULT_DATA_DIR)
    registry = Registry.load(Path(args.registry) if args.registry else None)
    engine = ReviewEngine(dataset, registry)
    if getattr(args, "exposure", None):
        for scope_id in args.exposure:
            engine.record_exposure(scope_id, reason="接管时人工确认的既有暴露")
    return engine


def _load_json(path: str) -> object:
    with Path(path).open(encoding="utf-8") as source:
        return json.load(source)


def _merge_facts(engine: ReviewEngine, path: str) -> list[str]:
    """读取经核实的归并/改界，改动本次采用的事实。

    格式：{"merge_people": [["P001","P002"], ...], "move_person": [["P003","E2"], ...],
           "rename_area": [["E1","E1N"], ...]}
    merge_people 会把同一总体内的多个内部主体作为同一人合并，取并集的服务与首个街区；
    move_person 把某人改到指定街区；rename_area 把街区更名。
    """
    content = _load_json(path)
    if not isinstance(content, dict):
        raise DisclosureError("事实变更文件顶层必须是对象")
    applied: list[str] = []
    dataset = engine.dataset
    universe_of = {}
    for row in dataset.membership:
        universe_of.setdefault(row["person"], set()).add(row["universe"])
    for group in content.get("merge_people", []):
        if len(group) < 2:
            continue
        target = group[0]
        for other in group[1:]:
            for row in dataset.membership:
                if row["person"] == other:
                    row["person"] = target
            for row in dataset.uses:
                if row["person"] == other:
                    row["person"] = target
            applied.append(f"归并 {other} -> {target}")
    for person, area in content.get("move_person", []):
        for row in dataset.membership:
            if row["person"] == person:
                row["area"] = area
                applied.append(f"{person} 改到 {area}")
    for old, new in content.get("rename_area", []):
        for row in dataset.membership:
            if row["area"] == old:
                row["area"] = new
        applied.append(f"街区 {old} 更名为 {new}")
    return applied


def _table(rows: list[list[str]], header: list[str]) -> str:
    widths = [len(item) for item in header]
    for row in rows:
        widths = [max(width, len(cell)) for width, cell in zip(widths, row)]
    lines = ["  ".join(cell.ljust(width) for cell, width in zip(header, widths))]
    lines.append("  ".join("-" * width for width in widths))
    for row in rows:
        lines.append("  ".join(cell.ljust(width) for cell, width in zip(row, widths)))
    return "\n".join(lines)


def cmd_review(args: argparse.Namespace) -> int:
    engine = _engine(args)
    if args.merge_facts:
        for item in _merge_facts(engine, args.merge_facts):
            print(f"已应用事实变更：{item}", file=sys.stderr)
        engine = ReviewEngine(engine.dataset, engine.registry)
    decision = engine.review_group(args.group)
    if args.json:
        print(json.dumps(decision.as_dict(), ensure_ascii=False, indent=2))
    else:
        print(render_decision(decision))
    return 0 if decision.publishable else 2


def cmd_audit(args: argparse.Namespace) -> int:
    engine = _engine(args)
    groups = args.groups.split(",") if args.groups else None
    result = engine.audit_combinations(groups)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        for group in result["groups"]:
            state = "可单独发布" if result["solo_publishable"][group] else "单独不可发布"
            print(f"{group}: {state}")
        if result["clean"]:
            print("合并检查：通过")
        else:
            print("合并检查：存在会越过保护线的组合")
            for failure in result["failures"]:
                scopes = ", ".join(
                    f"{item['scope']}={item['after_values']}" for item in failure["broken_scopes"]
                )
                print(f"  最小失败集合 {'+'.join(failure['groups'])}：{scopes}")
                print(f"    涉及资料：{', '.join(failure['conflicts'])}")
    return 0 if result["clean"] else 2


def cmd_published(args: argparse.Namespace) -> int:
    engine = _engine(args)
    if args.scope:
        rows = engine.published_for_scope(args.scope)
    else:
        rows = engine.public_record()
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
    else:
        table = [
            [
                row["id"],
                row["quarter"],
                row["scope"],
                f'{row["lower"]}–{row["upper"]}',
                row["first_seen"],
                row["state"],
            ]
            for row in rows
        ]
        print(_table(table, ["id", "季度", "范围", "值", "首次公开", "状态"]))
    return 0


def cmd_cross(args: argparse.Namespace) -> int:
    engine = _engine(args)
    table = engine.cross_table(args.universe, masked=args.mask)
    if args.json:
        print(json.dumps(table, ensure_ascii=False, indent=2))
    else:
        header = ["街区", *table["services"]]
        rows = [
            [cell["area"], *[str(cell["counts"][kind]) for kind in table["services"]]]
            for cell in table["cells"]
        ]
        print(f'{table["universe"]}（{table["quarter"]}）按人去重')
        if table.get("mask_rule"):
            print(table["mask_rule"])
        print(_table(rows, header))
    return 0


def cmd_rereview(args: argparse.Namespace) -> int:
    engine = _engine(args)
    result = engine.rereview_changes(args.group)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if result["stale"]:
        print(f'{args.group}: 需重审（{ "；".join(result["reasons"]) }）')
    else:
        print(f"{args.group}: 现有审签快照仍有效")
    return 0 if not result["stale"] else 2


def cmd_exposures(args: argparse.Namespace) -> int:
    engine = _engine(args)
    records = engine.exposures()
    if args.json:
        print(json.dumps(records, ensure_ascii=False, indent=2))
    else:
        if not records:
            print("无既有暴露")
        for scope_id, record in sorted(records.items()):
            print(
                f"{scope_id}: 需 {record.get('required')} 种，接管时可见 "
                f"{record.get('values')}，涉及 {', '.join(record.get('evidence', []))}"
            )
    return 0


def cmd_approve(args: argparse.Namespace) -> int:
    engine = _engine(args)
    decision = engine.review_group(args.group)
    if not decision.publishable:
        print(render_decision(decision))
        print("审签未通过，不能登记为已发布。", file=sys.stderr)
        return 2
    engine.registry.approve_group(args.group, decision.chosen, decision.fingerprint)
    engine.record_decision(decision)
    if args.registry:
        engine.registry.save(args.registry)
    print(f"已登记 {args.group}：{decision.status}")
    for request_id, release in decision.chosen.items():
        print(f"  {request_id} {release.scope} -> {release.display()}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="disclosure", description="居家服务公开统计出数与审签")
    parser.add_argument("--data", help="资料目录", default=None)
    parser.add_argument("--registry", help="登记簿文件", default=None)
    parser.add_argument(
        "--exposure",
        action="append",
        help="登记既有暴露的范围（可重复）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    review = sub.add_parser("review", help="审签一个请求组")
    review.add_argument("group")
    review.add_argument("--json", action="store_true")
    review.add_argument("--merge-facts", help="经核实的事实变更 JSON")
    review.set_defaults(func=cmd_review)

    audit = sub.add_parser("audit", help="检查多组草稿合并后是否越过保护线")
    audit.add_argument("--groups", help="逗号分隔的请求组")
    audit.add_argument("--json", action="store_true")
    audit.set_defaults(func=cmd_audit)

    published = sub.add_parser("published", help="查看公众已掌握的范围")
    published.add_argument("--scope", help="只看与某范围相关的已公告内容")
    published.add_argument("--json", action="store_true")
    published.set_defaults(func=cmd_published)

    cross = sub.add_parser("cross-table", help="按街区与服务种类出交叉表")
    cross.add_argument("universe")
    cross.add_argument("--json", action="store_true")
    cross.add_argument("--mask", action="store_true", help="对低于保护线的人数统一遮盖")
    cross.set_defaults(func=cmd_cross)

    rereview = sub.add_parser("rereview", help="查看某组拟稿在什么变化后需重审")
    rereview.add_argument("group")
    rereview.add_argument("--json", action="store_true")
    rereview.set_defaults(func=cmd_rereview)

    exposures = sub.add_parser("exposures", help="查看既有暴露")
    exposures.add_argument("--json", action="store_true")
    exposures.set_defaults(func=cmd_exposures)

    approve = sub.add_parser("approve", help="审签通过后登记为已发布")
    approve.add_argument("group")
    approve.set_defaults(func=cmd_approve)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except DisclosureError as error:
        print(f"错误：{error}", file=sys.stderr)
        return 1
    except OSError as error:
        print(f"错误：{error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
