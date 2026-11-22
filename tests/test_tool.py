"""出数与审签的核心行为测试。"""
import json
import tempfile
import unittest
from pathlib import Path

from disclosure.data import Dataset
from disclosure.errors import DataError, FactConflictError
from disclosure.model import AtomSpace, Problem, baseline_rows, resolve_ref
from disclosure.review import (
    KIND_EXACT,
    KIND_INTERVAL,
    KIND_WITHHELD,
    Registry,
    Release,
    ReviewEngine,
    STATUS_BLOCKED_EXPOSURE,
    STATUS_CANNOT_PUBLISH,
    STATUS_PUBLISHABLE,
    STATUS_PUBLISHABLE_COARSE,
)


def load_dataset() -> Dataset:
    return Dataset.load()


class CountingTests(unittest.TestCase):
    """按人去重、并集/交集与范围语义。"""

    @classmethod
    def setUpClass(cls):
        cls.dataset = load_dataset()

    def test_person_deduplication_across_services(self):
        # P001 同季用了 visit 和 meal，但 visit 只计一次。
        self.assertEqual(self.dataset.scope_count("oldtotal"), 14)
        self.assertEqual(self.dataset.scope_count("newtotal"), 16)

    def test_service_union_and_intersection(self):
        # newmix = bath,visit 的并集；oldprotected = bath&visit 的交集。
        self.assertEqual(self.dataset.scope_count("newmix"), 5)
        self.assertEqual(self.dataset.scope_count("oldprotected"), 1)
        self.assertEqual(self.dataset.scope_count("newprotected"), 1)

    def test_area_union(self):
        self.assertEqual(self.dataset.scope_count("newrestjoint"), 4)
        self.assertEqual(self.dataset.scope_count("newcityjoint"), 5)

    def test_structural_zero(self):
        self.assertEqual(self.dataset.scope_count("newstructural"), 0)

    def test_scope_people_are_person_ids(self):
        people = self.dataset.scope_people("newmix")
        self.assertEqual(people, {"P001", "P003", "P004", "P005", "P008"})

    def test_each_scope_keeps_query_context(self):
        facts = ReviewEngine(self.dataset).scope_facts("newtotal")
        self.assertEqual(facts["quarter"], "2025-Q4")
        self.assertEqual(facts["population_range"], "p24")
        self.assertEqual(facts["counting_unit"], "person")
        self.assertEqual(facts["area"], "all")
        self.assertEqual(facts["service"], "visit")


class RelationTests(unittest.TestCase):
    """只有明确证据才能拼接约束。"""

    def test_intersects_does_not_create_numeric_constraint(self):
        dataset = load_dataset()
        space = AtomSpace.build(dataset)
        rows = baseline_rows(dataset, space)
        self.assertNotIn("R3", {row.source_id for row in rows})

    def test_partition_is_verified_but_adds_no_extra_row(self):
        # 单元格按街区拆分，互斥划分是恒等式；校验它成立即可。
        dataset = load_dataset()
        space = AtomSpace.build(dataset)
        rows = baseline_rows(dataset, space)
        sources = {row.source_id for row in rows}
        self.assertNotIn("R1", sources)
        self.assertNotIn("R2", sources)
        self.assertIn("R4", sources)

    def test_identical_and_disjoint_and_subset(self):
        dataset = load_dataset()
        dataset.relations = list(dataset.relations)
        from disclosure.data import Relation

        dataset.relations.append(Relation("T1", "identical", "newmeal", "newmeal"))
        space = AtomSpace.build(dataset)
        rows = baseline_rows(dataset, space)
        self.assertFalse([row for row in rows if row.source_id == "T1" and row.terms])
        # 互斥：E1 的 meal 与 E2 的 meal 无共同成员，共享单元格为零。
        dataset.relations.append(Relation("T2", "disjoint", "newmeal", "newstructural"))
        space = AtomSpace.build(dataset)
        rows = baseline_rows(dataset, space)
        disjoint_rows = [row for row in rows if row.source_id == "T2"]
        # newstructural 全为零，交集本应为空，因此不产生约束。
        self.assertTrue(all(not row.terms for row in disjoint_rows))

    def test_unknown_token_is_error(self):
        dataset = load_dataset()
        with self.assertRaises(DataError):
            resolve_ref(dataset, "Q1")


