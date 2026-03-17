from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from difflib import SequenceMatcher
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlparse


DIRECT_HOSTS = {"www.tiktok.com", "tiktok.com", "m.tiktok.com"}
SHARE_HOSTS = {"vm.tiktok.com", "vt.tiktok.com"}


def parse_datetime(value: str) -> datetime:
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    return datetime.fromisoformat(value).astimezone(timezone.utc)


def normalize_account(account: Optional[str]) -> Optional[str]:
    if account is None:
        return None
    account = account.strip().lower()
    return account if account.startswith("@") else f"@{account}"


def canonical_post_url(account: str, platform_id: str) -> str:
    return f"https://www.tiktok.com/{normalize_account(account)}/video/{platform_id}"


def normalize_caption_text(caption: Optional[str]) -> str:
    if not caption:
        return ""
    return " ".join(caption.strip().lower().split())


def is_truncated_caption(caption: Optional[str]) -> bool:
    if not caption:
        return False
    normalized = caption.rstrip()
    return normalized.endswith("...")


def caption_prefix(caption: Optional[str]) -> str:
    normalized = normalize_caption_text(caption)
    if is_truncated_caption(caption):
        return normalized[:-3].rstrip()
    return normalized


def shared_truncated_prefix(a: Optional[str], b: Optional[str]) -> bool:
    prefix_a = caption_prefix(a)
    prefix_b = caption_prefix(b)
    if not prefix_a or not prefix_b:
        return False
    if is_truncated_caption(a) and prefix_b.startswith(prefix_a):
        return True
    if is_truncated_caption(b) and prefix_a.startswith(prefix_b):
        return True
    return prefix_a == prefix_b and (is_truncated_caption(a) or is_truncated_caption(b))


def caption_similarity(a: Optional[str], b: Optional[str]) -> float:
    return SequenceMatcher(None, normalize_caption_text(a), normalize_caption_text(b)).ratio()


def extract_share_token(url: str) -> Optional[str]:
    parsed = urlparse(url)
    if parsed.netloc.lower() not in SHARE_HOSTS:
        return None
    parts = [part for part in parsed.path.split("/") if part]
    return parts[0] if parts else None


def extract_direct_url_parts(url: str) -> Tuple[Optional[str], Optional[str]]:
    parsed = urlparse(url)
    if parsed.netloc.lower() not in DIRECT_HOSTS:
        return None, None
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) >= 3 and parts[1] == "video":
        return normalize_account(parts[0]), parts[2]
    return None, None


def normalize_url(
    url: Optional[str],
    *,
    explicit_platform_id: Optional[str] = None,
    account: Optional[str] = None,
    alias_map: Optional[Dict[str, Dict[str, str]]] = None,
) -> Dict[str, Optional[str]]:
    alias_map = alias_map or {}
    account = normalize_account(account)
    if not url:
        if explicit_platform_id and account:
            return {
                "kind": "direct",
                "platform_id": explicit_platform_id,
                "canonical_url": canonical_post_url(account, explicit_platform_id),
                "share_token": None,
            }
        return {"kind": "unknown", "platform_id": explicit_platform_id, "canonical_url": None, "share_token": None}

    direct_account, direct_platform_id = extract_direct_url_parts(url)
    platform_id = explicit_platform_id or direct_platform_id
    resolved_account = account or direct_account
    if platform_id and resolved_account:
        return {
            "kind": "direct",
            "platform_id": platform_id,
            "canonical_url": canonical_post_url(resolved_account, platform_id),
            "share_token": None,
        }

    share_token = extract_share_token(url)
    if share_token:
        alias = alias_map.get(share_token)
        if alias and alias.get("platform_id") and alias.get("account"):
            platform_id = alias["platform_id"]
            resolved_account = normalize_account(alias["account"])
            return {
                "kind": "share_resolved",
                "platform_id": platform_id,
                "canonical_url": canonical_post_url(resolved_account, platform_id),
                "share_token": share_token,
            }
        return {
            "kind": "share_unresolved",
            "platform_id": explicit_platform_id,
            "canonical_url": None,
            "share_token": share_token,
        }

    return {"kind": "unknown", "platform_id": explicit_platform_id, "canonical_url": None, "share_token": None}


