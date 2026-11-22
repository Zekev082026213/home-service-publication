"""公开推断模型。

公众掌握的每一条信息都写成“若干单元格人数之和落在某区间”的整数约束。
单元格按 (总体, 街区, 服务种类子集) 划分；同一单元格内的人在各范围中出现的
情况完全相同，因此可以合并为一个整数变量。这样：
  * 按人去重天然成立；
  * 地区并集、服务并集与交集都体现在单元格对范围的隶属关系中；
  * 委员会的精确值、区间、合计、互斥划分、相同对象与结构零都是线性约束；
  * 只有有证据的 identical / partition / structural_zero 才能把两个范围拼在一起，
    intersects 只记录沿革，不产生数值约束。

模型只做整数推理，不依赖人数分布的具体形状。
"""
from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .data import Dataset, Scope
from .errors import DataError, FactConflictError, ModelError

# 与 README 一致的季度编号；未登记的总体原样显示。
QUARTERS = {"p23": "2025-Q3", "p24": "2025-Q4"}

# 整数约束中原值的上界；用于无界变量的可行性搜索。
_INFINITY_CAP = 1000


def quarter_of(universe: str) -> str:
    return QUARTERS.get(universe, universe)


def _floor_div(numerator: int, denominator: int) -> int:
    return numerator // denominator


