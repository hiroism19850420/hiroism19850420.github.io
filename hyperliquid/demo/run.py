#!/usr/bin/env python3
"""Hyperliquid 平均ポートフォリオのデモトレード（1日1回、日本時間 17:00 に GitHub Actions で実行）

やること（1回の実行）
 1. 前回組んだポートフォリオを、いまの価格とその間のファンディングで評価する
 2. 画面（index.html）と同じ方法で上位10人を選び、平均ポートフォリオを作り直す（リバランス）
 3. 結果を state.json に追記する

- 平均の作り方：一人ひとりを1倍にそろえて（その人の建玉総額で割る）、10人で平均。各人10%ずつ。建玉がない人は現金
- 2本の成績をつける
  「1倍」：その配分をレバレッジ1倍で持つ（現金を含めて合計100%）
  「同じ大きさ」：同じ配分を10人の実質レバレッジの平均で持つ
- 手数料は売買した額 × 0.045%（テイカーの基本料率）。スリッページは入れない
- 価格は仲値（allMids）。ファンディングは1時間ごとの率の合計 × 建玉
- 銘柄は建玉の大きい順に10個まで（外した分は残した銘柄に割り振る。現金の割合は変えない）
- 最初の組み立てを含めて組み替えは最大30回。31回目の実行で最終評価して終了

使い方: python3 run.py [--dry]   （--dry は保存しない）
      python3 run.py --hourly --state PATH   （1時間ごとのデモ。2026/12/5 17:00（日本時間）から30日間）
標準ライブラリだけで動く。
"""
import json, os, sys, time, math, urllib.request, urllib.error, datetime

LB_URL = 'https://stats-data.hyperliquid.xyz/Mainnet/leaderboard'
INFO_URL = 'https://api.hyperliquid.xyz/info'
HERE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(HERE, 'state.json')
DAY = 86400000
# index.html の初期値と同じ
CFG = dict(minAV=50000, maxTurn=100, minTurn=1, noTrade=10, allPos=True, minTrades=30, deepN=20, topN=10, maxCoins=10,
           shortR=0.7, fundR=0.3, flowR=1, fee=0.00045, maxRebal=30, budget=1000, cap=10000)
KNOWN = {'0xb83de012dba672c76a7dbbbf3e459cb59d7d6e36': 'Abraxas Capital',
         '0x5b5d51203a0f9079f8aeb098a6523a13f298c060': 'Abraxas Capital'}
STABLE = {'USDC', 'USDT0', 'USDT', 'USDH', 'USDE', 'USDHL'}
UA = {'User-Agent': 'hl-demo/1.0', 'Content-Type': 'application/json'}


def num(x):
    try:
        v = float(x)
        return v if math.isfinite(v) else 0.0
    except (TypeError, ValueError):
        return 0.0


def log(*a):
    print(*a, flush=True)


# ---------- API（1分あたりの重みを守る。null や 429 は待ってやり直す） ----------
_log = []


def used():
    t = time.time()
    while _log and t - _log[0][0] > 60:
        _log.pop(0)
    return sum(w for _, w in _log)


def api(body, w=20, per=0):
    while _log and used() + w > CFG['budget']:
        time.sleep(1)
    last = None
    for k in range(5):
        ent = [time.time(), w]
        _log.append(ent)
        try:
            req = urllib.request.Request(INFO_URL, data=json.dumps(body).encode(), headers=UA)
            with urllib.request.urlopen(req, timeout=60) as r:
                d = json.loads(r.read())
        except urllib.error.HTTPError as e:
            last = e
            if e.code == 429:
                ent[1] += 100
                time.sleep(15 * (k + 1))
                continue
            if e.code >= 500:
                time.sleep(3 * (k + 1))
                continue
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last = e
            time.sleep(3 * (k + 1))
            continue
        if d is None:  # API がときどき一瞬 null を返す
            last = RuntimeError('null response')
            time.sleep(2 * (k + 1))
            continue
        if isinstance(d, dict) and d.get('type') == 'error':
            raise RuntimeError(d.get('message'))
        if per and isinstance(d, list):
            ent[1] += len(d) // per
        time.sleep(0.12 if w <= 2 else 0.35)
        return d
    raise RuntimeError(f'API failed: {body.get("type")}: {last}')


