"""纯函数业务规则：记录校验、开批闸门、核销与差异单生成。

本模块不触碰数据库，全部以普通 dict / list 为输入输出，便于单测覆盖。
记录结构（两边统一）：
    {"record_no": str, "amount_cents": int, 可选 "detail": str}
其中 record_no 是边内编号（从第 1 卷各自编号的记录层级），
也是两边勾稽的匹配键；amount_cents 为人民币分整数。
"""
from collections import defaultdict

from .constants import DiffKind, SIDES, Side


class GateError(ValueError):
    """开批前整批校验失败：缺卷、条数不符或边内跨卷重号。"""


class RecordError(ValueError):
    """单条记录结构不合法。"""


def validate_record(raw, index: int) -> dict:
    if not isinstance(raw, dict):
        raise RecordError(f"第 {index} 条记录必须是对象")
    record_no = raw.get("record_no")
    if not isinstance(record_no, str) or not record_no.strip():
        raise RecordError(f"第 {index} 条记录缺少非空 record_no")
    amount = raw.get("amount_cents")
    if isinstance(amount, bool) or not isinstance(amount, int):
        raise RecordError(f"记录 {record_no} 的 amount_cents 必须是整数分")
    if amount < 0:
        raise RecordError(f"记录 {record_no} 的金额不能为负")
    return {"record_no": record_no.strip(), "amount_cents": amount,
            "detail": raw.get("detail")}


def validate_volume_records(raw_records) -> list[dict]:
    if not isinstance(raw_records, list):
        raise RecordError("一卷的记录必须是数组")
    return [validate_record(item, idx) for idx, item in enumerate(raw_records)]


def expected_numbers(volume_count: int) -> set[int]:
    """各边从第 1 卷连续编号，应到卷号集合为 1..volume_count。"""
    return set(range(1, volume_count + 1))


def run_gate(side: Side, *, volume_count: int, expected_records: int,
             received_volumes: dict[int, dict]) -> list[str]:
    """对一边做开批校验，返回问题清单；空清单表示通过。

    received_volumes: {卷号: {"records": [...规范化记录...], ...}}
    校验三项硬性闸门：
      1. 缺卷（应到卷号未齐，含卷号越界）；
      2. 实际记录总数与申报总数不符；
      3. 同一边记录跨卷重号。
    """
    problems: list[str] = []
    expected = expected_numbers(volume_count)
    actual = set(received_volumes)

    missing = sorted(expected - actual)
    if missing:
        problems.append(f"{side} 缺卷: {missing}")
    out_of_range = sorted(actual - expected)
    if out_of_range:
        problems.append(f"{side} 卷号越界: {out_of_range}")

    present = [number for number in received_volumes if number in expected]
    total = sum(len(received_volumes[number]["records"]) for number in present)
    if total != expected_records:
        problems.append(
            f"{side} 记录总数不符: 申报 {expected_records}，实收 {total}")

    # 仅“跨卷重号”才触发拒收：同一 record_no 出现在两个及以上不同卷。
    locations: dict[str, set[int]] = defaultdict(set)
    for number in sorted(present):
        for record in received_volumes[number]["records"]:
            locations[record["record_no"]].add(number)
    for key in sorted(key for key, volumes in locations.items() if len(volumes) > 1):
        problems.append(
            f"{side} 记录 {key} 跨卷重号，出现于卷 {sorted(locations[key])}")
    return problems


def reconcile(manifest_volumes: dict[int, dict],
              carrier_volumes: dict[int, dict]) -> list[dict]:
    """全外连接勾稽，按 record_no 匹配，输出差异条目。

    每条差异都带两边来源卷号，保证差异单能回溯用过的原卷。
    """
    def index_by_no(volumes):
        indexed = {}
        for number in sorted(volumes):
            for record in volumes[number]["records"]:
                indexed[record["record_no"]] = {
                    "record": record,
                    "volume_no": number,
                    "volume_id": volumes[number].get("volume_id"),
                }
        return indexed

    left = index_by_no(manifest_volumes)
    right = index_by_no(carrier_volumes)
    entries: list[dict] = []
    for key in sorted(set(left) | set(right)):
        lhs = left.get(key)
        rhs = right.get(key)
        base = {"record_no": key}
        if lhs and rhs:
            base["manifest_volume"] = lhs["volume_no"]
            base["carrier_volume"] = rhs["volume_no"]
            base["manifest_amount_cents"] = lhs["record"]["amount_cents"]
            base["carrier_amount_cents"] = rhs["record"]["amount_cents"]
            if lhs["record"]["amount_cents"] == rhs["record"]["amount_cents"]:
                base["kind"] = DiffKind.MATCHED
                base["delta_cents"] = 0
            else:
                base["kind"] = DiffKind.AMOUNT_MISMATCH
                base["delta_cents"] = (
                    rhs["record"]["amount_cents"] - lhs["record"]["amount_cents"])
        elif lhs:
            base["kind"] = DiffKind.MANIFEST_ONLY
            base["manifest_volume"] = lhs["volume_no"]
            base["carrier_volume"] = None
            base["manifest_amount_cents"] = lhs["record"]["amount_cents"]
            base["carrier_amount_cents"] = None
            base["delta_cents"] = -lhs["record"]["amount_cents"]
        else:
            base["kind"] = DiffKind.CARRIER_ONLY
            base["manifest_volume"] = None
            base["carrier_volume"] = rhs["volume_no"]
            base["manifest_amount_cents"] = None
            base["carrier_amount_cents"] = rhs["record"]["amount_cents"]
            base["delta_cents"] = rhs["record"]["amount_cents"]
        entries.append(base)
    return entries


def summarize(entries: list[dict]) -> dict:
    counts = {kind: 0 for kind in DiffKind}
    manifest_total = carrier_total = 0
    for entry in entries:
        counts[entry["kind"]] += 1
        if entry["manifest_amount_cents"] is not None:
            manifest_total += entry["manifest_amount_cents"]
        if entry["carrier_amount_cents"] is not None:
            carrier_total += entry["carrier_amount_cents"]
    return {
        "entry_count": len(entries),
        "counts": {kind.value: counts[kind] for kind in DiffKind},
        "manifest_total_cents": manifest_total,
        "carrier_total_cents": carrier_total,
        "net_delta_cents": carrier_total - manifest_total,
        "has_discrepancy": any(
            entry["kind"] != DiffKind.MATCHED for entry in entries),
    }


def build_report(batch: dict, volumes_by_side: dict[str, dict[int, dict]],
                 entries: list[dict]) -> dict:
    """组装唯一一份差异单：结论 + 差异条目 + 用过的原卷清单。"""
    used_volumes = {}
    for side in SIDES:
        used = []
        for number in sorted(volumes_by_side[side.value]):
            volume = volumes_by_side[side.value][number]
            used.append({
                "volume_no": number,
                "volume_id": volume.get("volume_id"),
                "receipt_id": volume.get("receipt_id"),
                "content_hash": volume["content_hash"],
                "record_count": len(volume["records"]),
            })
        used_volumes[side.value] = used
    return {
        "batch_id": batch["id"],
        "state": batch["state"],
        "declared": batch["declared"],
        "summary": summarize(entries),
        "entries": entries,
        "used_volumes": used_volumes,
    }
