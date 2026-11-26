"""
過去データ一括取得スクリプト
usage: python backfill.py 2024-01 2024-12
"""
import sys
import subprocess
from datetime import date


def iter_months(start: str, end: str):
    sy, sm = map(int, start.split("-"))
    ey, em = map(int, end.split("-"))
    y, m = sy, sm
    while (y, m) <= (ey, em):
        yield f"{y:04d}-{m:02d}"
        m += 1
        if m > 12:
            m = 1
            y += 1


if len(sys.argv) < 3:
    print("usage: python backfill.py YYYY-MM YYYY-MM")
    sys.exit(1)

start_month = sys.argv[1]
end_month   = sys.argv[2]
months = list(iter_months(start_month, end_month))
print(f"バックフィル対象: {start_month} 〜 {end_month}（{len(months)}ヶ月）", flush=True)

failed = []
for month in months:
    print(f"\n{'='*50}", flush=True)
    print(f"取得中: {month}", flush=True)
    result = subprocess.run(
        ["python", "scraper_all.py", "--month", month],
        capture_output=False
    )
    if result.returncode != 0:
        print(f"WARNING: {month} 失敗 (code={result.returncode})", flush=True)
        failed.append(month)
    else:
        print(f"完了: {month}", flush=True)

print(f"\n{'='*50}")
print(f"バックフィル終了: {len(months) - len(failed)}/{len(months)} 成功")
if failed:
    print(f"失敗月: {', '.join(failed)}")