# ---------- 選び方（index.html と同じ） ----------
def load_leaderboard():
    req = urllib.request.Request(LB_URL, headers={'User-Agent': 'hl-demo/1.0'})
    with urllib.request.urlopen(req, timeout=300) as r:
        d = json.loads(r.read())
    rows = []
    for r in d.get('leaderboardRows') or []:
        if not r or not r.get('ethAddress'):
            continue
        w = {x[0]: x[1] or {} for x in r.get('windowPerformances') or [] if isinstance(x, list) and len(x) == 2}
        g = lambda k, f: num((w.get(k) or {}).get(f))
        rows.append(dict(a=str(r['ethAddress']).lower(), av=num(r.get('accountValue')),
                         wP=g('week', 'pnl'), wR=g('week', 'roi'), wV=g('week', 'vlm'),
                         mP=g('month', 'pnl'), mR=g('month', 'roi'), mV=g('month', 'vlm'),
                         aP=g('allTime', 'pnl'), aR=g('allTime', 'roi'), aV=g('allTime', 'vlm'),
                         n=r.get('displayName') or ''))
    return rows


def stage1(r):
    if r['a'] in KNOWN: return 'known'
    if r['av'] < CFG['minAV']: return 'empty'
    t = r['mV'] / r['av']
    if t > CFG['maxTurn']: return 'mm'
    if t < CFG['minTurn']: return 'oneshot'
    if r['aP'] > 0 and r['aV'] < CFG['noTrade'] * r['aP']: return 'notrade'
    if CFG['allPos'] and not (r['wR'] > 0 and r['mR'] > 0 and r['aR'] > 0): return 'neg'
    return None


def neutral(r, d):
    shortR = d['shortN'] / d['gross'] if d['gross'] > 0 else 0
    fundR = d['fundAll'] / r['aP'] if r['aP'] > 0 else 0
    av = r['av'] if r['av'] > 0 else d['eq']
    flowR = d['ext'] / av if av > 0 else 0
    A, B, C = shortR >= CFG['shortR'], fundR >= CFG['fundR'], flowR >= CFG['flowR']
    return A and (B or C)


def stage2(r, d):
    if not d or d.get('err'): return None
    if not d['capped'] and d['trades'] < CFG['minTrades']: return 'few'
    if neutral(r, d): return 'neutral'
    return None


def score(r, d):
    s1, s2 = r['wP'] / 7, (r['mP'] - r['wP']) / 23
    stab = min(s1, s2) / max(s1, s2) if s1 > 0 and s2 > 0 else 0
    ok = bool(d) and not d.get('err')
    av = r['av']
    lev = d['gross'] / av if ok else 0
    levF = (d.get('medN') or 0) / av if ok else 0
    levAdj = max(lev, levF, 1)
    r1x = r['mP'] / (av * levAdj)
    edge = r['mP'] / r['mV'] if r['mV'] > 0 else 0
    old, oldP = r['aV'] - r['mV'], r['aP'] - r['mP']
    hist = min(1, max(0, old / (3 * max(r['mV'], 1)))) * (1 if oldP > 0 else 0.3)
    allPos = r['wR'] > 0 and r['mR'] > 0 and r['aR'] > 0
    c = [stab, max(0, math.tanh(r1x / 0.25)), hist, max(0, math.tanh(r['aR'] / 2)), max(0, math.tanh(edge / 0.005))]
    v = 100 * (0.30 * c[0] + 0.25 * c[1] + 0.20 * c[2] + 0.10 * c[3] + 0.15 * c[4])
    return v * (1 if allPos else 0.5)


_dexs = None


def dexes():
    global _dexs
    if _dexs is None:
        d = api({'type': 'perpDexs'}, w=20)
        _dexs = [''] + [str(x['name']) for x in (d or []) if x and x.get('name')]
    return _dexs


def held_dexes(a, now):
    """直近2時間のファンディング記録から、建玉のあるDEXを調べる（建玉があれば毎時記録が出る）"""
    h = api({'type': 'userFunding', 'user': a, 'startTime': now - 2 * 3600 * 1000}, w=20, per=20)
    ds = {''}
    for x in h if isinstance(h, list) else []:
        c = str(((x or {}).get('delta') or {}).get('coin') or '')
        if ':' in c:
            ds.add(c.split(':')[0])
    return [d for d in dexes() if d in ds]


