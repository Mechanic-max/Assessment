import unittest

from reconciliation import (
    ReconciliationEngine,
    canonical_post_url,
    caption_similarity,
    extract_direct_url_parts,
    extract_share_token,
    is_truncated_caption,
    normalize_url,
    parse_datetime,
    sample_inputs,
    shared_truncated_prefix,
)


class UrlNormalizationTests(unittest.TestCase):
    def test_extract_direct_url_parts(self) -> None:
        account, platform_id = extract_direct_url_parts("https://tiktok.com/@creator1/video/7321456789")
        self.assertEqual(account, "@creator1")
        self.assertEqual(platform_id, "7321456789")

    def test_extract_share_token(self) -> None:
        self.assertEqual(extract_share_token("https://vm.tiktok.com/ZMrABC123/"), "ZMrABC123")

    def test_normalize_url_from_direct_id(self) -> None:
        normalized = normalize_url(
            "https://www.tiktok.com/@creator1/video/7322789456",
            explicit_platform_id="7322789456",
            account="@creator1",
        )
        self.assertEqual(normalized["canonical_url"], canonical_post_url("@creator1", "7322789456"))

    def test_normalize_url_resolves_share_alias(self) -> None:
        normalized = normalize_url(
            "https://vm.tiktok.com/ZMrABC123/",
            account="@creator1",
            alias_map={"ZMrABC123": {"platform_id": "7321456789", "account": "@creator1"}},
        )
        self.assertEqual(normalized["platform_id"], "7321456789")
        self.assertEqual(normalized["kind"], "share_resolved")

    def test_normalize_url_unresolved_share_without_alias(self) -> None:
        normalized = normalize_url("https://vm.tiktok.com/ZMrABC123/", account="@creator1")
        self.assertEqual(normalized["kind"], "share_unresolved")
        self.assertIsNone(normalized["canonical_url"])


class CaptionMatchingTests(unittest.TestCase):
    def test_detects_truncated_caption(self) -> None:
        caption = "x" * 150 + "..."
        self.assertTrue(is_truncated_caption(caption))

    def test_shared_truncated_prefix_blocks_merge(self) -> None:
        a = "A" * 150 + " rest of full caption"
        b = "A" * 150 + "..."
        self.assertTrue(shared_truncated_prefix(a, b))

    def test_caption_similarity_is_high_for_small_edits(self) -> None:
        score = caption_similarity("hello from creator one", "hello from creator 1")
        self.assertGreater(score, 0.9)

    def test_caption_similarity_does_not_drive_merge_when_prefix_truncated(self) -> None:
        engine = ReconciliationEngine()
        a = {
            "account": "@creator1",
            "posted_at": parse_datetime("2025-03-14T09:15:00Z"),
            "caption": "A" * 150 + " one",
            "platform_id": None,
            "canonical_url": None,
        }
        b = {
            "account": "@creator1",
            "posted_at": parse_datetime("2025-03-14T09:15:00Z"),
            "caption": "A" * 150 + "...",
            "platform_id": None,
            "canonical_url": None,
        }
        self.assertFalse(engine._caption_match(a, b))


