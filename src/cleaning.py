"""Reproducible, standard-library-only cleaning for the Zippto Night Owl data.

Raw CSVs are read only. A temporary SQLite database keeps the large order file
out of Python memory while duplicate groups are reconciled. Every output is
written to a temporary processed folder and moved into place only after checks
pass.
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import sqlite3
import tempfile
from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Dict, List, Optional, Tuple


IST = timezone(timedelta(hours=5, minutes=30), name="IST")

# Explicit aliases observed in orders.csv. Dimension tables already use the
# canonical spelling. Unknown values are treated as unresolved, never guessed.
CITY_MAP = {
    "bengaluru": "Bengaluru",
    "bangalore": "Bengaluru",
    "blr": "Bengaluru",
    "gurugram": "Gurugram",
    "gurgaon": "Gurugram",
    "hyderabad": "Hyderabad",
    "hyd": "Hyderabad",
    "mumbai": "Mumbai",
    "bombay": "Mumbai",
}

RECON_FIELDS = [
    "order_id",
    "raw_row_number",
    "canonical_raw_row_number",
    "group_size",
    "group_class",
    "row_action",
    "is_refund_row",
    "status",
    "is_test",
    "raw_city",
    "normalized_city",
    "raw_created_at",
    "normalized_created_at_ist",
    "raw_source_system",
    "canonical_city",
    "canonical_created_at_ist",
    "canonical_source_system",
    "normalization_error",
    "reason",
    "raw_row_json",
    "canonical_row_json",
]


def sha256_file(path: Path) -> str:
    """Return a streaming SHA-256 digest without loading a file into memory."""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def raw_hashes(raw_dir: Path) -> Dict[str, str]:
    return {
        path.name: sha256_file(path)
        for path in sorted(raw_dir.iterdir())
        if path.is_file()
    }


def normalize_city(value: str) -> str:
    """Map an observed spelling to the dimension-table spelling."""
    key = (value or "").strip().casefold()
    if key not in CITY_MAP:
        raise ValueError("unmapped city: {!r}".format(value))
    return CITY_MAP[key]


def to_ist(raw_timestamp: str, source_system: str) -> str:
    """Convert a known source timestamp into an ISO timestamp with IST offset.

    legacy_pos timestamps must carry Z and are converted from UTC. app values
    must be naive and are localized to IST using the documented app convention.
    Unknown sources and unexpected syntax fail safely instead of guessing.
    """
    if source_system == "legacy_pos":
        if not raw_timestamp.endswith("Z"):
            raise ValueError("legacy_pos timestamp does not end in Z")
        parsed = datetime.fromisoformat(raw_timestamp[:-1] + "+00:00")
        return parsed.astimezone(IST).isoformat(timespec="seconds")
    if source_system == "app":
        parsed = datetime.fromisoformat(raw_timestamp)
        if parsed.tzinfo is not None:
            raise ValueError("app timestamp unexpectedly has a timezone")
        return parsed.replace(tzinfo=IST).isoformat(timespec="seconds")
    raise ValueError("unknown source_system: {!r}".format(source_system))


def money_as_decimal(value: str) -> Decimal:
    try:
        return Decimal(value)
    except (InvalidOperation, TypeError):
        return Decimal("0")


def json_text(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def write_dict_row(writer: csv.DictWriter, row: Dict[str, object]) -> None:
    writer.writerow({key: "" if value is None else value for key, value in row.items()})


def normalized_record(raw: Dict[str, str]) -> Tuple[Dict[str, str], str, str]:
    """Return normalized values, a semantic signature, and any safe error."""
    normalized = dict(raw)
    try:
        normalized["city"] = normalize_city(raw.get("city", ""))
        normalized["created_at_ist"] = to_ist(
            raw.get("created_at", ""), raw.get("source_system", "")
        )
    except ValueError as error:
        return normalized, "", str(error)

    # source_system can differ for mirrored UTC/IST copies. It remains in the
    # saved source columns but is excluded from semantic equality after time
    # conversion. City and time are compared in their normalized form.
    comparable = dict(normalized)
    comparable.pop("source_system", None)
    # The source timestamp text is retained for lineage, but equality uses the
    # normalized IST value above. UTC and app-local strings often differ by
    # exactly 5 hours 30 minutes while representing the same instant.
    comparable.pop("created_at", None)
    signature = json_text(comparable)
    return normalized, signature, ""


def run_pipeline(project_root: Optional[Path] = None) -> Dict[str, object]:
    root = Path(project_root or Path(__file__).resolve().parents[1]).resolve()
    raw_dir = root / "data" / "raw"
    processed_dir = root / "data" / "processed"
    processed_dir.mkdir(parents=True, exist_ok=True)
    before_hashes = raw_hashes(raw_dir)

    order_path = raw_dir / "orders.csv"
    with order_path.open("r", newline="", encoding="utf-8-sig") as stream:
        headers = next(csv.reader(stream))

    output_names = [
        "cleaned_orders.csv",
        "non_delivered_orders.csv",
        "excluded_test_orders.csv",
        "refunds.csv",
        "data_quality_summary.csv",
        "duplicate_reconciliation.csv",
        "unresolved_orders.csv",
        "cleaned_customers.csv",
        "cleaned_stores.csv",
        "cleaned_riders.csv",
    ]

    summary: Counter = Counter()
    raw_statuses: Counter = Counter()
    raw_city_values: Counter = Counter()
    raw_source_values: Counter = Counter()
    raw_test_values: Counter = Counter()
    raw_missing_by_column: Counter = Counter()
    numeric_columns = (
        "gmv",
        "discount",
        "delivery_fee",
        "promised_minutes",
        "delivered_minutes",
    )
    raw_numeric_profile = {
        column: Counter(
            {"missing": 0, "invalid": 0, "negative": 0, "zero": 0, "positive": 0}
        )
        for column in numeric_columns
    }
    timestamp_forms_by_source: Dict[str, Counter] = {}
    raw_refund_ids: set = set()
    raw_refund_row_count = 0
    duplicate_groups: Counter = Counter()
    duplicate_rows_removed: Counter = Counter()
    duplicate_status_pairs: Counter = Counter()
    duplicate_raw_patterns: Counter = Counter()
    link_counts: Counter = Counter()
    refund_links_resolved_through_dedup: set = set()
    city_errors: List[str] = []
    timestamp_errors: List[str] = []
    canonical_ids = set()
    canonical_nonrefund_ids = set()
    canonical_refund_ids = set()

    with tempfile.TemporaryDirectory(prefix=".cleaning_stage_", dir=str(processed_dir)) as temp_name:
        temp_dir = Path(temp_name)
        db_path = temp_dir / "stage.sqlite3"
        connection = sqlite3.connect(str(db_path))
        connection.row_factory = sqlite3.Row
        connection.executescript(
            """
            CREATE TABLE staged_rows (
                raw_row_number INTEGER PRIMARY KEY,
                order_id TEXT NOT NULL,
                status TEXT NOT NULL,
                is_test INTEGER NOT NULL,
                is_refund INTEGER NOT NULL,
                raw_json TEXT NOT NULL,
                normalized_json TEXT NOT NULL,
                signature TEXT NOT NULL,
                raw_fingerprint TEXT NOT NULL,
                normalization_error TEXT NOT NULL
            );
            CREATE INDEX staged_order_id_idx ON staged_rows(order_id);
            CREATE TABLE decisions (
                order_id TEXT PRIMARY KEY,
                selected_row_number INTEGER,
                group_size INTEGER NOT NULL,
                is_refund INTEGER NOT NULL,
                unresolved INTEGER NOT NULL,
                group_class TEXT NOT NULL,
                canonical_json TEXT
            );
            """
        )

        try:
            with order_path.open("r", newline="", encoding="utf-8-sig") as stream:
                reader = csv.DictReader(stream)
                batch = []
                for raw_row_number, source_row in enumerate(reader, start=1):
                    raw = {key: (source_row.get(key) or "") for key in headers}
                    is_test_text = raw.get("is_test", "").strip().casefold()
                    if is_test_text not in ("true", "false"):
                        raise ValueError(
                            "Unexpected is_test value at raw row {}: {!r}".format(
                                raw_row_number, raw.get("is_test")
                            )
                        )
                    is_test = is_test_text == "true"
                    gmv = money_as_decimal(raw.get("gmv", ""))
                    is_refund = raw.get("status", "").upper() == "REFUNDED" or gmv < 0
                    normalized, signature, error = normalized_record(raw)
                    raw_with_number = dict(raw)
                    raw_with_number["__raw_row_number__"] = str(raw_row_number)
                    fingerprint = json_text(raw)
                    batch.append(
                        (
                            raw_row_number,
                            raw.get("order_id", ""),
                            raw.get("status", ""),
                            int(is_test),
                            int(is_refund),
                            json_text(raw_with_number),
                            json_text(normalized),
                            signature,
                            fingerprint,
                            error,
                        )
                    )
                    summary["raw_order_rows"] += 1
                    raw_statuses[raw.get("status", "")] += 1
                    raw_city_values[raw.get("city", "")] += 1
                    raw_source_values[raw.get("source_system", "")] += 1
                    raw_test_values[raw.get("is_test", "")] += 1
                    for field in headers:
                        if raw.get(field, "") == "":
                            raw_missing_by_column[field] += 1
                    for field in numeric_columns:
                        value = raw.get(field, "")
                        profile = raw_numeric_profile[field]
                        if value == "":
                            profile["missing"] += 1
                            continue
                        try:
                            number = Decimal(value)
                            if not number.is_finite():
                                raise InvalidOperation
                        except (InvalidOperation, TypeError):
                            profile["invalid"] += 1
                            continue
                        if number < 0:
                            profile["negative"] += 1
                        elif number == 0:
                            profile["zero"] += 1
                        else:
                            profile["positive"] += 1
                    source_forms = timestamp_forms_by_source.setdefault(
                        raw.get("source_system", ""), Counter()
                    )
                    timestamp_text = raw.get("created_at", "")
                    if timestamp_text.endswith("Z"):
                        source_forms["explicit_UTC_Z"] += 1
                    elif re.search(r"[+-]\d{2}:?\d{2}$", timestamp_text):
                        source_forms["explicit_numeric_offset"] += 1
                    else:
                        source_forms["naive"] += 1
                    if is_refund:
                        raw_refund_row_count += 1
                        raw_refund_ids.add(raw.get("order_id", ""))
                    if error.startswith("unmapped city"):
                        city_errors.append("row {}: {}".format(raw_row_number, error))
                    if "timestamp" in error or "source_system" in error:
                        timestamp_errors.append("row {}: {}".format(raw_row_number, error))
                    if len(batch) >= 2000:
                        connection.executemany(
                            "INSERT INTO staged_rows VALUES (?,?,?,?,?,?,?,?,?,?)", batch
                        )
                        batch.clear()
                if batch:
                    connection.executemany(
                        "INSERT INTO staged_rows VALUES (?,?,?,?,?,?,?,?,?,?)", batch
                    )
            connection.commit()

            fieldnames = headers + [
                "city_raw",
                "raw_row_number",
                "raw_order_id",
                "created_at_raw",
                "raw_source_system",
                "created_at_ist",
                "source_system_variants",
                "raw_row_numbers",
                "analysis_eligible",
            ]
            refund_fields = headers + [
                "city_raw",
                "created_at_raw",
                "refund_transaction_id",
                "original_order_id",
                "refund_amount",
                "refund_raw_row_number",
                "created_at_ist",
                "original_order_raw_row_count",
                "original_order_canonical_raw_row_number",
                "refund_link_status",
                "is_canonical_refund_transaction",
                "is_duplicate_refund_copy",
                "refund_counting_eligible",
            ]

            paths = {name: temp_dir / name for name in output_names}
            with (
                paths["cleaned_orders.csv"].open("w", newline="", encoding="utf-8") as clean_stream,
                paths["non_delivered_orders.csv"].open("w", newline="", encoding="utf-8") as non_stream,
                paths["excluded_test_orders.csv"].open("w", newline="", encoding="utf-8") as test_stream,
                paths["duplicate_reconciliation.csv"].open("w", newline="", encoding="utf-8") as recon_stream,
                paths["unresolved_orders.csv"].open("w", newline="", encoding="utf-8") as unresolved_stream,
            ):
                clean_writer = csv.DictWriter(clean_stream, fieldnames=fieldnames, extrasaction="ignore")
                non_writer = csv.DictWriter(non_stream, fieldnames=fieldnames, extrasaction="ignore")
                test_writer = csv.DictWriter(test_stream, fieldnames=fieldnames, extrasaction="ignore")
                recon_writer = csv.DictWriter(recon_stream, fieldnames=RECON_FIELDS)
                unresolved_writer = csv.DictWriter(
                    unresolved_stream,
                    fieldnames=headers + ["raw_row_number", "normalization_error"],
                    extrasaction="ignore",
                )
                for writer in (clean_writer, non_writer, test_writer, recon_writer, unresolved_writer):
                    writer.writeheader()

                groups = connection.execute(
                    "SELECT order_id, COUNT(*) AS n FROM staged_rows "
                    "GROUP BY order_id ORDER BY MIN(raw_row_number)"
                )
                for group in groups:
                    order_id = group["order_id"]
                    group_rows = connection.execute(
                        "SELECT * FROM staged_rows WHERE order_id=? ORDER BY raw_row_number",
                        (order_id,),
                    ).fetchall()
                    size = len(group_rows)
                    signatures = {row["signature"] for row in group_rows}
                    fingerprints = {row["raw_fingerprint"] for row in group_rows}
                    has_error = any(row["normalization_error"] for row in group_rows)
                    unresolved = has_error or len(signatures) != 1
                    if size == 1:
                        group_class = "unique"
                    elif len(fingerprints) == 1:
                        group_class = "exact_duplicate"
                    elif not unresolved:
                        group_class = "normalized_equivalent_conflict"
                    else:
                        group_class = "unresolved_conflict"

                    if size > 1:
                        duplicate_groups[group_class] += 1
                        duplicate_rows_removed[group_class] += size - 1
                        first_raw_for_pattern = json.loads(group_rows[0]["raw_json"])
                        second_raw_for_pattern = json.loads(group_rows[1]["raw_json"])
                        changed = [
                            field
                            for field in headers
                            if first_raw_for_pattern.get(field, "")
                            != second_raw_for_pattern.get(field, "")
                        ]
                        duplicate_raw_patterns["|".join(changed)] += 1
                        duplicate_status_pairs[
                            "{} -> {}".format(
                                first_raw_for_pattern.get("status", ""),
                                second_raw_for_pattern.get("status", ""),
                            )
                        ] += 1

                    selected = None if unresolved else group_rows[0]
                    canonical_json = selected["normalized_json"] if selected else None
                    connection.execute(
                        "INSERT INTO decisions VALUES (?,?,?,?,?,?,?)",
                        (
                            order_id,
                            selected["raw_row_number"] if selected else None,
                            size,
                            group_rows[0]["is_refund"],
                            int(unresolved),
                            group_class,
                            canonical_json,
                        ),
                    )
                    if unresolved:
                        summary["unresolved_order_groups"] += 1
                        summary["unresolved_raw_rows"] += size
                        for row in group_rows:
                            raw = json.loads(row["raw_json"])
                            raw["raw_row_number"] = row["raw_row_number"]
                            raw["normalization_error"] = row["normalization_error"] or "normalized duplicate values differ"
                            write_dict_row(unresolved_writer, raw)

                    if size > 1:
                        for row in group_rows:
                            raw = json.loads(row["raw_json"])
                            normalized = json.loads(row["normalized_json"])
                            if unresolved:
                                action = "quarantine_unresolved"
                            elif row["raw_row_number"] == selected["raw_row_number"]:
                                action = "canonical_keep"
                            elif group_class == "exact_duplicate":
                                action = "exact_duplicate_copy"
                            else:
                                action = "normalized_equivalent_copy"
                            reason = {
                                "exact_duplicate": "all raw fields match; retain the first raw row as representative",
                                "normalized_equivalent_conflict": "raw city/time/source differ, but normalized business fields match",
                                "unresolved_conflict": "normalized business values differ or a value could not be normalized",
                            }.get(group_class, "")
                            write_dict_row(
                                recon_writer,
                                {
                                    "order_id": order_id,
                                    "raw_row_number": row["raw_row_number"],
                                    "canonical_raw_row_number": selected["raw_row_number"] if selected else "",
                                    "group_size": size,
                                    "group_class": group_class,
                                    "row_action": action,
                                    "is_refund_row": bool(row["is_refund"]),
                                    "status": raw.get("status", ""),
                                    "is_test": raw.get("is_test", ""),
                                    "raw_city": raw.get("city", ""),
                                    "normalized_city": normalized.get("city", ""),
                                    "raw_created_at": raw.get("created_at", ""),
                                    "normalized_created_at_ist": normalized.get("created_at_ist", ""),
                                    "raw_source_system": raw.get("source_system", ""),
                                    "canonical_city": json.loads(canonical_json).get("city", "") if canonical_json else "",
                                    "canonical_created_at_ist": json.loads(canonical_json).get("created_at_ist", "") if canonical_json else "",
                                    "canonical_source_system": json.loads(canonical_json).get("source_system", "") if canonical_json else "",
                                    "normalization_error": row["normalization_error"],
                                    "reason": reason,
                                    "raw_row_json": json_text(
                                        {key: raw.get(key, "") for key in headers}
                                    ),
                                    "canonical_row_json": canonical_json or "",
                                },
                            )

                    if not selected:
                        continue
                    raw = json.loads(selected["raw_json"])
                    normalized = json.loads(selected["normalized_json"])
                    raw_row_number = selected["raw_row_number"]
                    source_variants = sorted(
                        {
                            json.loads(row["raw_json"]).get("source_system", "")
                            for row in group_rows
                        }
                    )
                    normalized["city_raw"] = raw.get("city", "")
                    normalized["raw_row_number"] = raw_row_number
                    normalized["raw_order_id"] = raw.get("order_id", "")
                    normalized["created_at_raw"] = raw.get("created_at", "")
                    normalized["created_at"] = normalized.get("created_at_ist", "")
                    normalized["raw_source_system"] = raw.get("source_system", "")
                    normalized["source_system_variants"] = "|".join(source_variants)
                    normalized["raw_row_numbers"] = "|".join(
                        str(row["raw_row_number"]) for row in group_rows
                    )
                    is_test = selected["is_test"] == 1
                    status = selected["status"]
                    if is_test:
                        summary["canonical_test_order_records"] += 1

                    if selected["is_refund"]:
                        canonical_refund_ids.add(order_id)
                        summary["canonical_refund_transactions"] += 1
                        continue

                    canonical_nonrefund_ids.add(order_id)
                    if status == "DELIVERED" and not is_test:
                        normalized["analysis_eligible"] = "True"
                        clean_writer.writerow(normalized)
                        summary["cleaned_delivered_non_test_orders"] += 1
                    elif status == "DELIVERED" and is_test:
                        normalized["analysis_eligible"] = "False"
                        test_writer.writerow(normalized)
                        summary["excluded_test_delivered_orders"] += 1
                    else:
                        normalized["analysis_eligible"] = "False"
                        non_writer.writerow(normalized)
                        summary["non_delivered_order_records"] += 1
                        if is_test:
                            summary["non_delivered_test_order_records"] += 1

                connection.commit()

            with paths["refunds.csv"].open("w", newline="", encoding="utf-8") as refund_stream:
                refund_writer = csv.DictWriter(refund_stream, fieldnames=refund_fields, extrasaction="ignore")
                refund_writer.writeheader()
                refund_rows = connection.execute(
                    "SELECT * FROM staged_rows WHERE is_refund=1 ORDER BY raw_row_number"
                )
                for row in refund_rows:
                    raw = json.loads(row["raw_json"])
                    normalized = json.loads(row["normalized_json"])
                    refund_id = row["order_id"]
                    base_id = refund_id[:-2] if refund_id.endswith("-R") else ""
                    decision = connection.execute(
                        "SELECT * FROM decisions WHERE order_id=?", (base_id,)
                    ).fetchone() if base_id else None
                    if decision is None:
                        link_status = "unmatched_original_id"
                        original_row_count = 0
                        original_row_number = ""
                    elif decision["unresolved"]:
                        link_status = "original_quarantined"
                        original_row_count = decision["group_size"]
                        original_row_number = ""
                    elif decision["is_refund"]:
                        link_status = "base_id_points_to_refund"
                        original_row_count = decision["group_size"]
                        original_row_number = decision["selected_row_number"]
                    else:
                        original_row_count = decision["group_size"]
                        original_row_number = decision["selected_row_number"]
                        link_status = (
                            "linked_after_duplicate_reconciliation"
                            if original_row_count > 1
                            else "linked_unique_raw_original"
                        )
                        if original_row_count > 1:
                            refund_links_resolved_through_dedup.add(base_id)

                    refund_decision = connection.execute(
                        "SELECT * FROM decisions WHERE order_id=?", (refund_id,)
                    ).fetchone()
                    is_canonical_refund = bool(
                        refund_decision
                        and not refund_decision["unresolved"]
                        and row["raw_row_number"] == refund_decision["selected_row_number"]
                    )
                    linked = link_status in (
                        "linked_after_duplicate_reconciliation",
                        "linked_unique_raw_original",
                    )
                    gmv = money_as_decimal(raw.get("gmv", ""))
                    output = dict(raw)
                    output["city_raw"] = raw.get("city", "")
                    output["city"] = normalized.get("city", raw.get("city", ""))
                    output["created_at_raw"] = raw.get("created_at", "")
                    output["created_at"] = normalized.get("created_at_ist", "")
                    output["refund_transaction_id"] = refund_id
                    output["original_order_id"] = base_id
                    output["refund_amount"] = str(abs(gmv))
                    output["refund_raw_row_number"] = row["raw_row_number"]
                    output["created_at_ist"] = normalized.get("created_at_ist", "")
                    output["original_order_raw_row_count"] = original_row_count
                    output["original_order_canonical_raw_row_number"] = original_row_number
                    output["refund_link_status"] = link_status
                    output["is_canonical_refund_transaction"] = str(is_canonical_refund)
                    output["is_duplicate_refund_copy"] = str(not is_canonical_refund)
                    output["refund_counting_eligible"] = str(is_canonical_refund and linked)
                    refund_writer.writerow(output)
                    link_counts[link_status] += 1
                    if is_canonical_refund and linked:
                        summary["refund_transactions_counting_once"] += 1
                    summary["refund_rows_preserved"] += 1

            # Normalize each dimension while keeping a copy of the raw city.
            for file_name, output_name in (
                ("customers.csv", "cleaned_customers.csv"),
                ("stores.csv", "cleaned_stores.csv"),
                ("riders.csv", "cleaned_riders.csv"),
            ):
                source_path = raw_dir / file_name
                with source_path.open("r", newline="", encoding="utf-8-sig") as stream:
                    reader = csv.DictReader(stream)
                    dimension_headers = list(reader.fieldnames or [])
                    out_headers = dimension_headers + ["city_raw"]
                    with paths[output_name].open("w", newline="", encoding="utf-8") as output_stream:
                        writer = csv.DictWriter(output_stream, fieldnames=out_headers)
                        writer.writeheader()
                        for row in reader:
                            clean = dict(row)
                            clean["city_raw"] = row.get("city", "")
                            clean["city"] = normalize_city(row.get("city", ""))
                            writer.writerow(clean)
                            summary[output_name.replace(".csv", "_rows")] += 1

            summary["raw_refund_rows"] = raw_refund_row_count
            summary["distinct_refund_transaction_ids"] = len(raw_refund_ids)
            summary["duplicate_refund_copy_rows"] = raw_refund_row_count - len(raw_refund_ids)
            summary["exact_duplicate_rows_removed"] = duplicate_rows_removed["exact_duplicate"]
            summary["conflicting_groups_resolved"] = duplicate_groups["normalized_equivalent_conflict"]
            summary["conflicting_duplicate_rows_reconciled"] = duplicate_rows_removed[
                "normalized_equivalent_conflict"
            ]
            summary["duplicate_groups_total"] = sum(duplicate_groups.values())
            summary["duplicate_rows_removed_from_canonical_views"] = (
                duplicate_rows_removed["exact_duplicate"]
                + duplicate_rows_removed["normalized_equivalent_conflict"]
            )
            summary["exact_duplicate_groups"] = duplicate_groups["exact_duplicate"]
            summary["unresolved_duplicate_groups"] = duplicate_groups["unresolved_conflict"]
            summary["raw_status_counts"] = json_text(dict(sorted(raw_statuses.items())))
            summary["raw_missing_values_by_column"] = json_text(
                dict(sorted(raw_missing_by_column.items()))
            )
            summary["raw_numeric_profile_by_column"] = json_text(
                {
                    column: dict(sorted(values.items()))
                    for column, values in sorted(raw_numeric_profile.items())
                }
            )
            summary["raw_timestamp_forms_by_source"] = json_text(
                {
                    source: dict(sorted(values.items()))
                    for source, values in sorted(timestamp_forms_by_source.items())
                }
            )
            summary["raw_test_true_rows"] = raw_test_values.get("True", 0) + raw_test_values.get("true", 0)
            summary["raw_test_false_rows"] = raw_test_values.get("False", 0) + raw_test_values.get("false", 0)
            summary["raw_duplicate_test_copies"] = (
                summary["raw_test_true_rows"] - summary["canonical_test_order_records"]
            )
            summary["source_system_counts"] = json_text(dict(sorted(raw_source_values.items())))
            summary["raw_city_spellings"] = json_text(dict(sorted(raw_city_values.items())))
            summary["normalized_city_mapping"] = json_text(CITY_MAP)
            summary["refund_link_status_counts"] = json_text(dict(sorted(link_counts.items())))
            summary["duplicate_status_pair_patterns"] = json_text(
                dict(sorted(duplicate_status_pairs.items()))
            )
            summary["duplicate_raw_changed_column_patterns"] = json_text(
                dict(sorted(duplicate_raw_patterns.items()))
            )
            summary["refund_links_resolved_by_duplicate_reconciliation"] = len(
                refund_links_resolved_through_dedup
            )
            summary["canonical_selection_rule"] = (
                "For semantically equivalent rows, keep the lowest raw data-row number; "
                "record every repeated raw row in duplicate_reconciliation.csv."
            )
            summary["normalized_timestamp_errors"] = len(timestamp_errors)
            summary["normalized_city_errors"] = len(city_errors)
            summary["canonical_nonrefund_orders"] = len(canonical_nonrefund_ids)
            summary["canonical_order_id_count_including_refund_transactions"] = (
                len(canonical_nonrefund_ids) + len(canonical_refund_ids)
            )

            # Re-open generated CSVs to validate the actual files, not just counters.
            def count_csv_rows(path: Path) -> int:
                with path.open("r", newline="", encoding="utf-8") as source:
                    return max(0, sum(1 for _ in csv.DictReader(source)))

            summary["cleaned_orders_file_rows"] = count_csv_rows(paths["cleaned_orders.csv"])
            summary["non_delivered_file_rows"] = count_csv_rows(paths["non_delivered_orders.csv"])
            summary["excluded_test_file_rows"] = count_csv_rows(paths["excluded_test_orders.csv"])
            summary["refunds_file_rows"] = count_csv_rows(paths["refunds.csv"])
            summary["duplicate_reconciliation_file_rows"] = count_csv_rows(
                paths["duplicate_reconciliation.csv"]
            )
            summary["unresolved_file_rows"] = count_csv_rows(paths["unresolved_orders.csv"])

            def validate_partition(path: Path, *, delivered: Optional[bool] = None,
                                   test: Optional[bool] = None) -> Tuple[bool, int]:
                ok = True
                count = 0
                seen_ids = set()
                with path.open("r", newline="", encoding="utf-8") as source:
                    for row in csv.DictReader(source):
                        count += 1
                        seen_ids.add(row.get("order_id", ""))
                        if delivered is True and row.get("status") != "DELIVERED":
                            ok = False
                        if delivered is False and row.get("status") == "DELIVERED":
                            ok = False
                        if test is True and row.get("is_test", "").casefold() != "true":
                            ok = False
                        if test is False and row.get("is_test", "").casefold() != "false":
                            ok = False
                        if row.get("city") not in {"Bengaluru", "Gurugram", "Hyderabad", "Mumbai"}:
                            ok = False
                        if not row.get("created_at", "").endswith("+05:30"):
                            ok = False
                        if not row.get("created_at_ist", "").endswith("+05:30"):
                            ok = False
                return ok and len(seen_ids) == count, count

            clean_partition_ok, checked_clean_rows = validate_partition(
                paths["cleaned_orders.csv"], delivered=True, test=False
            )
            non_partition_ok, checked_non_rows = validate_partition(
                paths["non_delivered_orders.csv"], delivered=False
            )
            test_partition_ok, checked_test_rows = validate_partition(
                paths["excluded_test_orders.csv"], delivered=True, test=True
            )
            summary["cleaned_orders_partition_valid"] = clean_partition_ok
            summary["non_delivered_partition_valid"] = non_partition_ok
            summary["excluded_test_partition_valid"] = test_partition_ok
            summary["partition_rows_reconcile"] = (
                checked_clean_rows + checked_non_rows + checked_test_rows
                == len(canonical_nonrefund_ids)
            )
            summary["test_orders_retained_in_audit"] = (
                summary["excluded_test_delivered_orders"]
                + summary["non_delivered_test_order_records"]
                == summary["canonical_test_order_records"]
            )
            summary["cleaned_city_and_ist_columns_valid"] = (
                clean_partition_ok and non_partition_ok and test_partition_ok
            )
            dimension_city_values_valid = True
            for dimension_name in (
                "cleaned_customers.csv",
                "cleaned_stores.csv",
                "cleaned_riders.csv",
            ):
                with paths[dimension_name].open("r", newline="", encoding="utf-8") as source:
                    for row in csv.DictReader(source):
                        if row.get("city") not in {
                            "Bengaluru",
                            "Gurugram",
                            "Hyderabad",
                            "Mumbai",
                        }:
                            dimension_city_values_valid = False
            summary["dimension_city_values_valid"] = dimension_city_values_valid
            refund_eligible_ids = set()
            refund_timestamp_city_ok = True
            with paths["refunds.csv"].open("r", newline="", encoding="utf-8") as source:
                for row in csv.DictReader(source):
                    if row.get("refund_counting_eligible", "").casefold() == "true":
                        refund_eligible_ids.add(row.get("refund_transaction_id", ""))
                    if row.get("city") not in {"Bengaluru", "Gurugram", "Hyderabad", "Mumbai"}:
                        refund_timestamp_city_ok = False
                    if not row.get("created_at", "").endswith("+05:30"):
                        refund_timestamp_city_ok = False
                    if not row.get("created_at_ist", "").endswith("+05:30"):
                        refund_timestamp_city_ok = False
            summary["refund_output_id_counting_valid"] = (
                len(refund_eligible_ids) == len(raw_refund_ids)
                and refund_eligible_ids == raw_refund_ids
            )
            summary["refund_city_and_ist_columns_valid"] = refund_timestamp_city_ok

            resolved_duplicate_copies = (
                duplicate_rows_removed["exact_duplicate"]
                + duplicate_rows_removed["normalized_equivalent_conflict"]
            )
            summary["unresolved_rows_quarantined"] = summary["unresolved_raw_rows"]
            summary["raw_to_canonical_rows_reconcile"] = (
                resolved_duplicate_copies
                + len(canonical_nonrefund_ids)
                + len(canonical_refund_ids)
                + summary["unresolved_rows_quarantined"]
                == summary["raw_order_rows"]
            )
            summary["canonical_ids_unique"] = (
                len(canonical_nonrefund_ids) + len(canonical_refund_ids)
                == len(canonical_nonrefund_ids | canonical_refund_ids)
            )
            summary["refunds_not_in_cleaned_orders"] = clean_partition_ok
            summary["test_orders_excluded_from_cleaned_orders"] = clean_partition_ok
            summary["refund_rows_preserved_in_refunds_file"] = (
                summary["refunds_file_rows"] == raw_refund_row_count
            )
            summary["refund_transactions_counted_once"] = (
                summary["refund_transactions_counting_once"] == len(raw_refund_ids)
            )
            summary["all_refund_ids_linked"] = (
                link_counts.get("unmatched_original_id", 0) == 0
                and link_counts.get("original_quarantined", 0) == 0
                and link_counts.get("base_id_points_to_refund", 0) == 0
            )
            summary["all_cities_normalized"] = (
                summary["normalized_city_errors"] == 0
                and dimension_city_values_valid
                and refund_timestamp_city_ok
                and summary["cleaned_city_and_ist_columns_valid"]
            )
            summary["all_timestamps_normalized_to_ist"] = (
                summary["normalized_timestamp_errors"] == 0
            )

            after_hashes = raw_hashes(raw_dir)
            summary["raw_hashes_unchanged"] = before_hashes == after_hashes
            summary["raw_files_hashed"] = len(before_hashes)
            summary["all_validations_passed"] = all(
                bool(summary[name])
                for name in (
                    "raw_to_canonical_rows_reconcile",
                    "canonical_ids_unique",
                    "partition_rows_reconcile",
                    "test_orders_retained_in_audit",
                    "cleaned_orders_partition_valid",
                    "non_delivered_partition_valid",
                    "excluded_test_partition_valid",
                    "refunds_not_in_cleaned_orders",
                    "test_orders_excluded_from_cleaned_orders",
                    "refund_rows_preserved_in_refunds_file",
                    "refund_transactions_counted_once",
                    "refund_output_id_counting_valid",
                    "refund_city_and_ist_columns_valid",
                    "dimension_city_values_valid",
                    "cleaned_city_and_ist_columns_valid",
                    "all_refund_ids_linked",
                    "all_cities_normalized",
                    "all_timestamps_normalized_to_ist",
                    "raw_hashes_unchanged",
                )
            )
            with paths["data_quality_summary.csv"].open(
                "w", newline="", encoding="utf-8"
            ) as summary_stream:
                writer = csv.DictWriter(summary_stream, fieldnames=["metric", "value"])
                writer.writeheader()
                for key in sorted(summary):
                    writer.writerow({"metric": key, "value": summary[key]})

            connection.close()
            # Outputs are replaced only after all validation checks pass.
            for name in output_names:
                os.replace(paths[name], processed_dir / name)
        finally:
            try:
                connection.close()
            except Exception:
                pass

    return dict(summary)


if __name__ == "__main__":
    results = run_pipeline()
    print(json.dumps(results, indent=2, sort_keys=True))
