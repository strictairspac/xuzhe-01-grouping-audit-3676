from enum import StrEnum


class Side(StrEnum):
    MANIFEST = "manifest"  # 护箱清册
    CARRIER = "carrier"    # 承运账单


SIDES = (Side.MANIFEST, Side.CARRIER)


class BatchState(StrEnum):
    OPEN = "open"                # 收卷中
    REJECTED = "rejected"        # 开批校验失败（缺卷/条数/重号），整批不核销
    RECONCILED = "reconciled"    # 已自动核销，差异单已生成


class SubmissionOutcome(StrEnum):
    ACCEPTED = "accepted"  # 首次收下
    DUPLICATE = "duplicate"  # 同卷同内容重试，幂等不新增
    REJECTED = "rejected"  # 同边同卷号换了内容


class DiffKind(StrEnum):
    MATCHED = "matched"                  # 两边都有且一致
    AMOUNT_MISMATCH = "amount_mismatch"  # 两边都有但金额不符
    MANIFEST_ONLY = "manifest_only"      # 只有清册
    CARRIER_ONLY = "carrier_only"        # 只有账单
