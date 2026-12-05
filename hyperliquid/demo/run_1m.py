#!/usr/bin/env python3
"""Hyperliquid 平均ポートフォリオのデモトレード（1分ごとにリバランス）

- 選ぶ人：1時間ごとのデモ（state_1h.json）がいま選んでいる10人と同じ人を使う（比べやすくするため）
  10分ごとに読み直す。読めないときは run.py と同じ方法で自分で選ぶ
- 毎分：10人の建玉と価格を取り直して平均ポートフォリオを作り、組み替える
  手数料は売買した額 × 0.045%（テイカー）。ファンディングは毎時0分をまたいだときに入れる
- 記録：10分ごとに1行（runs）。最新の中身は最後の行に入れる。30日たったら終了
- 1回の実行は最大 --minutes 分（GitHub Actions の1回の上限が6時間のため）。続きは次の実行が引き継ぐ

使い方: python3 run_1m.py --state PATH [--minutes 330] [--people URL|PATH] [--on-save CMD] [--on-hour CMD] [--dry]
標準ライブラリだけで動く。
"""
import json, os, sys, time, urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import run as R  # noqa: E402

MIN = 60000
DAYS = 30
SNAP = 10  # 何分ごとに記録するか


def now_ms():
    return int(time.time() * 1000)


def get_people(url):
    """1時間ごとのデモが最後に選んだ人のアドレス"""
    try:
        if url.startswith('http'):
            req = urllib.request.Request(url + '?t=' + str(now_ms()), headers={'User-Agent': 'hl-demo/1.0'})
            with urllib.request.urlopen(req, timeout=30) as r:
                s = json.loads(r.read())
        else:
            with open(url, encoding='utf-8') as f:
                s = json.load(f)
        for run in reversed(s.get('runs') or []):
            if run.get('ppl'):
                return [p['a'] for p in run['ppl']], run['ppl']
    except Exception as e:
        R.log('people error', e)
    return None, None


def save(st, path, dry):
    if dry:
        return
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(st, f, ensure_ascii=False, separators=(',', ':'))
    os.replace(tmp, path)
    hook = R.argval('--on-save')
    if hook:
        os.system(hook)  # 例：GitHub に保存するスクリプト