class ReconciliationEngineTests(unittest.TestCase):
    def test_sample_data_reconciles_into_two_posts(self) -> None:
        provider_payloads, previous_snapshot, assignment_log = sample_inputs()
        result = ReconciliationEngine().reconcile(provider_payloads, previous_snapshot, assignment_log)
        self.assertEqual(len(result["posts"]), 2)

    def test_share_url_and_direct_url_merge_into_same_post(self) -> None:
        provider_payloads, previous_snapshot, assignment_log = sample_inputs()
        result = ReconciliationEngine().reconcile(provider_payloads, previous_snapshot, assignment_log)
        post = next(item for item in result["posts"] if item["platform_id"] == "7321456789")
        self.assertEqual(post["canonical_url"], canonical_post_url("@creator1", "7321456789"))
        self.assertEqual(result["share_alias_map"]["ZMrABC123"]["platform_id"], "7321456789")

    def test_reassignment_attributes_posts_by_post_time(self) -> None:
        provider_payloads, previous_snapshot, assignment_log = sample_inputs()
        result = ReconciliationEngine().reconcile(provider_payloads, previous_snapshot, assignment_log)
        clients = {post["platform_id"]: post["client"] for post in result["posts"]}
        self.assertEqual(clients["7321456789"], "client_b")
        self.assertEqual(clients["7322789456"], "client_a")

    def test_monotonic_views_keep_previous_floor_for_sample_post(self) -> None:
        provider_payloads, previous_snapshot, assignment_log = sample_inputs()
        result = ReconciliationEngine().reconcile(provider_payloads, previous_snapshot, assignment_log)
        post = next(item for item in result["posts"] if item["platform_id"] == "7321456789")
        self.assertEqual(post["metrics"]["views"], 46000)
        self.assertEqual(post["metrics"]["view_provenance"], "previous_snapshot_floor")

    def test_anomaly_report_contains_metric_regression(self) -> None:
        provider_payloads, previous_snapshot, assignment_log = sample_inputs()
        result = ReconciliationEngine().reconcile(provider_payloads, previous_snapshot, assignment_log)
        anomaly_types = {item["type"] for item in result["anomalies"]}
        self.assertIn("metric_regression_blocked", anomaly_types)

    def test_chooses_full_caption_over_truncated_caption(self) -> None:
        provider_payloads, previous_snapshot, assignment_log = sample_inputs()
        result = ReconciliationEngine().reconcile(provider_payloads, previous_snapshot, assignment_log)
        post = next(item for item in result["posts"] if item["platform_id"] == "7322789456")
        self.assertNotIn("...", post["caption"])

    def test_detects_disappeared_post_as_unconfirmed_initially(self) -> None:
        provider_payloads, previous_snapshot, assignment_log = sample_inputs()
        result = ReconciliationEngine().reconcile(provider_payloads, previous_snapshot, assignment_log)
        disappeared = next(item for item in result["disappeared_posts"] if item["platform_id"] == "7320111222")
        self.assertEqual(disappeared["status"], "missing_unconfirmed")
        self.assertTrue(disappeared["keep_in_reporting"])

    def test_marks_disappeared_post_deleted_after_grace_runs(self) -> None:
        provider_payloads, previous_snapshot, assignment_log = sample_inputs()
        previous_snapshot[1]["missing_runs"] = 1
        result = ReconciliationEngine().reconcile(provider_payloads, previous_snapshot, assignment_log)
        disappeared = next(item for item in result["disappeared_posts"] if item["platform_id"] == "7320111222")
        self.assertEqual(disappeared["status"], "suspected_deleted")
        self.assertFalse(disappeared["keep_in_reporting"])

    def test_marks_provider_outage_when_one_provider_returns_no_data(self) -> None:
        provider_payloads, previous_snapshot, assignment_log = sample_inputs()
        provider_payloads["provider_b"] = []
        result = ReconciliationEngine().reconcile(provider_payloads, previous_snapshot, assignment_log)
        disappeared = next(item for item in result["disappeared_posts"] if item["platform_id"] == "7320111222")
        self.assertEqual(disappeared["status"], "provider_outage")

    def test_suspect_previous_snapshot_can_be_overridden(self) -> None:
        provider_payloads, previous_snapshot, assignment_log = sample_inputs()
        previous_snapshot[0]["views"] = 60000
        result = ReconciliationEngine(metric_drop_tolerance=0.15).reconcile(
            provider_payloads, previous_snapshot, assignment_log
        )
        post = next(item for item in result["posts"] if item["platform_id"] == "7321456789")
        self.assertEqual(post["metrics"]["views"], 45200)
        self.assertEqual(post["metrics"]["view_provenance"], "current_provider_max_after_suspect_history")

    def test_assignment_gap_is_reported(self) -> None:
        provider_payloads, previous_snapshot, assignment_log = sample_inputs()
        assignment_log.clear()
        result = ReconciliationEngine().reconcile(provider_payloads, previous_snapshot, assignment_log)
        anomaly_types = [item["type"] for item in result["anomalies"]]
        self.assertIn("assignment_gap", anomaly_types)

    def test_caption_fallback_can_match_without_ids_or_urls(self) -> None:
        provider_payloads = {
            "provider_a": [
                {
                    "id": None,
                    "url": None,
                    "views": 100,
                    "likes": 10,
                    "comments": 1,
                    "caption": "unique creator post about launch day",
                    "posted_at": "2025-03-14T09:15:00Z",
                    "account": "@creator2",
                }
            ],
            "provider_b": [
                {
                    "id": None,
                    "url": None,
                    "views": 99,
                    "likes": 11,
                    "comments": 1,
                    "caption": "unique creator post about launch day!",
                    "posted_at": "2025-03-14T09:16:00Z",
                    "account": "@creator2",
                }
            ],
        }
        assignment_log = [{"account": "@creator2", "client": "client_x", "from": "2025-01-01T00:00:00Z", "to": None}]
        result = ReconciliationEngine(caption_similarity_threshold=0.95).reconcile(provider_payloads, [], assignment_log)
        self.assertEqual(len(result["posts"]), 1)

    def test_timestamp_tolerance_prevents_distant_caption_match(self) -> None:
        provider_payloads = {
            "provider_a": [
                {
                    "id": None,
                    "url": None,
                    "views": 100,
                    "likes": 10,
                    "comments": 1,
                    "caption": "same words different post",
                    "posted_at": "2025-03-14T09:15:00Z",
                    "account": "@creator2",
                }
            ],
            "provider_b": [
                {
                    "id": None,
                    "url": None,
                    "views": 99,
                    "likes": 11,
                    "comments": 1,
                    "caption": "same words different post",
                    "posted_at": "2025-03-14T10:15:00Z",
                    "account": "@creator2",
                }
            ],
        }
        assignment_log = [{"account": "@creator2", "client": "client_x", "from": "2025-01-01T00:00:00Z", "to": None}]
        result = ReconciliationEngine().reconcile(provider_payloads, [], assignment_log)
        self.assertEqual(len(result["posts"]), 2)

    def test_like_metric_is_monotonic_too(self) -> None:
        provider_payloads, previous_snapshot, assignment_log = sample_inputs()
        previous_snapshot[0]["likes"] = 1900
        result = ReconciliationEngine().reconcile(provider_payloads, previous_snapshot, assignment_log)
        post = next(item for item in result["posts"] if item["platform_id"] == "7321456789")
        self.assertEqual(post["metrics"]["likes"], 1900)

    def test_provider_observations_preserve_truncation_flag(self) -> None:
        provider_payloads, previous_snapshot, assignment_log = sample_inputs()
        result = ReconciliationEngine().reconcile(provider_payloads, previous_snapshot, assignment_log)
        post = next(item for item in result["posts"] if item["platform_id"] == "7322789456")
        flags = {item["provider"]: item["caption_truncated"] for item in post["provider_observations"]}
        self.assertFalse(flags["provider_a"])
        self.assertTrue(flags["provider_b"])


if __name__ == "__main__":
    unittest.main()
