#!/usr/bin/env python3
"""Hyperliquid 平均ポートフォリオのデモトレード（1分ごとに動かす）

毎分、同じデータ（価格・10人の建玉）から、いくつかのやり方を同時に記録する。
  m 1分ごと      ：毎分、平均ポートフォリオに組み替える
  t ずれたら     ：毎分チェックし、どれかの銘柄の比率が2%以上ずれたときだけ組み替える
  b 買って放置   ：最初に平均ポートフォリオを買い、あとは組み替えない
  s BTC・ETHショート：BTC と ETH を半分ずつショートして放置（「暗号資産が下がった」だけで説明できるかを見る）
さらに10分ごとに、毎日・1時間ごとのデモがいま持っている中身を、いまの価格で評価する（mtm。公平に比べるため）。

- 選ぶ人：1時間ごとのデモ（state_1h.json）がいま選んでいる10人と同じ人を使う。10分ごとに読み直す
- 手数料は売買した額 × 0.045%（テイカー）。ファンディングは毎時0分をまたいだときに入れる
- 滑り：$10,000 の口座で成り行き売買したとして、板（l2Book）から見積もる（nav1s に入れる）
- 記録：10分ごとに1行（runs）。2日より前は1時間に1行に間引く。30日たったら終了
- 1回の実行は最大 --minutes 分（GitHub Actions の1回の上限が6時間のため）。続きは次の実行が引き継ぐ

使い方: python3 run_1m.py --state PATH [--minutes 330] [--people URL|PATH] [--daily URL|PATH]
                         [--on-save CMD] [--on-hour CMD] [--dry]
標準ライブラリだけで動く。
"""
import json, os, sys, time, urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import run as R  # noqa: E402

MIN = 60000
HOUR = 3600000
DAYS = 30
SNAP = 10        # 何分ごとに記録するか
KEEP = 2 * R.DAY  # これより古い記録は1時間に1行に間引く
THR = 0.02       # 「ずれたら」：比率のずれがこれを超えたら組み替える
RAW = 'https://raw.githubusercontent.com/hiroism19850420/hiroism19850420.github.io/'
KINDS = ('t', 'b', 's')  # m（1分ごと）は st の一番上に入れる（前からの形のまま）


def now_ms():
    return int(time.time() * 1000)


def get_json(url):
    try:
        if url.startswith('http'):
            req = urllib.request.Request(url + '?t=' + str(now_ms()), headers={'User-Agent': 'hl-demo/1.0'})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read())
        with open(url, encoding='utf-8') as f:
            return json.load(f)
    except Exception as e:
        R.log('read error', url, e)
        return None


def people_of(s):
    for run in reversed((s or {}).get('runs') or []):
        if run.get('ppl'):
            return [p['a'] for p in run['ppl']], run['ppl']
    return None, None


def mtm_of(s, P):
    """毎日・1時間ごとのデモの最後の中身を、いまの価格で評価する（ファンディングは入れない）"""
    runs = (s or {}).get('runs') or []
    if not runs or not runs[-1].get('px'):
        return None
    L = runs[-1]
    out = []
    for key, nav in (('w', L['nav1']), ('E', L['navE'])):
        rp = 0.0
        for c, x in (L.get(key) or {}).items():
            p0, p1 = L['px'].get(c, 0), P.get(c, 0)
            if p0 > 0 and p1 > 0:
                rp += x * (p1 / p0 - 1)
        out.append(nav * (1 + rp))
    return out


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


def thin(rows):
    """2日より前の行は、1時間に1行だけ残す（最初の行は残す）"""
    if not rows: return rows
    lim = rows[-1][0] if isinstance(rows[-1], list) else rows[-1]['t']
    out, seen = [], set()
    for i, r in enumerate(rows):
        t = r[0] if isinstance(r, list) else r['t']
        if i and t < lim - KEEP:
            h = t // HOUR
            if h in seen: continue
            seen.add(h)
        out.append(r)
    return out


class Fund:
    """同じ分の中で、ファンディングを銘柄ごとに1回だけ取る"""
    def __init__(self, now, notes):
        self.now, self.notes, self.c = now, notes, {}

    def get(self, c, t0):
        crossed = self.now // HOUR != t0 // HOUR or t0 % HOUR < 2 * MIN
        if not crossed: return 0.0
        k = (c, t0)
        if k not in self.c:
            try:
                self.c[k] = R.funding_sum(c, t0, self.now)
            except Exception:
                self.c[k] = 0.0
                self.notes.append(f'{c}: ファンディング取得失敗')
        return self.c[k]