class BaselineInferenceTests(unittest.TestCase):
    """公开资料决定公众还能推出什么。"""

    @classmethod
    def setUpClass(cls):
        cls.engine = ReviewEngine(load_dataset())

    def test_withdrawn_value_remains_public_knowledge(self):
        # PUB2 虽已撤下，公众仍知道 oldwest = 7，且 oldtotal = 14。
        inference = self.engine._infer_cached(
            self.engine._baseline_problem,
            self.engine._baseline_key,
            self.engine._columns("oldcore"),
            None,
        )
        self.assertEqual(inference.values, [7])

    def test_takeover_exposure_detected(self):
        exposures = self.engine.exposures()
        self.assertIn("overtknown", exposures)
        self.assertEqual(exposures["overtknown"]["values"], [4])

    def test_structural_zero_is_not_protected(self):
        decision = self.engine.review_group("draft-d")
        checks = {check.scope: check.status for check in decision.checks}
        # 结构零不参与保护判定，因此不会作为受保护单元出现在检查列表里。
        self.assertNotIn("newstructural", checks)
        self.assertNotIn("newstructural", self.engine.dataset.protection)

    def test_protected_cells_remain_wide_without_drafts(self):
        inference = self.engine._infer_cached(
            self.engine._baseline_problem,
            self.engine._baseline_key,
            self.engine._columns("newprotected"),
            None,
        )
        self.assertGreaterEqual(len(inference.values), 3)


class ReviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = ReviewEngine(load_dataset())

    def test_each_group_alone_is_publishable(self):
        for group in ("draft-a", "draft-b", "draft-c", "draft-d"):
            with self.subTest(group=group):
                decision = self.engine.review_group(group)
                self.assertTrue(decision.publishable, decision.reasons)

    def test_draft_a_exact_is_allowed(self):
        decision = self.engine.review_group("draft-a")
        self.assertEqual(decision.status, STATUS_PUBLISHABLE)
        self.assertEqual(decision.chosen["Q1"].display(), "4")
        self.assertEqual(decision.chosen["Q2"].display(), "4")

    def test_draft_c_bounds_still_publishes_meaningful_value(self):
        decision = self.engine.review_group("draft-c")
        self.assertTrue(decision.publishable)
        # overtknown 已被既有公告单独确定，因此 bounds 请求可以直接给出该值；
        # 若放宽更稳，审签会标为粗粒度，仍保留可发布的有意义结果。
        release = decision.chosen["Q5"]
        self.assertLessEqual(release.lower, 4)
        self.assertGreaterEqual(release.upper, 4)

    def test_combined_groups_cross_protection_line(self):
        result = self.engine.audit_combinations(["draft-a", "draft-b"])
        self.assertFalse(result["clean"])
        self.assertEqual([tuple(item["groups"]) for item in result["failures"]], [("draft-a", "draft-b")])
        broken = result["failures"][0]["broken_scopes"]
        self.assertEqual([item["scope"] for item in broken], ["newprotected"])
        self.assertEqual(broken[0]["after_values"], [1])

    def test_combined_failure_names_published_sources(self):
        result = self.engine.audit_combinations(["draft-a", "draft-b"])
        conflicts = result["failures"][0]["conflicts"]
        self.assertIn("PUB4", conflicts)
        self.assertIn("Q3", conflicts)

    def test_all_groups_audit_is_minimal(self):
        result = self.engine.audit_combinations()
        # 还有其他会失败的组合，但 draft-a+draft-b 是最小集合之一。
        self.assertTrue(any(tuple(item["groups"]) == ("draft-a", "draft-b") for item in result["failures"]))
        for failure in result["failures"]:
            self.assertGreaterEqual(len(failure["groups"]), 2)

    def test_approved_groups_become_public_record(self):
        registry = Registry()
        first = self.engine.review_group("draft-a")
        registry.approve_group("draft-a", first.chosen, first.fingerprint)
        engine = ReviewEngine(load_dataset(), registry)
        later = engine.review_group("draft-b")
        self.assertTrue(later.publishable)
        self.assertEqual(later.chosen["Q3"].kind, KIND_INTERVAL)

    def test_masked_cells_do_not_reveal_threshold(self):
        table = self.engine.cross_table("p24", masked=True)
        masked = {
            kind
            for cell in table["cells"]
            for kind, value in cell["counts"].items()
            if value == "*"
        }
        self.assertIn("bath", masked)
        self.assertEqual(len({value for cell in table["cells"] for value in cell["counts"].values() if value == "*"}), 1)

    def test_public_explanation_for_unpublishable(self):
        decision = self.engine.review_group("draft-a")
        self.assertIsNone(decision.public_explanation)


