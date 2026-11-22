"""出数与审签。

中心约定：
  * 公众可见记录 = 已公告的约束（含已撤下与更正前的内容）+ 公开的勾稽关系 +
    本次实际对外发布的全部内容。草稿本身不构成公开信息。
  * 审签按“整条对外可见记录”判断保护条件，而不是逐条孤立地看。
  * 受保护单元在公开资料下仍须至少留下 possible_min 种整数人数。
  * 已在接管旧公告时确认被推得过窄的单元记入既有暴露：不再要求它恢复规定数量，
    但阻止本次候选把它进一步收窄（若有可避免的替代方案）。
"""
from __future__ import annotations

import hashlib
import itertools
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .data import Dataset, Request, Scope
from .errors import DataError, DisclosureError
from .model import (
    AtomSpace,
    Inference,
    Problem,
    Row,
    baseline_rows,
    check_truth,
    quarter_of,
    release_row,
)

STATUS_PUBLISHABLE = "publishable"
STATUS_PUBLISHABLE_COARSE = "publishable_coarse"
STATUS_BLOCKED_EXPOSURE = "blocked_exposure"
STATUS_CANNOT_PUBLISH = "cannot_publish"
STATUS_INCOMPLETE = "incomplete"

KIND_EXACT = "exact"
KIND_INTERVAL = "interval"
KIND_WITHHELD = "withheld"

RANK_EXACT_SCOPE = 0
RANK_INTERVAL_SCOPE = 1
RANK_EXACT_COARSE = 2
RANK_INTERVAL_COARSE = 3
RANK_WITHHELD = 4

# 遮盖符对所有人少单元格一致，不随人数变化。
MASK = "*"


def decision_publishable(status: str) -> bool:
    return status in (STATUS_PUBLISHABLE, STATUS_PUBLISHABLE_COARSE)


def _same_release(left: Release, right: Release) -> bool:
    """比较对外显示内容，不比较内部排序偏好。"""
    return (left.scope, left.kind, left.lower, left.upper) == (
        right.scope,
        right.kind,
        right.lower,
        right.upper,
    )


