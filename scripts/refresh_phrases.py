#!/usr/bin/env python3
"""작업 카드 문구 교체: 종류마다 기존 문구의 무작위 40%를 지우고 새 문구로 채운다.

usage: refresh_phrases.py NEW.json [--ratio 0.4] [--dry]
NEW.json = {"종류": ["새 문구…", ...], ...}  (종류마다 교체 개수 이상, 문구는 모두 '…'로 끝남)
- 갱신 전에 phrases.json을 phrases.bak-YYYYMMDD.json으로 백업(최근 4개만 보관)
- 종류별 검증을 통과하지 못하면 그 종류는 건드리지 않고 사유를 출력한다
- 서비스 재시작은 필요 없다(work_card.py가 파일 변경을 읽어 간다)
"""
import json, os, random, sys, time, glob

DIR = os.getcwd()
FILE = os.path.join(DIR, "phrases.json")
MAXLEN = 45


def ok_phrase(t):
    return isinstance(t, str) and t.strip().endswith("…") and 8 <= len(t.strip()) <= MAXLEN and "\n" not in t


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    ratio = 0.4
    if "--ratio" in sys.argv:
        ratio = float(sys.argv[sys.argv.index("--ratio") + 1]); args = [a for a in args if a != str(ratio)]
    dry = "--dry" in sys.argv
    new = json.load(open(args[0], encoding="utf-8"))
    cur = json.load(open(FILE, encoding="utf-8"))
    ph = cur["phrases"]
    report = []
    out = {}
    for cat, olds in ph.items():
        n = round(len(olds) * ratio)
        cands = [t.strip() for t in new.get(cat, []) if ok_phrase(t)]
        cands = [t for t in dict.fromkeys(cands) if t not in olds]
        if len(cands) < n:
            out[cat] = olds
            report.append(f"{cat}: skipped (new usable {len(cands)} < needed {n})")
            continue
        drop = set(random.sample(range(len(olds)), n))
        keep = [t for i, t in enumerate(olds) if i not in drop]
        add = random.sample(cands, n)
        merged = keep + add
        random.shuffle(merged)
        out[cat] = merged
        report.append(f"{cat}: replaced {n}/{len(olds)}")
    changed = sum(1 for r in report if "replaced" in r)
    print("\n".join(report)); print(f"categories changed: {changed}/{len(ph)}")
    if dry or changed == 0:
        print("dry/no change: file untouched"); return
    bak = os.path.join(DIR, f"phrases.bak-{time.strftime('%Y%m%d-%H%M%S')}.json")
    os.replace(FILE, bak)
    tmp = FILE + ".tmp"
    json.dump({"updated": time.strftime("%Y-%m-%d"), "phrases": out}, open(tmp, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    os.replace(tmp, FILE)
    for old in sorted(glob.glob(os.path.join(DIR, "phrases.bak-*.json")))[:-4]:
        os.remove(old)
    print("written:", FILE)


if __name__ == "__main__":
    main()
