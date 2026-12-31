"""Автономный воркер автозакрытия смен (альтернатива встроенному background task).

Запуск:
    python scripts/auto_close_worker.py --interval 300

В docker compose встроенный воркер уже работает в процессе API; этот скрипт
можно запускать отдельно (cron/Lambda/отдельный контейнер).
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.services.shifts_service import auto_close_stale_shifts  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="Автозакрытие смен COLIBRI (3 часа бездействия)")
    parser.add_argument("--interval", type=int, default=300, help="Интервал проверки, сек (по умолчанию 300)")
    parser.add_argument("--once", action="store_true", help="Выполнить одну проверку и выйти")
    args = parser.parse_args()

    while True:
        closed = auto_close_stale_shifts()
        print(f"Автозакрыто смен: {len(closed)}")
        if args.once:
            return
        time.sleep(max(1, args.interval))


if __name__ == "__main__":
    main()