@dataclass
class AssignmentWindow:
    account: str
    client: str
    start: datetime
    end: Optional[datetime]

    def contains(self, account: str, posted_at: datetime) -> bool:
        if normalize_account(account) != normalize_account(self.account):
            return False
        if posted_at < self.start:
            return False
        return self.end is None or posted_at < self.end


class ReconciliationEngine:
    def __init__(
        self,
        *,
        share_alias_map: Optional[Dict[str, Dict[str, str]]] = None,
        caption_similarity_threshold: float = 0.97,
        timestamp_tolerance_seconds: int = 180,
        metric_drop_tolerance: float = 0.15,
        disappearance_grace_runs: int = 2,
    ) -> None:
        self.share_alias_map = dict(share_alias_map or {})
        self.caption_similarity_threshold = caption_similarity_threshold
        self.timestamp_tolerance_seconds = timestamp_tolerance_seconds
        self.metric_drop_tolerance = metric_drop_tolerance
        self.disappearance_grace_runs = disappearance_grace_runs

    def reconcile(
        self,
        provider_payloads: Dict[str, Iterable[Dict[str, Any]]],
        previous_snapshot: Iterable[Dict[str, Any]],
        assignment_log: Iterable[Dict[str, Any]],
    ) -> Dict[str, Any]:
        anomalies: List[Dict[str, Any]] = []
        assignments = self._parse_assignments(assignment_log)
        previous_index = self._index_previous(previous_snapshot)
        candidates = self._build_candidates(provider_payloads)
        matched_posts, learned_aliases = self._match_candidates(candidates, anomalies)
        self.share_alias_map.update(learned_aliases)

        reconciled_posts = []
        current_ids = set()
        for post in matched_posts:
            resolved = self._resolve_post(post, previous_index, assignments, anomalies)
            current_ids.add(resolved["platform_id"])
            reconciled_posts.append(resolved)

        disappeared = self._detect_disappeared(previous_index, current_ids, provider_payloads, anomalies)
        return {
            "posts": reconciled_posts,
            "disappeared_posts": disappeared,
            "anomalies": anomalies,
            "share_alias_map": self.share_alias_map,
        }

    def _parse_assignments(self, assignment_log: Iterable[Dict[str, Any]]) -> List[AssignmentWindow]:
        windows = []
        for row in assignment_log:
            windows.append(
                AssignmentWindow(
                    account=normalize_account(row["account"]),
                    client=row["client"],
                    start=parse_datetime(row["from"]),
                    end=parse_datetime(row["to"]) if row.get("to") else None,
                )
            )
        return windows

    def _index_previous(self, previous_snapshot: Iterable[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
        index: Dict[str, Dict[str, Any]] = {}
        for row in previous_snapshot:
            platform_id = row["platform_id"]
            index[platform_id] = {
                **row,
                "scraped_at_dt": parse_datetime(row["scraped_at"]),
                "missing_runs": row.get("missing_runs", 0),
                "status": row.get("status", "active"),
                "suspect": row.get("suspect", False),
            }
        return index

    def _build_candidates(self, provider_payloads: Dict[str, Iterable[Dict[str, Any]]]) -> List[Dict[str, Any]]:
        candidates: List[Dict[str, Any]] = []
        for provider, rows in provider_payloads.items():
            for row in rows:
                normalized = normalize_url(
                    row.get("url"),
                    explicit_platform_id=row.get("id"),
                    account=row.get("account"),
                    alias_map=self.share_alias_map,
                )
                candidates.append(
                    {
                        "provider": provider,
                        "platform_id": normalized["platform_id"],
                        "canonical_url": normalized["canonical_url"],
                        "share_token": normalized["share_token"],
                        "url_kind": normalized["kind"],
                        "url": row.get("url"),
                        "account": normalize_account(row.get("account")),
                        "posted_at": parse_datetime(row["posted_at"]),
                        "views": row.get("views"),
                        "likes": row.get("likes"),
                        "comments": row.get("comments"),
                        "caption": row.get("caption"),
                        "raw": row,
                    }
                )
        return candidates

    def _match_candidates(
        self, candidates: List[Dict[str, Any]], anomalies: List[Dict[str, Any]]
    ) -> Tuple[List[List[Dict[str, Any]]], Dict[str, Dict[str, str]]]:
        groups: List[List[Dict[str, Any]]] = []
        for candidate in candidates:
            placed = False
            for group in groups:
                if self._group_matches(group, candidate):
                    group.append(candidate)
                    placed = True
                    break
            if not placed:
                groups.append([candidate])

        learned_aliases: Dict[str, Dict[str, str]] = {}
        for group in groups:
            platform_ids = {item["platform_id"] for item in group if item["platform_id"]}
            canonical_urls = {item["canonical_url"] for item in group if item["canonical_url"]}
            if len(platform_ids) > 1 or len(canonical_urls) > 1:
                anomalies.append(
                    {
                        "type": "merge_conflict",
                        "providers": sorted({item["provider"] for item in group}),
                        "platform_ids": sorted(platform_ids),
                        "canonical_urls": sorted(canonical_urls),
                    }
                )
            resolved_platform_id = next(iter(platform_ids)) if len(platform_ids) == 1 else None
            resolved_account = next(iter({item["account"] for item in group if item["account"]}), None)
            if resolved_platform_id and resolved_account:
                for item in group:
                    if item["share_token"]:
                        learned_aliases[item["share_token"]] = {
                            "platform_id": resolved_platform_id,
                            "account": resolved_account,
                        }
                        item["platform_id"] = resolved_platform_id
                        item["canonical_url"] = canonical_post_url(resolved_account, resolved_platform_id)
        return groups, learned_aliases

    def _group_matches(self, group: List[Dict[str, Any]], candidate: Dict[str, Any]) -> bool:
        for existing in group:
            if existing["platform_id"] and candidate["platform_id"] and existing["platform_id"] == candidate["platform_id"]:
                return True
            if existing["canonical_url"] and candidate["canonical_url"] and existing["canonical_url"] == candidate["canonical_url"]:
                return True
            if self._share_alias_candidate_match(existing, candidate):
                return True
            if self._caption_match(existing, candidate):
                return True
        return False

    def _share_alias_candidate_match(self, a: Dict[str, Any], b: Dict[str, Any]) -> bool:
        if not (a["share_token"] or b["share_token"]):
            return False
        if a["account"] != b["account"]:
            return False
        if abs((a["posted_at"] - b["posted_at"]).total_seconds()) > self.timestamp_tolerance_seconds:
            return False
        views = [item for item in (a.get("views"), b.get("views")) if item is not None]
        if len(views) == 2 and max(views) > 0 and (max(views) - min(views)) / max(views) > 0.05:
            return False
        captions_related = (
            shared_truncated_prefix(a["caption"], b["caption"])
            or caption_similarity(a["caption"], b["caption"]) >= self.caption_similarity_threshold
        )
        return captions_related

    def _caption_match(self, a: Dict[str, Any], b: Dict[str, Any]) -> bool:
        if a["account"] != b["account"]:
            return False
        if abs((a["posted_at"] - b["posted_at"]).total_seconds()) > self.timestamp_tolerance_seconds:
            return False
        if shared_truncated_prefix(a["caption"], b["caption"]):
            return False
        return caption_similarity(a["caption"], b["caption"]) >= self.caption_similarity_threshold

    def _resolve_post(
        self,
        group: List[Dict[str, Any]],
        previous_index: Dict[str, Dict[str, Any]],
        assignments: List[AssignmentWindow],
        anomalies: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        platform_id = next((item["platform_id"] for item in group if item["platform_id"]), None)
        account = next((item["account"] for item in group if item["account"]), None)
        posted_at = min(item["posted_at"] for item in group)
        canonical_url = next((item["canonical_url"] for item in group if item["canonical_url"]), None)
        if not canonical_url and platform_id and account:
            canonical_url = canonical_post_url(account, platform_id)

        previous = previous_index.get(platform_id) if platform_id else None
        metrics = self._reconcile_metrics(group, previous, anomalies, platform_id)
        client = self._attribute_client(account, posted_at, assignments, anomalies, platform_id)
        return {
            "platform_id": platform_id,
            "canonical_url": canonical_url,
            "account": account,
            "client": client,
            "posted_at": posted_at.isoformat().replace("+00:00", "Z"),
            "caption": self._select_caption(group),
            "metrics": metrics,
            "provider_observations": [
                {
                    "provider": item["provider"],
                    "views": item["views"],
                    "likes": item["likes"],
                    "comments": item["comments"],
                    "caption_truncated": is_truncated_caption(item["caption"]),
                    "url_kind": item["url_kind"],
                }
                for item in sorted(group, key=lambda row: row["provider"])
            ],
        }

    def _select_caption(self, group: List[Dict[str, Any]]) -> str:
        sorted_group = sorted(
            group,
            key=lambda item: (
                is_truncated_caption(item["caption"]),
                -(len(item["caption"] or "")),
                item["provider"],
            ),
        )
        return sorted_group[0]["caption"]

    def _reconcile_metrics(
        self,
        group: List[Dict[str, Any]],
        previous: Optional[Dict[str, Any]],
        anomalies: List[Dict[str, Any]],
        platform_id: Optional[str],
    ) -> Dict[str, Any]:
        provider_views = {item["provider"]: item["views"] for item in group if item.get("views") is not None}
        provider_likes = {item["provider"]: item["likes"] for item in group if item.get("likes") is not None}
        current_max_views = max(provider_views.values()) if provider_views else None
        current_max_likes = max(provider_likes.values()) if provider_likes else None

        effective_views = current_max_views
        effective_likes = current_max_likes
        provenance = "current_provider_max"

        if previous and previous.get("views") is not None and current_max_views is not None:
            prev_views = previous["views"]
            if prev_views > current_max_views:
                suspect_previous = previous.get("suspect", False) or self._should_override_previous(prev_views, provider_views)
                if suspect_previous:
                    anomalies.append(
                        {
                            "type": "historical_snapshot_suspect",
                            "platform_id": platform_id,
                            "previous_views": prev_views,
                            "current_provider_views": provider_views,
                        }
                    )
                    effective_views = current_max_views
                    provenance = "current_provider_max_after_suspect_history"
                else:
                    anomalies.append(
                        {
                            "type": "metric_regression_blocked",
                            "platform_id": platform_id,
                            "previous_views": prev_views,
                            "current_provider_views": provider_views,
                        }
                    )
                    effective_views = prev_views
                    provenance = "previous_snapshot_floor"

        if previous and previous.get("likes") is not None and current_max_likes is not None and previous["likes"] > current_max_likes:
            effective_likes = previous["likes"]

        return {
            "views": effective_views,
            "likes": effective_likes,
            "comments": max((item["comments"] for item in group if item.get("comments") is not None), default=None),
            "view_provenance": provenance,
            "provider_views": provider_views,
            "provider_likes": provider_likes,
            "previous_snapshot_views": previous.get("views") if previous else None,
        }

    def _should_override_previous(self, previous_views: int, provider_views: Dict[str, int]) -> bool:
        if len(provider_views) < 2:
            return False
        low = min(provider_views.values())
        high = max(provider_views.values())
        if high == 0:
            return False
        providers_agree = (high - low) / high <= 0.03
        drop_large = (previous_views - high) / previous_views >= self.metric_drop_tolerance
        return providers_agree and drop_large

    def _attribute_client(
        self,
        account: Optional[str],
        posted_at: datetime,
        assignments: List[AssignmentWindow],
        anomalies: List[Dict[str, Any]],
        platform_id: Optional[str],
    ) -> Optional[str]:
        if not account:
            return None
        matches = [window.client for window in assignments if window.contains(account, posted_at)]
        if len(matches) == 1:
            return matches[0]
        anomalies.append(
            {
                "type": "assignment_gap" if not matches else "assignment_overlap",
                "platform_id": platform_id,
                "account": account,
                "posted_at": posted_at.isoformat().replace("+00:00", "Z"),
            }
        )
        return None

    def _detect_disappeared(
        self,
        previous_index: Dict[str, Dict[str, Any]],
        current_ids: set[str],
        provider_payloads: Dict[str, Iterable[Dict[str, Any]]],
        anomalies: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        disappeared = []
        provider_health = {
            provider: "healthy" if len(list(rows)) > 0 else "outage"
            for provider, rows in provider_payloads.items()
        }
        all_providers_healthy = all(status == "healthy" for status in provider_health.values())

        for platform_id, previous in previous_index.items():
            if platform_id in current_ids:
                continue
            missing_runs = previous.get("missing_runs", 0) + 1
            if all_providers_healthy and missing_runs >= self.disappearance_grace_runs:
                status = "suspected_deleted"
            elif all_providers_healthy:
                status = "missing_unconfirmed"
            else:
                status = "provider_outage"

            record = {
                "platform_id": platform_id,
                "status": status,
                "missing_runs": missing_runs,
                "last_seen_at": previous["scraped_at_dt"].isoformat().replace("+00:00", "Z"),
                "last_known_views": previous.get("views"),
                "keep_in_reporting": status != "suspected_deleted",
            }
            disappeared.append(record)
            anomalies.append({"type": "post_disappeared", **record})
        return disappeared


def sample_inputs() -> Tuple[Dict[str, List[Dict[str, Any]]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    provider_payloads = {
        "provider_a": [
            {
                "id": None,
                "url": "https://vm.tiktok.com/ZMrABC123/",
                "views": 45200,
                "likes": 1800,
                "comments": 94,
                "caption": "This brand changed my entire morning routine and I can't believe how much better I feel since switching to their products #ad #sponsored #wellness",
                "posted_at": "2025-03-14T15:30:00Z",
                "account": "@creator1",
            },
            {
                "id": "7322789456",
                "url": "https://www.tiktok.com/@creator1/video/7322789456",
                "views": 12000,
                "likes": 450,
                "comments": 28,
                "caption": "This brand changed my entire morning routine and I can't believe how much better I feel since switching to their amazing new line of supplements",
                "posted_at": "2025-03-14T09:15:00Z",
                "account": "@creator1",
            },
        ],
        "provider_b": [
            {
                "id": "7321456789",
                "url": "https://tiktok.com/@creator1/video/7321456789",
                "views": 44800,
                "likes": 1850,
                "comments": 91,
                "caption": "This brand changed my entire morning routine and I can't believe how much better I feel since switching to their prod...",
                "posted_at": "2025-03-14T10:30:00-05:00",
                "account": "@creator1",
            },
            {
                "id": "7322789456",
                "url": "https://tiktok.com/@creator1/video/7322789456",
                "views": 11800,
                "likes": 445,
                "comments": 27,
                "caption": "This brand changed my entire morning routine and I can't believe how much better I feel since switching to their amaz...",
                "posted_at": "2025-03-14T09:15:00Z",
                "account": "@creator1",
            },
        ],
    }
    previous_snapshot = [
        {
            "platform_id": "7321456789",
            "views": 46000,
            "likes": 1780,
            "scraped_at": "2025-03-13T12:00:00Z",
            "source": "provider_a",
        },
        {
            "platform_id": "7320111222",
            "views": 22400,
            "likes": 900,
            "scraped_at": "2025-03-13T12:00:00Z",
            "source": "provider_b",
        },
    ]
    assignment_log = [
        {
            "account": "@creator1",
            "client": "client_a",
            "from": "2025-01-01T00:00:00Z",
            "to": "2025-03-14T15:00:00Z",
        },
        {
            "account": "@creator1",
            "client": "client_b",
            "from": "2025-03-14T15:00:00Z",
            "to": None,
        },
    ]
    return provider_payloads, previous_snapshot, assignment_log