def step(o, kind, P, tgt, now, last, fund, notes):
    """1つのやり方を1分ぶん進める。o はそのやり方の記録（runs, cur, reb, fee, ...）"""
    cur = o.get('cur')
    nav1 = navE = nav1s = 1.0
    on_w, on_E, g1, gE, rf1 = {}, {}, 1.0, 1.0, 0.0
    acc = {'fee1': 0.0, 'f1': 0.0, 'n': 0, 's1': 0.0}
    if cur:
        nav1, navE, nav1s = cur['nav1'], cur['navE'], cur.get('nav1s', cur['nav1'])
        acc = dict(acc, **cur.get('acc', {}))
        res = {}
        for key in ('w', 'E'):
            rp = rf = 0.0
            drift = {}
            for c, x in cur[key].items():
                p0, p1 = cur['px'].get(c, 0), P.get(c, 0)
                rc = (p1 / p0 - 1) if p0 > 0 and p1 > 0 else 0.0
                rp += x * rc
                rf += -x * fund.get(c, cur['t'])
                drift[c] = x * (1 + rc)
            res[key] = (rp, rf, drift)
        rp1, rf1, d1 = res['w']
        rpE, rfE, dE = res['E']
        g1, gE = 1 + rp1 + rf1, 1 + rpE + rfE
        on_w = {c: v / g1 for c, v in d1.items()} if g1 > 0 else {}
        on_E = {c: v / gE for c, v in dE.items()} if gE > 0 else {}
        nav1 *= g1
        nav1s *= g1
        if navE > 0:
            navE = max(0.0, navE * gE)
            if navE == 0: notes.append('同じ大きさ：口座がなくなりました（清算）')
    new_w, new_E, G, lev = tgt
    if last:
        new_w, new_E = {}, {}
    elif kind == 's':
        if cur: new_w, new_E = on_w, on_E
        else: new_w = new_E = {'BTC': -0.5, 'ETH': -0.5}
        G, lev = sum(abs(x) for x in new_E.values()), 1
    elif kind == 'b' and cur:
        new_w, new_E = on_w, on_E
        G = sum(abs(x) for x in new_E.values())
    elif kind == 't' and cur:
        dev = max([abs(new_w.get(c, 0) - on_w.get(c, 0)) for c in set(new_w) | set(on_w)] or [0])
        if dev <= THR:
            new_w, new_E = on_w, on_E
            G = sum(abs(x) for x in new_E.values())
    t1 = R.turnover(on_w, new_w, 1)
    tE = R.turnover(on_E, new_E, 1)
    fee1 = t1 * R.CFG['fee']
    feeE = tE * R.CFG['fee'] if navE > 0 else 0
    s1 = 0.0
    if t1 > 1e-9:
        try:
            s1, miss = R.slip_cost({c: new_w.get(c, 0) - on_w.get(c, 0) for c in set(new_w) | set(on_w)}, R.CFG['cap'] * nav1s)
            if miss: notes.append('滑りを見積もれない銘柄：' + ','.join(miss))
        except Exception:
            notes.append('滑りの見積もり失敗')
    nav1 *= (1 - fee1)
    nav1s *= (1 - fee1 - s1)
    navE *= (1 - feeE)
    if navE <= 0: new_E = {}
    reb = 1 if t1 > 1e-9 else 0
    acc = {'fee1': acc['fee1'] + fee1, 'f1': acc['f1'] + rf1, 'n': acc['n'] + reb, 's1': acc['s1'] + s1}
    o['reb'] = o.get('reb', 0) + reb
    o['fee'] = o.get('fee', 0) + fee1
    o['feeE'] = o.get('feeE', 0) + feeE
    o['fund'] = o.get('fund', 0) + rf1
    o['slip'] = o.get('slip', 0) + s1
    o.setdefault('start', now)
    o['cur'] = dict(t=now, nav1=nav1, navE=navE, nav1s=nav1s, w=new_w, E=new_E,
                    px={c: P[c] for c in set(new_w) | set(new_E) if c in P}, acc=acc, G=G, lev=lev)
    return o


