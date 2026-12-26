"""验证账号昵称、卡号脱敏和平台展示规则。"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from card_binder.config import SITES
from card_binder.storage import STATUS_FAILED, STATUS_SUCCESS


def _mask_card_number(value: str) -> str:
    compact = "".join(str(value or "").split())
    if not compact:
        return "—"
    if len(compact) <= 8:
        return compact
    return compact[:4] + " **** " + compact[-4:]


def _mask_secret(value: str) -> str:
    if not value:
        return "—"
    if len(value) <= 4:
        return "****"
    return value[:4] + "****"


def main() -> None:
    with tempfile.TemporaryDirectory() as temp:
        data_dir = Path(temp)
        os.environ["CARD_BINDER_DATA_DIR"] = str(data_dir)
        import card_binder.config as config
        config.DATA_DIR = data_dir
        config.DB_PATH = data_dir / "card_binder.sqlite3"
        import card_binder.storage as storage
        storage.DB_PATH = config.DB_PATH
        import card_binder.web_app as web_app
        web_app.DATA_DIR = data_dir
        web_app.EXPORT_DIR = data_dir / "exports"
        web_app.SITE_CONFIG_PATH = data_dir / "site_config.json"
        web_app.Storage = lambda: storage.Storage(config.DB_PATH, data_dir / "binder.log")

        assert "tmall" in SITES and "ctrip" not in SITES
        assert _mask_card_number("JDV40720312681000947") == "JDV4 **** 0947"
        assert _mask_secret("78FB-832B-A1F3-6B4E") == "78FB****"

        service = web_app.BinderService()
        account_id = service.storage.add_account("8623", "jd", status="online")
        service.storage.update_account(
            account_id,
            cookies=[{"name": "pin", "value": "jd_js51g6rh99mxez"}],
        )
        service.storage.import_orders(
            [("JDV40720312681000947", "78FB-832B-A1F3-6B4E")],
            "jd",
            account_id,
            "8623",
            "batch-display",
        )
        order_id = service.storage.list_orders(limit=10)[0]["id"]
        before = service.snapshot()["orders"][0]
        assert before["account_name"] == "jd_js51g6rh99mxez", before
        assert before["card_no"] == "JDV4 **** 0947", before
        assert before["card_pwd"] == "78FB****", before

        service.storage.finish_order(order_id, STATUS_SUCCESS, "绑定成功")
        after = service.snapshot()["orders"][0]
        assert after["account_name"] == "jd_js51g6rh99mxez", after
        assert after["card_no"] == "JDV40720312681000947", after
        assert after["card_pwd"] == "78FB-832B-A1F3-6B4E", after

        service.storage.finish_order(order_id, STATUS_FAILED, "卡密错误")
        failed = service.snapshot()["orders"][0]
        assert failed["card_no"] == "JDV4 **** 0947", failed
        assert failed["card_pwd"] == "78FB****", failed
        service.shutdown()
    print("RESULT display=PASS")


if __name__ == "__main__":
    main()
