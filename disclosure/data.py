"""装载并校验交换资料。

资料说明见 docs/data.md。校验只依据合同登记的字段与引用，不假设记录顺序，
也不把看起来相近的两个范围当作同一个范围。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from .errors import DataError, FactConflictError

DEFAULT_DATA_DIR = Path(__file__).resolve().parent.parent / "data"

COLLECTIONS = (
    "membership",
    "uses",
    "scopes",
    "scope_relations",
    "protection",
    "archive",
    "requests",
)

ARCHIVE_STATES = ("visible", "withdrawn")
REQUEST_MODES = ("exact", "bounds")
RELATION_KINDS = ("identical", "intersects", "partition", "structural_zero", "disjoint", "subset")


def _as_int(value: str, table: str, column: str) -> int:
    if not isinstance(value, str) or not value:
        raise DataError(f"{table}.{column} 必须是非空十进制整数字符串")
    if value.startswith("+"):
        value = value[1:]
    if not value.isdigit():
        raise DataError(f"{table}.{column} 不是非负十进制整数：{value!r}")
    return int(value)


def _as_timestamp(value: str, column: str, require_time: bool = True) -> str:
    """校验北京时间 YYYY-MM-DD 或 YYYY-MM-DDTHH:MM:SS，并原样保留。"""
    expected = 19 if require_time else 10
    if not isinstance(value, str) or len(value) != expected:
        raise DataError(f"{column} 不是北京时间：{value!r}")
    separators = {4: "-", 7: "-"}
    if require_time:
        separators.update({10: "T", 13: ":", 16: ":"})
    if any(value[position] != separator for position, separator in separators.items()):
        raise DataError(f"{column} 不是北京时间：{value!r}")
    digits = "".join(value[position] for position in range(len(value)) if position not in separators)
    if not digits.isdigit():
        raise DataError(f"{column} 不是北京时间：{value!r}")
    month, day = int(value[5:7]), int(value[8:10])
    if not (1 <= month <= 12 and 1 <= day <= 31):
        raise DataError(f"{column} 不是有效的北京时间：{value!r}")
    if require_time:
        hour, minute, second = int(value[11:13]), int(value[14:16]), int(value[17:])
        if not (hour <= 23 and minute <= 59 and second <= 59):
            raise DataError(f"{column} 不是有效的北京时间：{value!r}")
    return value


def read_collection(name: str, directory: Path | str = DEFAULT_DATA_DIR) -> Tuple[List[dict], str]:
    """读取一个集合，返回记录与主键字段名。

    结构与 inspect_records.read_collection 保持一致：字段登记齐全、主键非空且唯一、
    所有值均为字符串。
    """
    if not isinstance(name, str) or not name.replace("_", "").isalnum():
        raise DataError("集合名不合法")
    path = Path(directory) / f"{name}.json"
    try:
        with path.open(encoding="utf-8") as source:
            content = json.load(source)
    except OSError as error:
        raise DataError(f"无法读取 {path}: {error}") from error
    except json.JSONDecodeError as error:
        raise DataError(f"{path} 不是合法 JSON: {error}") from error
    if not isinstance(content, dict):
        raise DataError(f"{path} 顶层必须是对象")
    fields = content.get("fields")
    key = content.get("key")
    rows = content.get("rows")
    if not isinstance(fields, list) or not fields or len(fields) != len(set(fields)):
        raise DataError(f"{name} 的字段登记无效")
    if not isinstance(key, str) or key not in fields:
        raise DataError(f"{name} 的主键登记无效")
    if not isinstance(rows, list):
        raise DataError(f"{name} 的记录必须是数组")
    seen: Set[str] = set()
    for row in rows:
        if not isinstance(row, dict) or set(row.keys()) != set(fields):
            raise DataError(f"{name} 有不符合字段登记的记录")
        if not all(isinstance(value, str) for value in row.values()):
            raise DataError(f"{name} 的字段值必须是字符串")
        if not row[key]:
            raise DataError(f"{name} 的记录键缺失")
        if row[key] in seen:
            raise DataError(f"{name} 的记录键重复：{row[key]}")
        seen.add(row[key])
    return rows, key


@dataclass(frozen=True)
class Scope:
    """可引用的范围定义。

    area: all 为全区，逗号连接表示地区并集。
    service: * 表示总体成员，逗号连接表示服务并集，& 表示服务交集。
    """

    id: str
    universe: str
    area: str
    service: str

    def areas(self) -> Optional[Set[str]]:
        if self.area in ("all", "*"):
            return None
        return {part for part in self.area.split(",") if part}

    def service_terms(self) -> List[List[str]]:
        if self.service in ("*", "all"):
            return []
        return [term.split("&") for term in self.service.split(",") if term]


@dataclass(frozen=True)
class Relation:
    id: str
    kind: str
    left: str
    right: str


@dataclass(frozen=True)
class ArchiveEntry:
    id: str
    scope: str
    lower: int
    upper: int
    first_seen: str
    state: str


@dataclass(frozen=True)
class Request:
    id: str
    request_group: str
    scope: str
    mode: str
    at: str


@dataclass
class Dataset:
    """全部交换资料，已完成字段、状态与跨表引用校验。"""

    directory: Path
    membership: List[dict]
    uses: List[dict]
    scopes: Dict[str, Scope]
    relations: List[Relation]
    protection: Dict[str, int]
    archive: List[ArchiveEntry]
    requests: List[Request]
    _raw: Dict[str, List[dict]] = field(default_factory=dict, repr=False)

    # -- 便捷视图 ---------------------------------------------------------
    def universes(self) -> List[str]:
        return sorted({scope.universe for scope in self.scopes.values()})

    def universe_people(self) -> Dict[str, Dict[str, str]]:
        """每个总体中的人员及其街区。"""
        result: Dict[str, Dict[str, str]] = {}
        for row in self.membership:
            universe = row["universe"]
            person = row["person"]
            area = row["area"]
            bucket = result.setdefault(universe, {})
            if person in bucket and bucket[person] != area:
                raise DataError(
                    f"membership 中同一总体同一人出现在多个街区：{universe}/{person}"
                )
            bucket[person] = area
        return result

    def person_kinds(self) -> Dict[Tuple[str, str], Set[str]]:
        """同人同季使用过的服务种类，按人去重。"""
        result: Dict[Tuple[str, str], Set[str]] = {}
        for row in self.uses:
            result.setdefault((row["universe"], row["person"]), set()).add(row["kind"])
        return result

    def people(self, universe: str) -> Set[str]:
        return set(self.universe_people().get(universe, {}))

    def universe_areas(self) -> Dict[str, List[str]]:
        """每个总体的街区划分。有 partition 关系时以关系为准。"""
        members = self.universe_people()
        result: Dict[str, List[str]] = {}
        for universe, roster in members.items():
            partitions = [
                rel for rel in self.relations if rel.kind == "partition"
                and rel.right == f"{universe}:all"
            ]
            if len(partitions) > 1:
                raise DataError(f"{universe} 有多条互斥划分")
            if partitions:
                areas = [part for part in partitions[0].left.split(",") if part]
                extra = sorted(set(roster.values()) - set(areas))
                if extra:
                    raise DataError(
                        f"{universe} 的划分 {partitions[0].id} 漏掉街区：{','.join(extra)}"
                    )
                result[universe] = areas
            else:
                result[universe] = sorted(set(roster.values()))
        return result

    def archive_by_scope(self) -> Dict[str, List[ArchiveEntry]]:
        result: Dict[str, List[ArchiveEntry]] = {}
        for entry in self.archive:
            result.setdefault(entry.scope, []).append(entry)
        return result

    def request_groups(self) -> Dict[str, List[Request]]:
        result: Dict[str, List[Request]] = {}
        for request in sorted(self.requests, key=lambda item: (item.at, item.id)):
            result.setdefault(request.request_group, []).append(request)
        return result

    @classmethod
    def load(cls, directory: Path | str = DEFAULT_DATA_DIR) -> "Dataset":
        directory = Path(directory)
        raw: Dict[str, List[dict]] = {}
        for name in COLLECTIONS:
            raw[name], _ = read_collection(name, directory)

        scopes: Dict[str, Scope] = {}
        for row in raw["scopes"]:
            scope = Scope(row["id"], row["universe"], row["area"], row["service"])
            if not scope.universe:
                raise DataError(f"scopes.{scope.id} 缺少总体")
            if not scope.area:
                raise DataError(f"scopes.{scope.id} 缺少地区")
            if not scope.service:
                raise DataError(f"scopes.{scope.id} 缺少服务")
            scopes[scope.id] = scope

        relations: List[Relation] = []
        seen_relations: Set[str] = set()
        for row in raw["scope_relations"]:
            if row["kind"] not in RELATION_KINDS:
                raise DataError(f"scope_relations.{row['id']} 状态未知：{row['kind']}")
            relation = Relation(row["id"], row["kind"], row["left"], row["right"])
            if relation.id in seen_relations:
                raise DataError(f"scope_relations 主键重复：{relation.id}")
            seen_relations.add(relation.id)
            relations.append(relation)

        protection: Dict[str, int] = {}
        for row in raw["protection"]:
            scope_id = row["scope"]
            if scope_id not in scopes:
                raise DataError(f"protection 引用了未定义范围：{scope_id}")
            value = _as_int(row["possible_min"], "protection", "possible_min")
            if value < 1:
                raise DataError(f"protection.{scope_id} 的 possible_min 必须至少为 1")
            protection[scope_id] = value

        archive: List[ArchiveEntry] = []
        for row in raw["archive"]:
            if row["scope"] not in scopes:
                raise DataError(f"archive.{row['id']} 引用了未定义范围：{row['scope']}")
            if row["state"] not in ARCHIVE_STATES:
                raise DataError(f"archive.{row['id']} 状态未知：{row['state']}")
            lower = _as_int(row["lower"], "archive", "lower")
            upper = _as_int(row["upper"], "archive", "upper")
            if lower > upper:
                raise DataError(f"archive.{row['id']} 的下界大于上界")
            archive.append(
                ArchiveEntry(
                    row["id"],
                    row["scope"],
                    lower,
                    upper,
                    _as_timestamp(row["first_seen"], "archive.first_seen", require_time=False),
                    row["state"],
                )
            )

        requests: List[Request] = []
        for row in raw["requests"]:
            if row["scope"] not in scopes:
                raise DataError(f"requests.{row['id']} 引用了未定义范围：{row['scope']}")
            if row["mode"] not in REQUEST_MODES:
                raise DataError(f"requests.{row['id']} 模式未知：{row['mode']}")
            if not row["request_group"]:
                raise DataError(f"requests.{row['id']} 缺少 request_group")
            requests.append(
                Request(
                    row["id"],
                    row["request_group"],
                    row["scope"],
                    row["mode"],
                    _as_timestamp(row["at"], "requests.at"),
                )
            )

        dataset = cls(
            directory=directory,
            membership=raw["membership"],
            uses=raw["uses"],
            scopes=scopes,
            relations=relations,
            protection=protection,
            archive=archive,
            requests=requests,
            _raw=raw,
        )
        dataset._validate_relations()
        dataset.validate_facts()
        return dataset

    # -- 关系与事实校验 ---------------------------------------------------
    def _validate_relations(self) -> None:
        for relation in self.relations:
            if relation.kind == "structural_zero":
                if relation.left not in self.scopes:
                    raise DataError(
                        f"scope_relations.{relation.id} 的结构零范围未定义：{relation.left}"
                    )
                continue
            if relation.kind == "partition":
                if ":" not in relation.right:
                    raise DataError(
                        f"scope_relations.{relation.id} 的 partition 右侧不是 universe:all"
                    )
                universe, _, marker = relation.right.partition(":")
                if marker != "all":
                    raise DataError(
                        f"scope_relations.{relation.id} 的 partition 右侧不是 universe:all"
                    )
                if universe not in {scope.universe for scope in self.scopes.values()}:
                    raise DataError(
                        f"scope_relations.{relation.id} 的 partition 指向未知总体"
                    )
                for part in relation.left.split(","):
                    if not part:
                        raise DataError(f"scope_relations.{relation.id} 的 partition 含空地区")
                continue
            if relation.kind in ("identical", "disjoint", "subset"):
                if not relation.right:
                    raise DataError(
                        f"scope_relations.{relation.id} 的 {relation.kind} 关系缺少右侧"
                    )
                continue
            # intersects 的左右是范围引用；允许空右侧表示尚不知道交集成员。

    def validate_facts(self) -> None:
        """确认内部事实与硬证据关系不矛盾。

        只有 structural_zero 是“公众已知为零”的硬事实；若内部事实并非为零，说明
        资料本身有冲突。identical / disjoint / subset / partition 的关系由模型在
        check_truth 中核对，那里会区分硬事实与“当时公开过”的外部知识。
        """
        for relation in self.relations:
            if relation.kind != "structural_zero":
                continue
            scope = self.scopes.get(relation.left)
            if scope is None:
                continue
            if self._count(scope) != 0:
                raise FactConflictError(
                    f"结构零关系 {relation.id} 指认 {relation.left} 为零，但内部事实并非为零"
                )

    def _count(self, scope: Scope) -> int:
        return len(self.scope_people(scope.id))

    def scope_people(self, scope_id: str) -> Set[str]:
        """按人去重的受益人数。"""
        scope = self.scopes[scope_id]
        roster = self.universe_people().get(scope.universe)
        if roster is None:
            return set()
        kinds = self.person_kinds()
        areas = scope.areas()
        terms = scope.service_terms()
        result: Set[str] = set()
        for person, area in roster.items():
            if areas is not None and area not in areas:
                continue
            if terms:
                used = kinds.get((scope.universe, person), set())
                if not any(all(kind in used for kind in term) for term in terms):
                    continue
            result.add(person)
        return result

    def scope_count(self, scope_id: str) -> int:
        return len(self.scope_people(scope_id))