def snapshot(o, ppl_info, notes, now, last):
    cur, acc = o['cur'], o['cur']['acc']
    runs = o.setdefault('runs', [])
    for r in runs:
        for k in ('w', 'E', 'ppl', 'G'):
            r.pop(k, None)
    runs.append(dict(t=now, nav1=cur['nav1'], navE=cur['navE'], nav1s=cur['nav1s'], fee1=acc['fee1'], f1=acc['f1'], s1=acc['s1'],
                     k=acc['n'], nc=len(cur['w']),
                     w={c: round(x, 6) for c, x in sorted(cur['w'].items(), key=lambda kv: -abs(kv[1]))},
                     E={c: round(x, 6) for c, x in cur['E'].items()}, G=cur['G'], ppl=ppl_info or [],
                     notes=sorted(set(notes))[:5]))
    o['runs'] = thin(runs)
    cur['acc'] = {'fee1': 0.0, 'f1': 0.0, 'n': 0, 's1': 0.0}
    o['done'] = last
    o['updated'] = now


def main():
    dry = '--dry' in sys.argv
    path = R.argval('--state')
    minutes = int(R.argval('--minutes', '330'))
    purl = R.argval('--people', RAW + 'hl-demo-data/state_1h.json')
    durl = R.argval('--daily', RAW + 'main/hyperliquid/demo/state.json')
    st = {'mode': 'minute', 'cfg': R.CFG, 'runs': [], 'done': False}
    if path and os.path.exists(path):
        with open(path, encoding='utf-8') as f:
            st = json.load(f)
    if st.get('done'):
        R.log('終了済み。何もしません。'); return
    st['cfg'] = R.CFG
    X = st.setdefault('x', {})
    for k in KINDS:
        X.setdefault(k, {'runs': [], 'done': False})
    M = st.setdefault('mtm', {'d': [], 'h': []})
    ppl_info, addrs, pplT, hs = None, None, 0, None
    held, heldT = {}, {}
    last_d = {}
    t_end = time.time() + minutes * 60
    while time.time() < t_end:
        cur = st.get('cur')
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
            tags = [f'h{m}' for m in (0, 7) if (now - m * MIN) // HOUR != (cur['t'] - m * MIN) // HOUR]
            if tags:
                os.system(hook + ' ' + ' '.join(tags))
        last = bool(cur) and now >= start + DAYS * R.DAY
        notes = []
        # 選ぶ人（10分ごとに読み直す）
        if not last and (addrs is None or now - pplT >= SNAP * MIN):
            hs = get_json(purl)
            a2, info = people_of(hs)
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
                except Exception:
                    d = last_d.get(a)
                    notes.append(f'{a[:6]}: 取得失敗（前の分を使用）')
                    if d is None: continue
                if d['eq'] > 0:
                    ppl.append((0, {'a': a, 'av': d['eq']}, d))
        tgt = R.portfolio(ppl) if not last else ({}, {}, 0, 0)
        tgt = (tgt[1], tgt[0], tgt[2], tgt[3])  # (w, E, G, lev)
        fund = Fund(now, notes)
        step(st, 'm', P, tgt, now, last, fund, notes)
        for k in KINDS:
            step(X[k], k, P, tgt, now, last, fund, notes)
        if last: notes.append('30日たったので、評価して終了しました')
        st.setdefault('notes', [])
        st['notes'] = (st['notes'] + [[now, n] for n in notes])[-30:]
        c = st['cur']
        R.log(f'{time.strftime("%H:%M:%S")} m={c["nav1"]:.5f}/{c["nav1s"]:.5f} ' +
              ' '.join(f'{k}={X[k]["cur"]["nav1"]:.5f}' for k in KINDS) + f' used={R.used()}')
        # 10分ごと（と最初・最後）に1行記録して保存
        runs = st['runs']
        snap = not runs or last or now // (SNAP * MIN) != runs[-1]['t'] // (SNAP * MIN)
        new = [k for k in KINDS if not X[k]['runs']]
        if snap or new:
            if snap: snapshot(st, ppl_info, notes, now, last)
            for k in KINDS:
                if snap or k in new: snapshot(X[k], ppl_info if k in ('t', 'b') else [], [], now, last)
            # 毎日・1時間ごとのデモを、いまの価格で評価
            for k, s in (('d', get_json(durl)), ('h', hs)):
                v = mtm_of(s, P)
                if v:
                    M[k] = thin(M.get(k, []) + [[now, round(v[0], 6), round(v[1], 6)]])
            save(st, path, dry)
            if last: break
    save(st, path, dry)
    R.log('end', len(st['runs']), 'snapshots')


if __name__ == '__main__':
    main()