def fetch_state(a, dxs=None):
    pos, gross, shortN, fundAll, perp, spot = [], 0.0, 0.0, 0.0, 0.0, 0.0
    for dx in (dxs if dxs is not None else dexes()):
        body = {'type': 'clearinghouseState', 'user': a}
        if dx: body['dex'] = dx
        try:
            cs = api(body, w=2)
        except Exception:
            if not dx: raise
            continue
        perp += num((cs.get('marginSummary') or {}).get('accountValue'))
        for p in cs.get('assetPositions') or []:
            q = (p or {}).get('position')
            if not q: continue
            s = num(q.get('szi'))
            if not s: continue
            v = abs(num(q.get('positionValue')))
            gross += v
            if s < 0: shortN += v
            fundAll -= num((q.get('cumFunding') or {}).get('allTime'))  # cumFunding はマイナスが受け取り
            pos.append(dict(c=str(q.get('coin')), s=s, v=v, u=num(q.get('unrealizedPnl'))))
    try:
        sp = api({'type': 'spotClearinghouseState', 'user': a}, w=2)
        for b in sp.get('balances') or []:
            if b.get('coin') in STABLE:
                spot += num(b.get('total')) - num(b.get('hold'))
    except Exception:
        pass
    return dict(eq=perp + spot, gross=gross, shortN=shortN, fundAll=fundAll, pos=pos)