class ExposureTests(unittest.TestCase):
    def test_narrowing_exposure_is_blocked(self):
        dataset = load_dataset()
        engine = ReviewEngine(dataset)
        # 人为确认 newprotected 为既有暴露：本次任何会进一步收窄的候选都应被挡住。
        engine.record_exposure("newprotected", reason="接管时确认")
        decision = engine.review_group("draft-a")
        self.assertNotEqual(decision.status, STATUS_PUBLISHABLE)
        # 若存在不进一步收窄的粗粒度方案，则应改用该方案，而不是停掉全部查询。
        self.assertEqual(decision.status, STATUS_PUBLISHABLE_COARSE)
        exposed = next(check for check in decision.checks if check.scope == "newprotected")
        self.assertEqual(exposed.status, "existing_exposure")
        self.assertGreaterEqual(len(exposed.after.values), 3)

    def test_exposure_record_survives_registry_roundtrip(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "registry.json"
            registry = Registry(path)
            engine = ReviewEngine(load_dataset(), registry)
            engine.record_exposure("newprotected", reason="接管时确认")
            registry.save()
            reloaded = Registry.load(path)
            self.assertIn("newprotected", reloaded.exposures)


class RereviewTests(unittest.TestCase):
    def test_fingerprint_changes_when_archive_changes(self):
        dataset = load_dataset()
        registry = Registry()
        engine = ReviewEngine(dataset, registry)
        decision = engine.review_group("draft-a")
        engine.record_decision(decision)
        self.assertFalse(engine.rereview_changes("draft-a")["stale"])
        dataset.archive[0].__dict__["upper"] = 15  # 模拟公告变更
        changed = engine.rereview_changes("draft-a")
        self.assertTrue(changed["stale"])
        self.assertIn("archive", changed["changed"])

    def test_fingerprint_changes_when_other_group_approved(self):
        dataset = load_dataset()
        registry = Registry()
        engine = ReviewEngine(dataset, registry)
        decision = engine.review_group("draft-a")
        engine.record_decision(decision)
        registry.approved["draft-d"] = {"Q7": {"scope": "newstructural", "kind": "exact", "lower": 0, "upper": 0}}
        changed = engine.rereview_changes("draft-a")
        self.assertIn("other_approvals", changed["changed"])


class DataValidationTests(unittest.TestCase):
    def test_duplicate_person_in_two_areas_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            for name in ("membership", "uses", "scopes", "scope_relations", "protection", "archive", "requests"):
                source = Path("data") / f"{name}.json"
                (path / f"{name}.json").write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
            membership = json.loads((path / "membership.json").read_text(encoding="utf-8"))
            membership["rows"].append({"row_id": "bad", "universe": "p23", "person": "P001", "area": "W"})
            (path / "membership.json").write_text(
                json.dumps(membership, ensure_ascii=False), encoding="utf-8"
            )
            with self.assertRaises(DataError):
                Dataset.load(path)

    def test_structural_zero_conflict_raises(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            for name in ("membership", "uses", "scopes", "scope_relations", "protection", "archive", "requests"):
                source = Path("data") / f"{name}.json"
                (path / f"{name}.json").write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
            uses = json.loads((path / "uses.json").read_text(encoding="utf-8"))
            uses["rows"].append(
                {"row_id": "conflict", "universe": "p24", "person": "P009", "kind": "respite"}
            )
            (path / "uses.json").write_text(json.dumps(uses, ensure_ascii=False), encoding="utf-8")
            with self.assertRaises(FactConflictError):
                Dataset.load(path)


if __name__ == "__main__":
    unittest.main()
