"""Apply settings sent from the website as a GitHub issue body (JSON) to config.json."""
import json
import re
import sys
from pathlib import Path

ALLOWED = {
    "criteria": {"minChangeEarly": (1, 200), "minChange": (1, 500), "minRelVol": (0, 50), "minPrice": (0, 1000),
                 "maxPrice": (0, 100000), "minVolume": (0, 1e10), "minDollarVol": (0, 1e12),
                 "minPreVolume": (0, 1e10), "limit": (1, 200), "maxTelegram": (0, 200), "notify": None},
    "schedule": {"every": (1, 60), "pre": None, "reg": None, "post": None},
}


def main(body_file):
    text = Path(body_file).read_text(encoding="utf-8")
    m = re.search(r"\{.*\}", text, re.S)
    new = json.loads(m.group(0)) if m else {}
    cfg_path = Path(__file__).parent / "config.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    changed = []
    for section, keys in ALLOWED.items():
        for k, v in (new.get(section) or {}).items():
            if k not in keys:
                continue
            rng = keys[k]
            if rng is None:
                v = bool(v)
            else:
                v = float(v)
                if not rng[0] <= v <= rng[1]:
                    continue
                v = int(v) if v == int(v) else v
            if cfg.setdefault(section, {}).get(k) != v:
                cfg[section][k] = v
                changed.append(f"{section}.{k} = {v}")
    if changed:
        cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("; ".join(changed) or "no changes")


if __name__ == "__main__":
    main(sys.argv[1])