def fetch_deep(a, now):
    st = now - 30 * DAY
    d = fetch_state(a, held_dexes(a, now))
    F = api({'type': 'userFillsByTime', 'user': a, 'startTime': st, 'aggregateByTime': True}, w=20, per=20)
    F = F if isinstance(F, list) else []
    oids, ns = set(), []
    for f in F:
        oids.add(f.get('oid'))
        c = str(f.get('coin'))
        if c.startswith('@') or '/' in c or f.get('dir') in ('Buy', 'Sell'):
            continue
        s0 = num(f.get('startPosition'))
        s1 = s0 + (1 if f.get('side') == 'B' else -1) * num(f.get('sz'))
        ns.append(max(abs(s0), abs(s1)) * num(f.get('px')))
    ns.sort()
    d.update(trades=len(oids), capped=len(F) >= 2000, medN=ns[len(ns) // 2] if ns else 0)
    L = api({'type': 'userNonFundingLedgerUpdates', 'user': a, 'startTime': st}, w=20)
    ext = 0.0
    for x in L if isinstance(L, list) else []:
        dl = (x or {}).get('delta') or {}
        if dl.get('type') in ('deposit', 'withdraw'):
            ext += num(dl.get('usdc'))
    d['ext'] = ext
    return d


def pick_top(now):
    rows = [r for r in load_leaderboard() if not stage1(r)]
    log(f'stage1 pass: {len(rows)}')
    deep, n = {}, 0
    while True:
        cand = []
        for r in rows:
            d = deep.get(r['a'])
            if stage2(r, d): continue
            cand.append((score(r, d), r))
        cand.sort(key=lambda x: -x[0])
        top = cand[:CFG['deepN']]
        need = [r for _, r in top if r['a'] not in deep]
        if not need or n > CFG['deepN'] * 4:
            break
        a = need[0]['a']
        try:
            deep[a] = fetch_deep(a, now)
        except Exception as e:
            log('deep error', a, e)
            deep[a] = {'err': str(e)}
        n += 1
        log(f'checked {n}: {a} used={used()}')
    ppl = [(v, r, deep[r['a']]) for v, r in cand if r['a'] in deep and not deep[r['a']].get('err')][:CFG['topN']]
    return ppl


def portfolio(ppl):
    """各人を1倍にそろえて（建玉÷その人の建玉総額）人数で平均する。建玉がない人は現金として数える。
    建玉の大きい順に maxCoins 銘柄を残し、外した分は残した銘柄に割り振る（現金の割合は変えない）。
    戻り値: E（平均レバで持つ比率）, w（1倍の比率。|w|の合計＝1−現金）, G（Eの合計）, lev（平均レバ）"""
    N = max(len(ppl), 1)
    A, gl = {}, 0.0
    for _, r, d in ppl:
        gl += d['gross'] / r['av']
        if d['gross'] <= 0:
            continue
        for p in d['pos']:
            A[p['c']] = A.get(p['c'], 0) + (1 if p['s'] > 0 else -1) * p['v'] / d['gross'] / N
    A = {c: v for c, v in A.items() if v}
    Ga = sum(abs(v) for v in A.values())
    top = sorted(A.items(), key=lambda kv: -abs(kv[1]))[:CFG['maxCoins']]
    Gt = sum(abs(v) for _, v in top)
    k = Ga / Gt if Gt > 0 else 0
    w = {c: v * k for c, v in top}
    lev = gl / N
    E = {c: x * lev for c, x in w.items()}
    return E, w, sum(abs(x) for x in E.values()), lev


# ---------- 価格とファンディング ----------
def prices():
    P = {}
    for dx in dexes():
        body = {'type': 'allMids'}
        if dx: body['dex'] = dx
        try:
            m = api(body, w=2)
        except Exception as e:
            if not dx: raise
            log('mids error', dx, e)
            continue
        for k, v in (m or {}).items():
            if not k.startswith('@') and not k.startswith('#'):
                P[k] = num(v)
    return P


def funding_sum(coin, t0, t1):
    tot, st = 0.0, t0
    for _ in range(5):
        h = api({'type': 'fundingHistory', 'coin': coin, 'startTime': st, 'endTime': t1}, w=20, per=20)
        h = h if isinstance(h, list) else []
        for x in h:
            if t0 < x.get('time', 0) <= t1:
                tot += num(x.get('fundingRate'))
        if len(h) < 500: break
        st = h[-1]['time'] + 1
    return tot


def value(prev, now, P, notes):
    """前回の建玉を評価。戻り値は (価格の損益率, ファンディング率, 評価後の比率) を 1倍・同じ大きさ の2本ぶん"""
    out = {}
    fund = {}
    for c in set(prev['w']) | set(prev['E']):
        try:
            fund[c] = funding_sum(c, prev['t'], now)
        except Exception as e:
            fund[c] = 0.0
            notes.append(f'{c}: ファンディング取得失敗')
    for key in ('w', 'E'):
        W = prev[key]
        rp = rf = 0.0
        drift = {}
        for c, x in W.items():
            p0, p1 = prev['px'].get(c, 0), P.get(c, 0)
            rc = (p1 / p0 - 1) if p0 > 0 and p1 > 0 else 0.0
            if not (p0 > 0 and p1 > 0) and key == 'w':
                notes.append(f'{c}: 価格なし（損益0として計算）')
            rp += x * rc
            rf += -x * fund.get(c, 0.0)  # 買い（x>0）は率がプラスのとき支払う
            drift[c] = x * (1 + rc)
        out[key] = (rp, rf, drift)
    return out


def slip_cost(trades, cap):
    """板（l2Book）をたどって、成り行きで売買したときの滑り（仲値からのずれ）を見積もる。
    trades: {銘柄: 比率の変化（＋は買い）}、cap: 口座の大きさ（ドル）。戻り値: (口座に対する割合, 見積もれなかった銘柄)"""
    tot, miss = 0.0, []
    for c, dw in trades.items():
        N = abs(dw) * cap
        if N < 1:
            continue
        try:
            lv = (api({'type': 'l2Book', 'coin': c}, w=2) or {}).get('levels') or [[], []]
            bids, asks = lv[0], lv[1]
            mid = (num(bids[0]['px']) + num(asks[0]['px'])) / 2
        except Exception:
            miss.append(c)
            continue
        rem, cost, gap = N, 0.0, 0.0
        for L in (asks if dw > 0 else bids):
            px = num(L['px'])
            if px <= 0: continue
            take = min(rem, num(L['sz']) * px)
            gap = abs(px - mid) / px
            cost += take * gap
            rem -= take
            if rem <= 1e-9: break
        cost += rem * gap  # 板が足りないときは、見えている一番遠い値段で残りを売買したとする
        tot += cost
    return tot / cap, miss


def turnover(old, new, nav_ratio):
    """比率の変化の合計（old は評価後の比率を、評価後の資産で割り直したもの）"""
    o = {c: v / nav_ratio for c, v in old.items()} if nav_ratio > 0 else {}
    return sum(abs(new.get(c, 0) - o.get(c, 0)) for c in set(o) | set(new))


# ---------- 実行 ----------
HOURLY_START = int(datetime.datetime(2026, 12, 5, 8, 0, tzinfo=datetime.timezone.utc).timestamp() * 1000)  # 日本時間 12/5 17:00
HOURLY_DAYS = 30


def argval(name, default=None):
    if name in sys.argv:
        i = sys.argv.index(name)
        if i + 1 < len(sys.argv):
            return sys.argv[i + 1]
    return default


def main():
    dry = '--dry' in sys.argv
    force = '--force' in sys.argv
    hourly = '--hourly' in sys.argv  # 1時間ごとのデモ（毎日のデモとは別のファイル）
    path = argval('--state', STATE)
    st = {'cfg': CFG, 'runs': [], 'done': False}
    if os.path.exists(path):
        with open(path, encoding='utf-8') as f:
            st = json.load(f)
    if st.get('done'):
        log('終了済み。何もしません。'); return
    runs = st['runs']
    now = int(time.time() * 1000)
    if hourly:
        if now < HOURLY_START - 5 * 60 * 1000 and not force:
            log('開始前なので実行しません。'); return
        if runs and now - runs[-1]['t'] < 40 * 60 * 1000 and not force:
            log('前回から40分たっていないので実行しません。'); return
        last = bool(runs) and now >= runs[0]['t'] + HOURLY_DAYS * DAY - 30 * 60 * 1000  # 30日たったら評価して終了
    else:
        if runs and now - runs[-1]['t'] < 20 * 3600 * 1000 and not force:
            log('前回から20時間たっていないので実行しません。'); return
        rebal_done = sum(1 for r in runs if r.get('w'))
        last = rebal_done >= CFG['maxRebal']  # 30回組み替えたら、今回は評価して終了
    notes = []
    P = prices()
    rec = {'n': len(runs), 't': now}
    nav1 = navE = 1.0
    old_w, old_E = {}, {}
    if runs:
        prev = runs[-1]
        nav1, navE = prev['nav1'], prev['navE']
        if prev.get('w'):
            v = value(prev, now, P, notes)
            rp1, rf1, old_w = v['w']
            rpE, rfE, old_E = v['E']
            g1, gE = 1 + rp1 + rf1, 1 + rpE + rfE
            rec.update(p1=rp1, f1=rf1, pE=rpE, fE=rfE)
            nav1 *= g1
            if navE > 0:
                navE = max(0.0, navE * gE)
                if navE == 0: notes.append('同じ大きさ：口座がなくなりました（清算）')
            old_w = {c: x for c, x in old_w.items()}
            old_E = {c: x for c, x in old_E.items()}
            rec['g1'], rec['gE'] = g1, gE
    if last:
        new_w, new_E, G, lev, ppl = {}, {}, 0, 0, []
        notes.append('30日たったので、評価して終了しました' if hourly else '30回の組み替えが終わったので、評価して終了しました')
    else:
        ppl = pick_top(now)
        new_E, new_w, G, lev = portfolio(ppl)
        if not ppl: notes.append('条件に合う人がいませんでした（ノーポジション）')
    # 手数料（売買した額 × 料率）
    t1 = turnover(old_w, new_w, rec.get('g1', 1))
    tE = turnover(old_E, new_E, rec.get('gE', 1))
    fee1 = t1 * CFG['fee']
    feeE = tE * CFG['fee'] if navE > 0 else 0
    # 滑り（$10,000 の口座で成り行き売買したとして板から見積もる。12/6 から計算）
    g1r = rec.get('g1', 1)
    trades = {c: new_w.get(c, 0) - (old_w.get(c, 0) / g1r if g1r > 0 else 0) for c in set(new_w) | set(old_w)}
    nav1s = (runs[-1].get('nav1s', runs[-1]['nav1']) * g1r) if runs else 1.0
    try:
        slip1, miss = slip_cost(trades, CFG['cap'] * nav1s)
        if miss: notes.append('滑りを見積もれない銘柄：' + ','.join(miss))
    except Exception as e:
        slip1 = 0.0
        notes.append('滑りの見積もり失敗')
    nav1s *= (1 - fee1 - slip1)
    nav1 *= (1 - fee1)
    navE *= (1 - feeE)
    if navE <= 0: new_E = {}
    rec.update(nav1=nav1, navE=navE, fee1=fee1, feeE=feeE, slip1=slip1, nav1s=nav1s, G=G, lev=lev,
               w={c: round(x, 6) for c, x in sorted(new_w.items(), key=lambda kv: -abs(kv[1]))},
               E={c: round(x, 6) for c, x in new_E.items()},
               px={c: P[c] for c in new_w if c in P},
               ppl=[dict(a=r['a'], n=r['n'], sc=round(v, 1), av=round(r['av']), lev=round(d['gross'] / r['av'], 2)) for v, r, d in ppl],
               notes=notes)
    if not rec['w']: rec['w'] = {}
    runs.append(rec)
    if hourly:  # 回数が多いので、古い記録からは評価に使わない細かいデータを消して小さく保つ
        for r in runs[:-1]:
            for k in ('ppl', 'px', 'E'):
                r.pop(k, None)
        st['mode'] = 'hourly'
    st['runs'] = runs
    st['cfg'] = CFG
    st['done'] = last
    st['updated'] = now
    log(json.dumps({k: rec[k] for k in ('n', 'nav1', 'navE', 'G', 'lev', 'fee1', 'slip1', 'notes')}, ensure_ascii=False))
    log('top weights:', list(rec['w'].items())[:8])
    if dry:
        log('--dry: 保存しません'); return
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(st, f, ensure_ascii=False, separators=(',', ':'))
    log('saved', path)


if __name__ == '__main__':
    main()
