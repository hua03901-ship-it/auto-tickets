from __future__ import annotations

import argparse
import json
import mimetypes
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.config import settings
from app.db import Database
from app.model_client import OpenAICompatibleClient


PROMPTS = {
    "invoice": """你是中文发票识别器。识别图片中的发票，只输出一个 JSON 对象，不要输出 Markdown。
字段：document_type 固定为 invoice；invoice_type；invoice_number；issue_date（YYYY-MM-DD）；buyer_name；buyer_tax_id；seller_name；seller_tax_id；amount_without_tax（数字）；tax_amount（数字）；total_amount（价税合计数字）；items（数组，每项包含 name、category、amount_without_tax、tax_amount）。
invoice_number 必须从右上角“发票号码”逐字符抄录，输出前再次对照原图核对位数，禁止自行补零。看不清的字段用 null，不要猜测。""",
    "multimodal": """你是订单截图识别器。识别截图中的所有逻辑订单，只输出一个 JSON 对象，不要输出 Markdown。
格式：document_type 固定为 order；orders 为数组。一个店铺订单卡片/一个“实付款”区域算一笔逻辑订单，即使其中有多行商品。每笔订单包含 paid_amount（整笔实付数字）、refund_amount（无退款为0）、order_date（YYYY-MM-DD 或 null）、category_suggestion、notes，以及 items 数组；items 每项包含 item_name、quantity、line_amount。商品行金额只能放入 items，禁止把同一店铺卡片内的多行商品拆成多笔 orders。看不清的字段用 null，不要猜测。""",
}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("model_type", choices=["invoice", "multimodal"])
    parser.add_argument("image", type=Path)
    parser.add_argument("--config-id", type=int)
    args = parser.parse_args()

    database = Database(settings.database_path)
    database.initialize()
    config = database.model_config_for_use(args.config_id) if args.config_id else database.active_model_config(args.model_type)
    if not config:
        raise SystemExit(f"没有启用的 {args.model_type} 模型")
    if config["model_type"] != args.model_type:
        raise SystemExit("指定的模型配置类型与测试类型不一致")
    image_path = args.image.resolve()
    mime_type = mimetypes.guess_type(image_path.name)[0] or "image/png"
    client = OpenAICompatibleClient(
        base_url=config["base_url"], model_name=config["model_name"], api_key=config["api_key"]
    )
    result = client.analyze_image(image_path.read_bytes(), mime_type, PROMPTS[args.model_type])
    print(
        json.dumps(
            {
                "ok": result.ok,
                "model": config["model_name"],
                "status_code": result.status_code,
                "latency_ms": result.latency_ms,
                "message": result.message,
                "content": result.content,
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