def main():
    dry = '--dry' in sys.argv
    path = R.argval('--state')
    minutes = int(R.argval('--minutes', '330'))
    purl = R.argval('--people', 'https://raw.githubusercontent.com/hiroism19850420/hiroism19850420.github.io/hl-demo-data/state_1h.json')
    st = {'mode': 'minute', 'cfg': R.CFG, 'runs': [], 'done': False}
    if path and os.path.exists(path):
        with open(path, encoding='utf-8') as f:
            st = json.load(f)
    if st.get('done'):
        R.log('終了済み。何もしません。'); return
    cur = st.get('cur')  # 前回の中身 {t, nav1, navE, w, E, px, acc}
    ppl_info, addrs, pplT = None, None, 0
    held, heldT = {}, {}
    last_d = {}
    t_end = time.time() + minutes * 60
    while time.time() < t_end:
        # 次の分の 0秒まで待つ（初回はすぐ）
        if cur:
            nxt = (cur['t'] // MIN + 1) * MIN
            w = (nxt - now_ms()) / 1000
            if w > 0: time.sleep(w)
        now = now_ms()
        start = st.get('start') or now
        hook = R.argval('--on-hour')
        if hook and cur:
            # 毎時0分をまたいだら h0、毎時7分をまたいだら h7 を渡す（例：7分に1時間ごと、17時に毎日のデモを GitHub で起動する）
            tags = [f'h{m}' for m in (0, 7) if (now - m * MIN) // 3600000 != (cur['t'] - m * MIN) // 3600000]
            if tags:
                os.system(hook + ' ' + ' '.join(tags))
        last = bool(cur) and now >= start + DAYS * R.DAY
        notes = []
        # 選ぶ人（10分ごとに読み直す）
        if not last and (addrs is None or now - pplT >= SNAP * MIN):
            a2, info = get_people(purl)
            if a2:
                addrs, ppl_info = a2, info
            elif addrs is None:
                ppl = R.pick_top(now)
                addrs = [r['a'] for _, r, _ in ppl]
                ppl_info = [dict(a=r['a'], n=r['n'], sc=round(v, 1), av=round(r['av']), lev=round(d['gross'] / r['av'], 2)) for v, r, d in ppl]
            pplT = now
        try:
            P = R.prices()
        except Exception as e:
            R.log('prices error', e); time.sleep(5); continue
        # 10人の建玉
        ppl = []
        if not last:
            for a in addrs:
                try:
                    if a not in held or now - heldT.get(a, 0) >= 60 * MIN:
                        held[a], heldT[a] = R.held_dexes(a, now), now
                    d = R.fetch_state(a, held[a])
                    last_d[a] = d
                except Exception as e:
                    d = last_d.get(a)
                    notes.append(f'{a[:6]}: 取得失敗（前の分を使用）')
                    if d is None: continue
                if d['eq'] > 0:
                    ppl.append((0, {'a': a, 'av': d['eq']}, d))
        # 前の分の中身を評価
        nav1 = navE = 1.0
        old_w, old_E, g1, gE, rf1 = {}, {}, 1.0, 1.0, 0.0
        acc = {'fee1': 0.0, 'f1': 0.0, 'n': 0}
        if cur:
            nav1, navE, acc = cur['nav1'], cur['navE'], cur['acc']
            fund = {}
            crossed = now // 3600000 != cur['t'] // 3600000 or cur['t'] % 3600000 < 2 * MIN
            for c in set(cur['w']) | set(cur['E']):
                fund[c] = 0.0
                if crossed:
                    try:
                        fund[c] = R.funding_sum(c, cur['t'], now)
                    except Exception:
                        notes.append(f'{c}: ファンディング取得失敗')
            res = {}
            for key in ('w', 'E'):
                rp = rf = 0.0
                drift = {}
                for c, x in cur[key].items():
                    p0, p1 = cur['px'].get(c, 0), P.get(c, 0)
                    rc = (p1 / p0 - 1) if p0 > 0 and p1 > 0 else 0.0
                    rp += x * rc
                    rf += -x * fund.get(c, 0.0)
                    drift[c] = x * (1 + rc)
                res[key] = (rp, rf, drift)
            rp1, rf1, old_w = res['w']
            rpE, rfE, old_E = res['E']
            g1, gE = 1 + rp1 + rf1, 1 + rpE + rfE
            nav1 *= g1
            if navE > 0:
                navE = max(0.0, navE * gE)
                if navE == 0: notes.append('同じ大きさ：口座がなくなりました（清算）')
        if last:
            new_E, new_w, G, lev = {}, {}, 0, 0
            notes.append('30日たったので、評価して終了しました')
        else:
            new_E, new_w, G, lev = R.portfolio(ppl)
        t1 = R.turnover(old_w, new_w, g1)
        tE = R.turnover(old_E, new_E, gE)
        fee1 = t1 * R.CFG['fee']
        feeE = tE * R.CFG['fee'] if navE > 0 else 0
        nav1 *= (1 - fee1)
        navE *= (1 - feeE)
        if navE <= 0: new_E = {}
        acc = {'fee1': acc['fee1'] + fee1, 'f1': acc['f1'] + rf1, 'n': acc['n'] + 1}
        st['reb'] = st.get('reb', 0) + 1
        st['fee'] = st.get('fee', 0) + fee1
        st['feeE'] = st.get('feeE', 0) + feeE
        st['fund'] = st.get('fund', 0) + rf1
        st.setdefault('start', now)
        cur = dict(t=now, nav1=nav1, navE=navE, w=new_w, E=new_E, px={c: P[c] for c in set(new_w) | set(new_E) if c in P}, acc=acc, G=G, lev=lev)
        st['cur'] = cur
        st.setdefault('notes', [])
        st['notes'] = (st['notes'] + [[now, n] for n in notes])[-30:]
        R.log(f'{time.strftime("%H:%M:%S")} nav1={nav1:.5f} navE={navE:.5f} fee1={fee1:.6f} coins={len(new_w)} used={R.used()}')
        # 10分ごと（と最初・最後）に1行記録して保存
        runs = st['runs']
        if not runs or last or now // (SNAP * MIN) != runs[-1]['t'] // (SNAP * MIN):
            for r in runs:
                for k in ('w', 'E', 'ppl', 'G'):
                    r.pop(k, None)
            runs.append(dict(t=now, nav1=nav1, navE=navE, fee1=acc['fee1'], f1=acc['f1'], k=acc['n'], nc=len(new_w),
                             w={c: round(x, 6) for c, x in sorted(new_w.items(), key=lambda kv: -abs(kv[1]))},
                             E={c: round(x, 6) for c, x in new_E.items()}, G=G, ppl=ppl_info or [],
                             notes=sorted(set(notes))[:5]))
            cur['acc'] = {'fee1': 0.0, 'f1': 0.0, 'n': 0}
            st['done'] = last
            st['updated'] = now
            save(st, path, dry)
            if last: break
    st['cur'] = cur
    save(st, path, dry)
    R.log('end', len(st['runs']), 'snapshots')


if __name__ == '__main__':
    main()
