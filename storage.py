"""能力値の記憶と戦績。data フォルダの JSON ファイルに保存する。"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path

log = logging.getLogger("nomikurabe")
RECENT = 10     # 覚えておく直近の勝負の数


def load(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError:      # 壊れていたら、上書きで失わないように別名で残す
        backup = path.with_name(f"{path.stem}.broken-{int(time.time())}{path.suffix}")
        path.replace(backup)
        log.exception("%s を読めませんでした。%s に残して、空から始めます", path.name, backup.name)
        return {}


def save(path: Path, data: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def add_result(records: dict, uid: int, *, won: bool, vs_cpu: bool, team: bool = False, me: str, foe: str,
               cups: int, yen: int, best: tuple[str, int] | None, date: str):
    """1人ぶんの勝負の結果を足し込む。"""
    r = records.setdefault(str(uid), {})
    score = r.setdefault("team" if team else "cpu" if vs_cpu else "pvp", [0, 0])    # [勝ち, 負け]
    score[0 if won else 1] += 1
    r["cups"] = r.get("cups", 0) + cups
    r["yen"] = r.get("yen", 0) + yen
    if best and best[1] > r.get("best", ["", 0])[1]:
        r["best"] = list(best)
    r["recent"] = [{"date": date, "me": me, "foe": foe, "won": won, "cpu": vs_cpu},
                   *r.get("recent", [])][:RECENT]