def _json_dump(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _rows_key(rows: Sequence[Row]) -> str:
    payload = sorted(
        (row.source_id, row.source_kind, row.lower, row.upper, row.terms) for row in rows
    )
    return _json_dump(payload)


@dataclass(frozen=True)
class Release:
    request_id: str
    scope: str
    kind: str
    lower: int = 0
    upper: int = 0
    rank: int = RANK_EXACT_SCOPE

    def to_row(self, dataset: Dataset, space: AtomSpace) -> Optional[Row]:
        return release_row(dataset, space, self)

    def display(self) -> str:
        if self.kind == KIND_WITHHELD:
            return "未发布"
        if self.kind == KIND_EXACT or self.lower == self.upper:
            return str(self.lower)
        return f"{self.lower}–{self.upper}"

    def as_dict(self) -> dict:
        return {
            "request_id": self.request_id,
            "scope": self.scope,
            "kind": self.kind,
            "lower": self.lower,
            "upper": self.upper,
        }


@dataclass
class ScopeCheck:
    scope: str
    required: int
    before: Inference
    after: Inference
    status: str
    evidence: List[str] = field(default_factory=list)
    detail: str = ""

    def as_dict(self) -> dict:
        return {
            "scope": self.scope,
            "required": self.required,
            "before_values": self.before.values,
            "before_complete": self.before.complete,
            "after_values": self.after.values,
            "after_complete": self.after.complete,
            "after_count": self.after.count,
            "status": self.status,
            "evidence": self.evidence,
            "detail": self.detail,
        }


@dataclass
class GroupDecision:
    group: str
    status: str
    proposed: Dict[str, Release]
    chosen: Dict[str, Release]
    checks: List[ScopeCheck]
    reasons: List[str]
    alternatives: List[Dict[str, object]]
    conflicts: List[str]
    public_explanation: Optional[str]
    fingerprint: str
    components: Dict[str, str]
    requests: List[Dict[str, object]]
    notes: List[str] = field(default_factory=list)

    @property
    def publishable(self) -> bool:
        return decision_publishable(self.status)

    def as_dict(self) -> dict:
        return {
            "group": self.group,
            "status": self.status,
            "publishable": self.publishable,
            "proposed": {key: value.as_dict() for key, value in self.proposed.items()},
            "chosen": {key: value.as_dict() for key, value in self.chosen.items()},
            "checks": [check.as_dict() for check in self.checks],
            "reasons": self.reasons,
            "notes": self.notes,
            "alternatives": self.alternatives,
            "conflicts": self.conflicts,
            "public_explanation": self.public_explanation,
            "fingerprint": self.fingerprint,
            "components": self.components,
            "requests": self.requests,
        }


class Registry:
    """公开办持续使用的登记簿：已批内容、既有暴露和上次审签快照。"""

    def __init__(self, path: Path | str | None = None):
        self.path = Path(path) if path is not None else None
        self.approved: Dict[str, Dict[str, dict]] = {}
        self.exposures: Dict[str, dict] = {}
        self.decisions: Dict[str, dict] = {}

    @classmethod
    def load(cls, path: Path | str | None) -> "Registry":
        registry = cls(path)
        if path is None:
            return registry
        file = Path(path)
        if not file.exists():
            return registry
        try:
            content = json.loads(file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise DataError(f"登记簿无法读取：{error}") from error
        if not isinstance(content, dict):
            raise DataError("登记簿顶层必须是对象")
        registry.approved = content.get("approved", {})
        registry.exposures = content.get("exposures", {})
        registry.decisions = content.get("decisions", {})
        return registry

    def save(self, path: Path | str | None = None) -> None:
        target = Path(path) if path is not None else self.path
        if target is None:
            raise DataError("未指定登记簿路径")
        target.write_text(
            json.dumps(
                {
                    "approved": self.approved,
                    "exposures": self.exposures,
                    "decisions": self.decisions,
                },
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )

    def approve_group(self, group: str, releases: Dict[str, Release], fingerprint: str) -> None:
        self.approved[group] = {
            request_id: release.as_dict() for request_id, release in releases.items()
        }
        self.decisions.setdefault(group, {})["approved_fingerprint"] = fingerprint

    def releases_of(self, group: str) -> Dict[str, Release]:
        stored = self.approved.get(group, {})
        return {
            request_id: Release(
                request_id,
                value["scope"],
                value["kind"],
                int(value["lower"]),
                int(value["upper"]),
            )
            for request_id, value in stored.items()
        }


class ReviewEngine:
    def __init__(self, dataset: Dataset, registry: Registry | None = None):
        self.dataset = dataset
        self.registry = registry or Registry()
        self.space = AtomSpace.build(dataset)
        self.truth = self.space.truth()
        self.baseline_rows = baseline_rows(dataset, self.space)
        self.diagnostics = check_truth(dataset, self.space, self.baseline_rows, self.truth)
        self._baseline_problem = Problem(self.space, self.baseline_rows)
        self._inference_cache: Dict[Tuple[str, frozenset, Optional[int]], Inference] = {}
        self._baseline_key = _rows_key(self.baseline_rows)
        self._takeover = {
            scope: self._infer_cached(
                self._baseline_problem, self._baseline_key, self._columns(scope), None
            )
            for scope in self.dataset.protection
        }

    # -- 基本视图 ---------------------------------------------------------
    def _columns(self, scope_id: str) -> frozenset:
        return self.space.columns_for(scope_id)

    def _infer_cached(
        self, problem: Problem, key: str, columns, need: Optional[int]
    ) -> Inference:
        cache_key = (key, frozenset(columns), need)
        if cache_key not in self._inference_cache:
            self._inference_cache[cache_key] = problem.infer(columns, need=need, limit=4096)
        return self._inference_cache[cache_key]

    def quarters(self) -> Dict[str, str]:
        return {universe: quarter_of(universe) for universe in self.dataset.universes()}

    def public_record(self) -> List[dict]:
        """公众已经掌握的全部公告（含撤下与更正前内容）。"""
        return [
            {
                "id": entry.id,
                "scope": entry.scope,
                "universe": self.dataset.scopes[entry.scope].universe,
                "quarter": quarter_of(self.dataset.scopes[entry.scope].universe),
                "lower": entry.lower,
                "upper": entry.upper,
                "first_seen": entry.first_seen,
                "state": entry.state,
                "still_known": True,
            }
            for entry in sorted(self.dataset.archive, key=lambda row: (row.first_seen, row.id))
        ]

    def published_for_scope(self, scope_id: str) -> List[dict]:
        scope = self.dataset.scopes[scope_id]
        related = []
        for entry in self.public_record():
            other = self.dataset.scopes[entry["scope"]]
            if other.universe != scope.universe:
                continue
            if self._columns(entry["scope"]) & self._columns(scope_id):
                related.append(entry)
        return related

    def scope_facts(self, scope_id: str) -> dict:
        scope = self.dataset.scopes[scope_id]
        quarters = self.quarters()
        return {
            "scope": scope_id,
            "universe": scope.universe,
            "quarter": quarters.get(scope.universe, scope.universe),
            "area": scope.area,
            "service": scope.service,
            "counting_unit": "person",
            "population_range": scope.universe,
        }

    def count(self, scope_id: str) -> int:
        return self.dataset.scope_count(scope_id)

    # -- 既有暴露 ---------------------------------------------------------
    def detected_exposures(self) -> Dict[str, dict]:
        result: Dict[str, dict] = {}
        for scope_id, required in sorted(self.dataset.protection.items()):
            if self._is_structural_zero_excluded(scope_id):
                continue
            if scope_id in self.registry.exposures:
                continue
            inference = self._takeover[scope_id]
            if not inference.infinite and inference.complete and len(inference.values) < required:
                result[scope_id] = {
                    "scope": scope_id,
                    "required": required,
                    "values": inference.values,
                    "evidence": self._evidence(scope_id, self.baseline_rows),
                    "reason": "接管旧公告时已可从公开资料把该单元推到规定数量以下",
                }
        return result

    def exposures(self) -> Dict[str, dict]:
        merged = self.detected_exposures()
        for scope_id, record in self.registry.exposures.items():
            if scope_id not in merged:
                merged[scope_id] = dict(record)
                merged[scope_id].setdefault("required", self.dataset.protection.get(scope_id))
        return merged

    def record_exposure(self, scope_id: str, reason: str = "", evidence: Sequence[str] = ()) -> dict:
        """人工登记接管时已确认的既有暴露。

        登记后即使当前资料已不再显示窄于规定数量，也按既有暴露对待：不要求恢复数量，
        但阻止本次候选进一步收窄。
        """
        if scope_id not in self.dataset.protection:
            raise DisclosureError(f"{scope_id} 不在受保护单元登记中")
        inference = self._takeover[scope_id]
        record = {
            "scope": scope_id,
            "required": self.dataset.protection[scope_id],
            "values": inference.values,
            "evidence": list(evidence) or self._evidence(scope_id, self.baseline_rows),
            "reason": reason or "接管时确认该单元已被推得过窄",
            "confirmed": True,
        }
        self.registry.exposures[scope_id] = record
        return record

    # -- 保护条件 ---------------------------------------------------------
    def _is_structural_zero_excluded(self, scope_id: str) -> bool:
        """公众已能确定的结构性零单列，不计入保护判定。"""
        return any(
            relation.kind == "structural_zero" and relation.left == scope_id
            for relation in self.dataset.relations
        )

    def _evidence(self, scope_id: str, rows: Sequence[Row]) -> List[str]:
        columns = self._columns(scope_id)
        evidence = []
        for row in rows:
            if any(index in columns for index, _ in row.terms) and row.source_kind != "target":
                if row.source_id not in evidence:
                    evidence.append(row.source_id)
        return evidence

    def _rows_for(self, releases: Dict[str, Release]) -> List[Row]:
        rows: List[Row] = []
        for release in releases.values():
            row = release.to_row(self.dataset, self.space)
            if row is not None:
                rows.append(row)
        return rows


    def _check(
        self,
        before_rows: Sequence[Row],
        after_rows: Sequence[Row],
    ) -> List[ScopeCheck]:
        before_problem = Problem(self.space, list(before_rows))
        after_problem = Problem(self.space, list(after_rows))
        before_key = _rows_key(before_rows)
        after_key = _rows_key(after_rows)
        exposures = self.exposures()
        checks: List[ScopeCheck] = []
        for scope_id, required in sorted(self.dataset.protection.items()):
            if self._is_structural_zero_excluded(scope_id):
                checks.append(
                    ScopeCheck(
                        scope_id,
                        required,
                        self._takeover[scope_id],
                        self._takeover[scope_id],
                        "structural_zero_excluded",
                        self._evidence(scope_id, after_rows),
                        "公众已能从公开材料确定该单元为零，单列不参与保护判定",
                    )
                )
                continue
            columns = self._columns(scope_id)
            before = self._infer_cached(before_problem, before_key, columns, None)
            exposure = exposures.get(scope_id)
            exposed = exposure is not None and (
                exposure.get("confirmed")
                or (
                    isinstance(exposure.get("values"), list)
                    and len(exposure["values"]) < required
                )
            )
            if exposed:
                # 既有暴露：要判断本次是否进一步收窄，须完整列出候选下的可能值。
                after = self._infer_cached(after_problem, after_key, columns, None)
            else:
                after = self._infer_cached(after_problem, after_key, columns, required)
            evidence = self._evidence(scope_id, after_rows)
            if after.infinite:
                status = "incomplete"
                detail = "公开资料下该单元的可能人数没有上界，无法完成保护判定"
            elif exposed:
                narrowed = (
                    before.complete
                    and after.complete
                    and set(after.values) < set(before.values)
                )
                if narrowed:
                    status = "narrowed_exposure"
                    detail = "本次候选会把既有暴露单元进一步收窄"
                else:
                    status = "existing_exposure"
                    detail = "接管时已确认的既有暴露；本次未进一步收窄"
            elif after.sufficient:
                status = "ok"
                detail = ""
            elif not after.complete:
                status = "incomplete"
                detail = "候选数量过多，未能穷尽可能值"
            else:
                status = "insufficient"
                detail = "公开资料下可推得的可能人数少于规定数量"
            checks.append(
                ScopeCheck(
                    scope_id,
                    required,
                    before,
                    after,
                    status,
                    evidence,
                    detail,
                )
            )
        return checks

    def _acceptable(self, checks: Sequence[ScopeCheck]) -> bool:
        for check in checks:
            if check.status in ("ok", "existing_exposure", "structural_zero_excluded"):
                continue
            return False
        return True

    # -- 候选发布内容 -----------------------------------------------------
    def _coarse_scopes(self, scope_id: str) -> List[Tuple[int, str]]:
        target = self._columns(scope_id)
        universe = self.dataset.scopes[scope_id].universe
        candidates = []
        for other_id, other in self.dataset.scopes.items():
            if other.universe != universe or other_id == scope_id:
                continue
            columns = self._columns(other_id)
            if not target <= columns:
                continue
            candidates.append((len(columns - target), other_id))
        return sorted(candidates)

    def _interval_candidates(
        self, scope_id: str, truth: int, before: Inference, rank: int = RANK_INTERVAL_SCOPE
    ) -> List[Release]:
        """一组由紧到松、但仍保留信息量的区间。"""
        low_floor = 0
        high_ceiling = max(truth, before.upper if before.upper is not None else truth)
        widths = sorted({
            1,
            2,
            max(1, truth // 2),
            max(1, truth),
            max(1, high_ceiling - truth),
            max(1, high_ceiling),
        })
        candidates: List[Release] = []
        seen: Set[Tuple[int, int]] = set()
        for width in widths:
            for low, high in (
                (max(low_floor, truth - width), min(high_ceiling, truth + width)),
                (max(low_floor, truth - width), high_ceiling),
                (low_floor, min(high_ceiling, truth + width)),
            ):
                if low >= high or not (low <= truth <= high):
                    continue
                if (low, high) in seen:
                    continue
                seen.add((low, high))
                candidates.append(Release("", scope_id, KIND_INTERVAL, low, high, rank))
        return sorted(candidates, key=lambda item: (item.upper - item.lower, item.lower))

    def candidate_releases(self, request: Request) -> List[Release]:
        truth = self.dataset.scope_count(request.scope)
        before = self._baseline_problem.infer(self._columns(request.scope), need=None)
        exact = Release(request.id, request.scope, KIND_EXACT, truth, truth, RANK_EXACT_SCOPE)
        candidates: List[Release] = []
        if request.mode == "exact":
            candidates.append(exact)
        candidates.extend(self._interval_candidates(request.scope, truth, before))
        for _, coarse in self._coarse_scopes(request.scope):
            coarse_truth = self.dataset.scope_count(coarse)
            candidates.append(
                Release(request.id, coarse, KIND_EXACT, coarse_truth, coarse_truth, RANK_EXACT_COARSE)
            )
            coarse_before = self._baseline_problem.infer(self._columns(coarse), need=None)
            for release in self._interval_candidates(
                coarse, coarse_truth, coarse_before, RANK_INTERVAL_COARSE
            ):
                candidates.append(
                    Release(request.id, release.scope, KIND_INTERVAL, release.lower, release.upper,
                            RANK_INTERVAL_COARSE)
                )
        candidates.append(Release(request.id, request.scope, KIND_WITHHELD, 0, 0, RANK_WITHHELD))
        # 排序：先按形态偏好，同形态按区间宽度与范围增量。
        def key(release: Release) -> Tuple[int, int, int]:
            width = release.upper - release.lower if release.kind != KIND_WITHHELD else 10**9
            if release.kind == KIND_WITHHELD:
                extra = 0
            else:
                extra = len(self._columns(release.scope) - self._columns(request.scope))
            return (release.rank, width, extra)

        unique: Dict[Tuple[str, str, int, int], Release] = {}
        for release in candidates:
            signature = (release.scope, release.kind, release.lower, release.upper)
            normalised = Release(
                request.id, release.scope, release.kind, release.lower, release.upper, release.rank
            )
            if signature not in unique or unique[signature].rank > normalised.rank:
                unique[signature] = normalised
        return sorted(unique.values(), key=key)

    def proposed_releases(self) -> Dict[str, Release]:
        """各组拟答。

        exact 请求拟给精确值；bounds 请求拟给在现有公开资料下仍能发布的最紧区间
        （若现有资料已能唯一定出该范围，则拟给该值）。审签若需放宽，会标为粗粒度发布。
        """
        result: Dict[str, Release] = {}
        for request in self.dataset.requests:
            truth = self.dataset.scope_count(request.scope)
            before = self._baseline_problem.infer(self._columns(request.scope), need=None)
            if request.mode == "exact":
                result[request.id] = Release(request.id, request.scope, KIND_EXACT, truth, truth)
            else:
                intervals = self._interval_candidates(
                    request.scope, truth, before, RANK_INTERVAL_SCOPE
                )
                tightest = intervals[0] if intervals else Release(
                    request.id, request.scope, KIND_INTERVAL, before.lower or 0, before.upper or truth
                )
                result[request.id] = Release(
                    request.id, request.scope, tightest.kind, tightest.lower, tightest.upper
                )
        return result

    # -- 审签 -------------------------------------------------------------
    def review_group(
        self,
        group: str,
        approved: Optional[Iterable[str]] = None,
        apply_registry: bool = True,
    ) -> GroupDecision:
        requests = [request for request in self.dataset.requests if request.request_group == group]
        if not requests:
            raise DisclosureError(f"没有名为 {group} 的请求组")
        approved_groups = set(self.registry.approved if apply_registry else ())
        if approved is not None:
            approved_groups = set(approved) if isinstance(approved, (set, frozenset)) else {
                request.request_group for request in self.dataset.requests
                if request.request_group in set(approved)
            }
        approved_groups.discard(group)
        other_rows: List[Row] = []
        for other in sorted(approved_groups):
            other_rows.extend(self._rows_for(self.registry.releases_of(other)))
        before_rows = self.baseline_rows + other_rows
        proposed = self.proposed_releases()
        proposed = {request.id: proposed[request.id] for request in requests}
        self._last_failure_reasons = []

        candidate_lists = [self.candidate_releases(request) for request in requests]

        # 按“信息量由多到少”排序候选组合，取第一个满足保护条件的组合。
        def option_key(releases: Dict[str, Release]):
            return tuple(
                (release.rank, self._width(release)) for release in releases.values()
            )

        accepted: List[Dict[str, Release]] = []
        best_checks: Optional[List[ScopeCheck]] = None
        best_releases: Optional[Dict[str, Release]] = None
        failure_reasons: List[str] = []
        failure_checks: Optional[List[ScopeCheck]] = None
        narrowed_failure = False
        incomplete_failure = False
        evaluated = 0
        for combo in sorted(
            (
                {request.id: release for request, release in zip(requests, candidate)}
                for candidate in itertools.product(*candidate_lists)
            ),
            key=option_key,
        ):
            evaluated += 1
            after_rows = before_rows + self._rows_for(combo)
            checks = self._check(before_rows, after_rows)
            if self._acceptable(checks):
                accepted.append(combo)
                if best_releases is None:
                    best_releases = combo
                    best_checks = checks
                if len(accepted) >= 4:
                    break
            else:
                if failure_checks is None:
                    failure_checks = checks
                    failure_reasons = [
                        f"{check.scope}：{check.detail}"
                        for check in checks
                        if check.status not in ("ok", "existing_exposure", "structural_zero_excluded")
                    ]
                narrowed_failure = narrowed_failure or any(
                    check.status == "narrowed_exposure" for check in checks
                )
                incomplete_failure = incomplete_failure or any(
                    check.status == "incomplete" for check in checks
                )
            if evaluated >= 800 and best_releases is not None:
                break

        if best_releases is None:
            after_rows = before_rows + self._rows_for(proposed)
            checks = self._check(before_rows, after_rows)
            chosen = proposed
            if narrowed_failure:
                status = STATUS_BLOCKED_EXPOSURE
            elif incomplete_failure:
                status = STATUS_INCOMPLETE
            else:
                status = STATUS_CANNOT_PUBLISH
            if failure_checks is not None:
                checks = failure_checks
        else:
            chosen = best_releases
            checks = best_checks  # type: ignore[assignment]
            all_withheld = all(
                release.kind == KIND_WITHHELD for release in chosen.values()
            )
            if all_withheld:
                # 只有“全部不发布”才满足保护条件：给出公开说明，而不是假装能出数。
                if narrowed_failure:
                    status = STATUS_BLOCKED_EXPOSURE
                elif incomplete_failure:
                    status = STATUS_INCOMPLETE
                else:
                    status = STATUS_CANNOT_PUBLISH
            elif all(
                _same_release(chosen[request.id], proposed[request.id])
                for request in requests
            ):
                status = STATUS_PUBLISHABLE
            else:
                status = STATUS_PUBLISHABLE_COARSE
        self._last_failure_reasons = failure_reasons

        reasons: List[str] = []
        notes: List[str] = []
        conflicts: List[str] = []
        for check in checks:
            if check.status == "ok":
                continue
            if check.status == "existing_exposure":
                # 既有暴露是背景事实，不是本次被拒的原因。
                notes.append(f"{check.scope} 为既有暴露：{check.detail}")
                continue
            if check.status == "structural_zero_excluded":
                continue
            reasons.append(f"{check.scope}：{check.detail}")
            for item in check.evidence:
                if item not in conflicts:
                    conflicts.append(item)
        if not decision_publishable(status):
            if not reasons:
                reasons.extend(self._last_failure_reasons)
            reasons.append("所有候选均无法在满足保护条件的同时发布")
            for request in requests:
                if request.id not in conflicts:
                    conflicts.append(request.id)

        alternatives: List[Dict[str, object]] = []
        for releases in accepted:
            if releases == chosen:
                continue
            alternatives.append(
                self._describe_option(releases, requests, before_rows)
            )
            if len(alternatives) >= 3:
                break

        components = self.fingerprint_components(group)
        fingerprint = self._hash(components)
        decision = GroupDecision(
            group=group,
            status=status,
            proposed=proposed,
            chosen=chosen,
            checks=checks,
            reasons=reasons,
            alternatives=alternatives,
            conflicts=conflicts,
            public_explanation=None,
            fingerprint=fingerprint,
            components=components,
            requests=[self._describe_request(request) for request in requests],
            notes=notes,
        )
        if not decision.publishable:
            decision.public_explanation = (
                "按发布规则，该口径与其他已公开口径共同使用时，会使受保护单元的可推得人数"
                "少于规定数量。本次只能发布更粗的范围或区间，或暂不发布该口径。"
            )
        return decision

    def _width(self, release: Release) -> int:
        if release.kind == KIND_WITHHELD:
            return 10**9
        return release.upper - release.lower

    def _describe_option(
        self, releases: Dict[str, Release], requests: Sequence[Request], before_rows: Sequence[Row]
    ) -> Dict[str, object]:
        after_rows = list(before_rows) + self._rows_for(releases)
        checks = self._check(before_rows, after_rows)
        return {
            "releases": {key: value.as_dict() for key, value in releases.items()},
            "display": {key: value.display() for key, value in releases.items()},
            "scopes": {
                key: self.scope_facts(release.scope) for key, release in releases.items()
            },
            "checks": [check.as_dict() for check in checks if check.status != "ok"],
        }

    def _describe_request(self, request: Request) -> Dict[str, object]:
        facts = self.scope_facts(request.scope)
        truth = self.dataset.scope_count(request.scope)
        return {
            "id": request.id,
            "group": request.request_group,
            "mode": request.mode,
            "at": request.at,
            **facts,
            "count": truth,
        }

    # -- 组合审签 ---------------------------------------------------------
    def audit_combinations(self, groups: Optional[Iterable[str]] = None) -> Dict[str, object]:
        """检查多组草稿合并后是否越过保护线。

        每组单独按现状审签可能都能通过；合并后的完整可见记录才是公众实际看到的。
        报告“最小失败集合”：其中任一组撤下或改粗即不再失败。
        """
        all_groups = sorted({request.request_group for request in self.dataset.requests})
        selected = sorted(set(groups)) if groups is not None else all_groups
        chosen: Dict[str, Dict[str, Release]] = {}
        solo_ok: Dict[str, bool] = {}
        for group in selected:
            decision = self.review_group(group, apply_registry=True)
            chosen[group] = decision.chosen
            solo_ok[group] = decision.publishable
        # 此前已批内容已经是公众可见记录的一部分；合并检查必须在它之上进行。
        already_public: Dict[str, Release] = {}
        for group in sorted(self.registry.approved):
            if group in selected:
                continue
            already_public.update(self.registry.releases_of(group))
        failures: List[dict] = []
        for size in range(2, len(selected) + 1):
            for subset in itertools.combinations(selected, size):
                if any(
                    not solo_ok[group]
                    for group in subset
                ):
                    continue
                if self._audit_set(subset, chosen, already_public):
                    continue
                # 只报告最小失败集合：任一真子集都已失败则不再单列。
                if any(
                    not self._audit_set(smaller, chosen, already_public)
                    for smaller in itertools.combinations(subset, size - 1)
                ):
                    continue
                releases: Dict[str, Release] = dict(already_public)
                for group in subset:
                    releases.update(chosen[group])
                after_rows = self.baseline_rows + self._rows_for(releases)
                checks = self._check(self.baseline_rows, after_rows)
                failures.append(
                    {
                        "groups": list(subset),
                        "individually_publishable": {group: solo_ok[group] for group in subset},
                        "broken_scopes": [
                            check.as_dict()
                            for check in checks
                            if check.status not in ("ok", "existing_exposure", "structural_zero_excluded")
                        ],
                        "conflicts": sorted(
                            {
                                item
                                for check in checks
                                if check.status not in ("ok", "existing_exposure", "structural_zero_excluded")
                                for item in check.evidence
                            }
                        ),
                    }
                )
        return {
            "groups": selected,
            "solo_publishable": solo_ok,
            "failures": failures,
            "clean": not failures,
        }

    def _audit_set(
        self,
        subset: Sequence[str],
        chosen: Dict[str, Dict[str, Release]],
        already_public: Optional[Dict[str, Release]] = None,
    ) -> bool:
        """把若干组已选发布内容（连同已公开内容）合并后，是否仍满足保护条件。"""
        releases: Dict[str, Release] = dict(already_public or {})
        for group in subset:
            releases.update(chosen[group])
        after_rows = self.baseline_rows + self._rows_for(releases)
        return self._acceptable(self._check(self.baseline_rows, after_rows))

    # -- 重审指纹 ---------------------------------------------------------
    def fingerprint_components(self, group: str) -> Dict[str, str]:
        requests = [request for request in self.dataset.requests if request.request_group == group]
        if not requests:
            raise DisclosureError(f"没有名为 {group} 的请求组")
        archive = [
            [entry.id, entry.scope, entry.lower, entry.upper, entry.first_seen, entry.state]
            for entry in sorted(self.dataset.archive, key=lambda item: item.id)
        ]
        relations = [
            [relation.id, relation.kind, relation.left, relation.right]
            for relation in sorted(self.dataset.relations, key=lambda item: item.id)
        ]
        protection = sorted(self.dataset.protection.items())
        scope_ids = set()
        for request in requests:
            scope_ids.add(request.scope)
            for release in self.candidate_releases(request):
                if release.kind != KIND_WITHHELD:
                    scope_ids.add(release.scope)
        scopes = [
            [scope.id, scope.universe, scope.area, scope.service]
            for scope in sorted(self.dataset.scopes.values(), key=lambda item: item.id)
            if scope.id in scope_ids
        ]
        requests_view = [
            [request.id, request.request_group, request.scope, request.mode, request.at]
            for request in sorted(requests, key=lambda item: item.id)
        ]
        approvals = sorted(
            (group_id, value) for group_id, value in self.registry.approved.items()
            if group_id != group
        )
        return {
            "archive": self._hash(archive),
            "relations": self._hash(relations),
            "protection": self._hash(protection),
            "scopes": self._hash(scopes),
            "requests": self._hash(requests_view),
            "other_approvals": self._hash(approvals),
            "facts_believed": self._hash(
                {
                    scope.id: [scope.universe, scope.area, scope.service]
                    for scope in self.dataset.scopes.values()
                }
            ),
        }

    def _hash(self, value) -> str:
        return hashlib.sha256(_json_dump(value).encode("utf-8")).hexdigest()[:16]

    def review_is_current(self, decision: GroupDecision) -> bool:
        stored = self.registry.decisions.get(decision.group, {})
        recorded = stored.get("components")
        if not recorded:
            return True
        return recorded == decision.components

    def rereview_changes(self, group: str) -> Dict[str, object]:
        stored = self.registry.decisions.get(group, {})
        recorded = stored.get("components")
        current = self.fingerprint_components(group)
        if not recorded:
            return {"group": group, "stale": False, "changed": [], "note": "尚无已存审签快照"}
        changed = [
            key for key in sorted(set(recorded) | set(current))
            if recorded.get(key) != current.get(key)
        ]
        labels = {
            "archive": "已公告资料（含撤下与更正）发生变化",
            "relations": "公开勾稽关系发生变化",
            "protection": "保护要求发生变化",
            "scopes": "相关范围定义发生变化",
            "requests": "请求内容发生变化",
            "other_approvals": "其他组已批内容发生变化",
            "facts_believed": "内部事实（身份归并/辖区）发生变化",
        }
        return {
            "group": group,
            "stale": bool(changed),
            "changed": changed,
            "reasons": [labels.get(key, key) for key in changed],
            "stored_fingerprint": stored.get("approved_fingerprint"),
            "current_fingerprint": self._hash(current),
        }

    def record_decision(self, decision: GroupDecision) -> None:
        self.registry.decisions[decision.group] = {
            "status": decision.status,
            "chosen": {key: value.as_dict() for key, value in decision.chosen.items()},
            "fingerprint": decision.fingerprint,
            "components": decision.components,
            "approved_fingerprint": (
                decision.fingerprint if decision.publishable else None
            ),
        }

    # -- 交叉表（办公室内部使用） ----------------------------------------
    def cross_table(self, universe: str, masked: bool = False) -> Dict[str, object]:
        """交叉表。

        masked=True 时，凡低于保护要求的人数统一显示同一个遮盖符；未遮盖的单元格
        显示精确人数。遮盖符不会因人数不同而不同，避免反过来暴露“是否低于某条线”。
        """
        areas = self.dataset.universe_areas().get(universe, [])
        kinds = sorted(self.space.kinds.get(universe, []))
        roster = self.dataset.universe_people().get(universe, {})
        used = self.dataset.person_kinds()
        cells = []
        for area in areas:
            row = {}
            for kind in kinds:
                row[kind] = sum(
                    1
                    for person, person_area in roster.items()
                    if person_area == area and kind in used.get((universe, person), set())
                )
            cells.append({"area": area, "counts": row})
        result: Dict[str, object] = {
            "universe": universe,
            "quarter": quarter_of(universe),
            "counting_unit": "person",
            "population_range": universe,
            "areas": areas,
            "services": kinds,
            "cells": cells,
        }
        if masked:
            # 只用一条全表统一的遮盖线。所有低于该线的人数都显示同一个符号，
            # 不因人数不同而改变，避免反过来暴露“是否低于某条线”。
            threshold = max(self.dataset.protection.values(), default=1)
            result["mask"] = MASK
            result["mask_threshold"] = threshold
            result["mask_rule"] = f"低于 {threshold} 人的单元格统一显示 {MASK}"
            result["cells"] = [
                {
                    "area": cell["area"],
                    "counts": {
                        kind: (MASK if count < threshold else str(count))
                        for kind, count in cell["counts"].items()
                    },
                }
                for cell in cells
            ]
        return result


def render_decision(decision: GroupDecision) -> str:
    """把审签结果排成办公室可读文本；遮盖单元格一律同样显示。"""
    lines = [f"请求组 {decision.group}：{decision.status}"]
    for request in decision.requests:
        release = decision.chosen.get(request["id"])
        display = release.display() if release is not None else "未发布"
        lines.append(
            f"  {request['id']} {request['quarter']} {request['area']} {request['service']} "
            f"[{request['counting_unit']}/{request['population_range']}] -> {display}"
        )
    for check in decision.checks:
        if check.status == "ok":
            continue
        lines.append(
            f"  保护 {check.scope}（需 {check.required} 种）：{check.status} {check.detail}"
        )
    for note in decision.notes:
        lines.append(f"  背景：{note}")
    for reason in decision.reasons:
        lines.append(f"  原因：{reason}")
    if decision.conflicts:
        lines.append(f"  涉及资料：{', '.join(decision.conflicts)}")
    for index, option in enumerate(decision.alternatives, 1):
        lines.append(f"  备选 {index}：{option['display']}")
    if decision.public_explanation:
        lines.append(f"  对外说明：{decision.public_explanation}")
    return "\n".join(lines)