def _ceil_div(numerator: int, denominator: int) -> int:
    return -((-numerator) // denominator)


@dataclass(frozen=True)
class Row:
    """sum(coef * variable) ∈ [lower, upper]。upper 为 None 表示无上界。"""

    source_id: str
    source_kind: str
    terms: Tuple[Tuple[int, int], ...]
    lower: int
    upper: Optional[int]

    def describe(self) -> str:
        return f"{self.source_kind}:{self.source_id}"


@dataclass
class Inference:
    """一个范围在给定公开信息下，公众仍能推得的整数人数。"""

    values: List[int]
    complete: bool
    sufficient: bool
    lower: Optional[int]
    upper: Optional[int]
    infinite: bool
    need: int

    @property
    def count(self) -> Optional[int]:
        if self.infinite:
            return None
        return len(self.values)

    def summary(self) -> str:
        if self.infinite:
            return "可能值无上界"
        if self.complete:
            if len(self.values) <= 12:
                return f"{len(self.values)} 种：{self.values}"
            return f"{len(self.values)} 种（{self.lower}–{self.upper} 内）"
        return f"至少 {len(self.values)} 种（已见 {self.values}，区间 {self.lower}–{self.upper}）"


@dataclass
class AtomSpace:
    """把人员空间拆成可合并的单元格，并给出每个范围的单元格集合。"""

    dataset: Dataset
    areas: Dict[str, List[str]]
    kinds: Dict[str, List[str]]
    columns: List[Tuple[str, str, frozenset]]  # (universe, area, pattern)
    column_signature: List[frozenset]
    refs: Dict[str, Scope]
    _scope_columns: Dict[str, frozenset] = field(default_factory=dict, repr=False)
    _pattern_column: Dict[Tuple[str, str, frozenset], int] = field(default_factory=dict, repr=False)

    @classmethod
    def build(cls, dataset: Dataset) -> "AtomSpace":
        refs = dict(dataset.scopes)
        # 关系里出现的范围表达式也要能取到单元格； intersects 只作沿革，不参与数值。
        for relation in dataset.relations:
            for token in _relation_tokens(relation):
                ref = resolve_ref(dataset, token)
                refs.setdefault(ref.id, ref)

        areas = dataset.universe_areas()
        kinds: Dict[str, List[str]] = {}
        for scope in dataset.scopes.values():
            if scope.service in ("*", "all"):
                continue
            bucket = kinds.setdefault(scope.universe, [])
            for term in scope.service.split(","):
                for kind in term.split("&"):
                    if kind and kind not in bucket:
                        bucket.append(kind)
        for universe in refs:
            kinds.setdefault(universe, [])
        for universe in refs:
            areas.setdefault(universe, sorted(set(dataset.universe_people().get(universe, {}).values())))
        for universe in list(areas):
            kinds.setdefault(universe, [])

        columns: List[Tuple[str, str, frozenset]] = []
        signatures: List[frozenset] = []
        pattern_column: Dict[Tuple[str, str, frozenset], int] = {}
        ordered_refs = sorted(refs.values(), key=lambda item: item.id)
        for universe in sorted(areas):
            universe_kinds = sorted(kinds.get(universe, []))
            patterns = [
                frozenset(combo)
                for size in range(len(universe_kinds) + 1)
                for combo in itertools.combinations(universe_kinds, size)
            ]
            for area in areas[universe]:
                seen_signatures: Dict[frozenset, int] = {}
                for pattern in patterns:
                    signature = frozenset(
                        ref.id
                        for ref in ordered_refs
                        if ref.universe == universe
                        and _area_matches(ref, area)
                        and _service_matches(ref, pattern)
                    )
                    if not signature:
                        continue
                    if signature in seen_signatures:
                        pattern_column[(universe, area, pattern)] = seen_signatures[signature]
                        continue
                    index = len(columns)
                    seen_signatures[signature] = index
                    columns.append((universe, area, pattern))
                    signatures.append(signature)
                    pattern_column[(universe, area, pattern)] = index
        space = cls(
            dataset=dataset,
            areas=areas,
            kinds=kinds,
            columns=columns,
            column_signature=signatures,
            refs=refs,
            _pattern_column=pattern_column,
        )
        space._scope_columns = {ref_id: space._columns_for_ref(space.refs[ref_id]) for ref_id in space.refs}
        return space

    def _columns_for_ref(self, ref: Scope) -> frozenset:
        return frozenset(
            index
            for index, (universe, area, pattern) in enumerate(self.columns)
            if universe == ref.universe
            and _area_matches(ref, area)
            and _service_matches(ref, pattern)
        )

    def columns_for(self, ref_id: str) -> frozenset:
        if ref_id not in self._scope_columns:
            ref = resolve_ref(self.dataset, ref_id)
            self.refs[ref.id] = ref
            self._scope_columns[ref.id] = self._columns_for_ref(ref)
        return self._scope_columns[ref_id]

    def truth(self) -> List[int]:
        """内部事实对应的单元格人数，用于校验公开约束是否自洽。"""
        counts = [0] * len(self.columns)
        roster = self.dataset.universe_people()
        used = self.dataset.person_kinds()
        for universe, people in roster.items():
            universe_kinds = set(self.kinds.get(universe, []))
            for person, area in people.items():
                pattern = frozenset(used.get((universe, person), set())) & universe_kinds
                key = (universe, area, pattern)
                if key not in self._pattern_column:
                    raise ModelError(f"无法定位人员单元格：{universe}/{area}/{sorted(pattern)}")
                counts[self._pattern_column[key]] += 1
        return counts


def _area_matches(ref: Scope, area: str) -> bool:
    areas = ref.areas()
    return areas is None or area in areas


def _service_matches(ref: Scope, pattern: frozenset) -> bool:
    terms = ref.service_terms()
    if not terms:
        return True
    return any(all(kind in pattern for kind in term) for term in terms)


def _relation_tokens(relation) -> List[str]:
    if relation.kind == "structural_zero":
        return [relation.left]
    if relation.kind == "partition":
        tokens = [relation.right]
        if relation.right.endswith(":all"):
            universe = relation.right.split(":", 1)[0]
            tokens.extend(f"{universe}:{part}" for part in relation.left.split(",") if part)
        else:
            tokens.extend(part for part in relation.left.split(",") if part)
        return tokens
    tokens = [relation.left]
    if relation.right:
        tokens.append(relation.right)
    return tokens


def resolve_ref(dataset: Dataset, token: str) -> Scope:
    """把 `范围编号` 或 `总体:地区列表|all` 解析为范围定义。"""
    if token in dataset.scopes:
        return dataset.scopes[token]
    if ":" not in token:
        raise DataError(f"无法解析范围引用：{token}")
    universe, _, rest = token.partition(":")
    if not universe or not rest:
        raise DataError(f"无法解析范围引用：{token}")
    if rest in ("all", "*"):
        return Scope(token, universe, "all", "*")
    return Scope(token, universe, rest, "*")


class Problem:
    """一组整数约束。可以对任一单元格集合推断公众可见的整数人数。"""

    def __init__(self, space: AtomSpace, rows: Sequence[Row]):
        self.space = space
        self.n = len(space.columns)
        self.rows = [row for row in rows if row.terms]
        self._cap = self._compute_cap()

    def _compute_cap(self) -> int:
        finite = [
            bound
            for row in self.rows
            for bound in (row.lower, row.upper)
            if bound is not None
        ]
        return max(_INFINITY_CAP, sum(finite) + self.n + 1)

    def with_rows(self, extra: Iterable[Row], drop: Iterable[str] = ()) -> "Problem":
        drop_set = set(drop)
        rows = [row for row in self.rows if row.source_id not in drop_set]
        rows.extend(extra)
        return Problem(self.space, rows)

    def without(self, source_ids: Iterable[str]) -> "Problem":
        drop = set(source_ids)
        return Problem(self.space, [row for row in self.rows if row.source_id not in drop])

    # -- 区间传播 ---------------------------------------------------------
    def _propagate(
        self, lower: List[int], upper: List[Optional[int]]
    ) -> Optional[Tuple[List[int], List[Optional[int]]]]:
        lower = lower[:]
        upper = upper[:]
        changed = True
        while changed:
            changed = False
            for row in self.rows:
                contributions_min: List[Optional[int]] = []
                contributions_max: List[Optional[int]] = []
                for index, coefficient in row.terms:
                    lo = lower[index]
                    hi = upper[index]
                    if coefficient > 0:
                        contributions_min.append(coefficient * lo)
                        contributions_max.append(None if hi is None else coefficient * hi)
                    else:
                        contributions_min.append(None if hi is None else coefficient * hi)
                        contributions_max.append(coefficient * lo)
                min_sum = None if any(item is None for item in contributions_min) else sum(contributions_min)  # type: ignore[arg-type]
                max_sum = None if any(item is None for item in contributions_max) else sum(contributions_max)  # type: ignore[arg-type]
                if row.upper is not None and min_sum is not None and min_sum > row.upper:
                    return None
                if max_sum is not None and max_sum < row.lower:
                    return None
                for position, (index, coefficient) in enumerate(row.terms):
                    if row.upper is not None and min_sum is not None:
                        others_min = min_sum - contributions_min[position]  # type: ignore[operator]
                        bound = row.upper - others_min  # coefficient * x <= bound
                        if coefficient > 0:
                            candidate = _floor_div(bound, coefficient)
                            if upper[index] is None or candidate < upper[index]:
                                upper[index] = candidate
                                changed = True
                        else:
                            candidate = _ceil_div(bound, coefficient)
                            if candidate > lower[index]:
                                lower[index] = candidate
                                changed = True
                    if max_sum is not None:
                        others_max = max_sum - contributions_max[position]  # type: ignore[operator]
                        bound = row.lower - others_max  # coefficient * x >= bound
                        if coefficient > 0:
                            candidate = _ceil_div(bound, coefficient)
                            if candidate > lower[index]:
                                lower[index] = candidate
                                changed = True
                        else:
                            candidate = _floor_div(bound, coefficient)
                            if upper[index] is None or candidate < upper[index]:
                                upper[index] = candidate
                                changed = True
                    if upper[index] is not None and lower[index] > upper[index]:
                        return None
        return lower, upper

    def _search(self, lower: List[int], upper: List[Optional[int]]) -> bool:
        result = self._propagate(lower, upper)
        if result is None:
            return False
        lower, upper = result
        candidates = [index for index in range(self.n) if upper[index] is None or lower[index] < upper[index]]
        if not candidates:
            return True
        # 优先在有界且最窄的变量上分支；无界变量用统一上限兜底。
        finite = [index for index in candidates if upper[index] is not None]
        if finite:
            index = min(finite, key=lambda item: (upper[item] - lower[item]))  # type: ignore[operator]
            high = upper[index]
        else:
            index = candidates[0]
            high = self._cap
        assert high is not None
        for value in range(lower[index], high + 1):
            next_lower = lower[:]
            next_upper = upper[:]
            next_lower[index] = value
            next_upper[index] = value
            if self._search(next_lower, next_upper):
                return True
        return False

    def feasible(self) -> bool:
        return self._search([0] * self.n, [None] * self.n)

    # -- 对某个范围推断可能值 --------------------------------------------
    def infer(
        self, columns: Iterable[int], need: Optional[int] = None, limit: int = 4096
    ) -> Inference:
        """推断目标范围的整数人数。

        need 为 None 时穷举区间内的全部可能值；给出 need 时，一旦找到 need 个
        可行值就停止（足以判定保护条件）。complete 只表示是否真正穷举完毕。
        """
        target = tuple(sorted(set(columns)))
        if not target:
            return Inference([0], True, True, 0, 0, False, 1 if need is None else max(1, need))
        result = self._propagate([0] * self.n, [None] * self.n)
        if result is None:
            return Inference([], True, False, None, None, False, 1 if need is None else max(1, need))
        lower, upper = result
        low_sum = sum(lower[index] for index in target)
        if any(upper[index] is None for index in target):
            return Inference([], False, True, low_sum, None, True, 1 if need is None else max(1, need))
        high_sum = sum(upper[index] for index in target)  # type: ignore[arg-type]
        required = None if need is None else max(1, need)
        values: List[int] = []
        complete = True
        scanned = 0
        for value in range(low_sum, high_sum + 1):
            if required is not None and len(values) >= required:
                complete = False
                break
            target_row = Row("__target__", "target", tuple((index, 1) for index in target), value, value)
            trial = Problem(self.space, self.rows + [target_row])
            if trial.feasible():
                values.append(value)
            scanned += 1
            if scanned >= limit:
                complete = False
                break
        sufficient = required is None or len(values) >= required
        return Inference(
            values, complete, sufficient, low_sum, high_sum, False, required if required is not None else 1
        )


# -- 由资料构造约束 -------------------------------------------------------

def baseline_rows(dataset: Dataset, space: AtomSpace) -> List[Row]:
    """公众已经掌握的约束。

    包括：全部已公告条目（含已撤下与更正前内容）、结构零，以及仅有明确证据的
    相同对象、互斥与包含关系。intersects 只记录沿革，不产生数值约束。
    """
    rows: List[Row] = []
    for entry in dataset.archive:
        rows.append(
            Row(
                entry.id,
                "archive",
                tuple((index, 1) for index in sorted(space.columns_for(entry.scope))),
                entry.lower,
                entry.upper,
            )
        )
    for relation in dataset.relations:
        if relation.kind == "structural_zero":
            columns = space.columns_for(relation.left)
            rows.append(Row(relation.id, "relation", tuple((index, 1) for index in sorted(columns)), 0, 0))
        elif relation.kind == "identical":
            left = space.columns_for(resolve_ref(dataset, relation.left).id)
            right = space.columns_for(resolve_ref(dataset, relation.right).id)
            rows.append(_subset_row(relation.id, "relation", left, right))
            rows.append(_subset_row(relation.id, "relation", right, left))
        elif relation.kind == "partition":
            rows.extend(_partition_rows(dataset, space, relation))
        elif relation.kind == "disjoint":
            left = space.columns_for(resolve_ref(dataset, relation.left).id)
            right = space.columns_for(resolve_ref(dataset, relation.right).id)
            shared = left & right
            rows.append(
                Row(
                    relation.id,
                    "relation",
                    tuple((index, 1) for index in sorted(shared)),
                    0,
                    0,
                )
            )
        elif relation.kind == "subset":
            left = space.columns_for(resolve_ref(dataset, relation.left).id)
            right = space.columns_for(resolve_ref(dataset, relation.right).id)
            rows.append(_subset_row(relation.id, "relation", left, right))
        # intersects：只记录沿革，不产生数值约束。
    return [row for row in rows if row.terms]


def _subset_row(source_id: str, kind: str, inner: Iterable[int], outer: Iterable[int]) -> Row:
    """inner ⊆ outer，等价于 sum(inner \\ outer) ≤ 0。"""
    inner_set = set(inner)
    outer_set = set(outer)
    terms = tuple((index, 1) for index in sorted(inner_set - outer_set))
    return Row(source_id, kind, terms, 0, 0)


def _partition_rows(dataset: Dataset, space: AtomSpace, relation) -> List[Row]:
    right_ref = resolve_ref(dataset, relation.right)
    right_columns = space.columns_for(right_ref.id)
    if relation.right.endswith(":all"):
        universe = relation.right.split(":", 1)[0]
        left_refs = [resolve_ref(dataset, f"{universe}:{part}") for part in relation.left.split(",") if part]
    else:
        left_refs = [resolve_ref(dataset, part) for part in relation.left.split(",") if part]
    left_sets = [space.columns_for(ref.id) for ref in left_refs]
    for first in range(len(left_sets)):
        for second in range(first + 1, len(left_sets)):
            if left_sets[first] & left_sets[second]:
                raise ModelError(
                    f"划分关系 {relation.id} 的左侧范围有重叠，无法在不假定范围语义的情况下拼接"
                )
    union: Set[int] = set()
    for columns in left_sets:
        union |= columns
    if union != set(right_columns):
        raise ModelError(f"划分关系 {relation.id} 的左侧并未合并为右侧")
    # 单元格按街区拆分，不同街区的列天然互斥；左侧合并为右侧即恒等式，
    # 不产生额外的数值约束。这里保留校验，确保不会凭空拼接。
    return []


def release_row(dataset: Dataset, space: AtomSpace, release) -> Optional[Row]:
    """把一份拟发布内容变成公众可见约束。withheld 不产生约束。"""
    if release.kind == "withheld":
        return None
    columns = space.columns_for(release.scope)
    if release.kind in ("exact", "interval"):
        return Row(release.request_id, "request", tuple((index, 1) for index in sorted(columns)),
                   release.lower, release.upper)
    if release.kind == "suppressed":
        # 若遮盖规则公开（低于阈值即遮盖），公众仍知道人数落在 [0, 上界]。
        return Row(release.request_id, "request", tuple((index, 1) for index in sorted(columns)),
                   0, release.upper)
    raise ModelError(f"未知发布形态：{release.kind}")


def check_truth(dataset: Dataset, space: AtomSpace, rows: Sequence[Row], truth: Sequence[int]) -> List[str]:
    """核对内部事实与公开约束。

    结构零是“公众已知为零”的硬事实，与内部事实冲突即说明资料有问题，直接报错。
    已公告数值是“当时确实公开过”的外部知识；经核实的归并或改界可能改变本次采用的
    事实，因此只记为诊断，不据此否定既有公告。
    """
    diagnostics: List[str] = []
    for row in rows:
        total = sum(coefficient * truth[index] for index, coefficient in row.terms)
        if total < row.lower or (row.upper is not None and total > row.upper):
            message = (
                f"内部事实与 {row.describe()} 不一致（事实合计 {total}，"
                f"约束 [{row.lower}, {row.upper}]）"
            )
            if row.source_kind in ("relation",):
                raise FactConflictError(message)
            diagnostics.append(message)
    return diagnostics
