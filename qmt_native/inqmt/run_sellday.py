# coding: utf-8
"""卖出日演练（2026-12-23）：打包好的策略文件在虚拟时钟下走完一个卖出日，再走下一个交易日的开盘。

原来的整日演练（run_vday.py）10-15买入、当天收盘就结束，到期卖出这条链路在完整回归里从没走过。
这里不买股票，开盘前直接装好隔夜持仓，虚拟时钟、文件守卫、模拟行情和主循环都用 run_vday.py 的。

用法（同一个输出目录先后跑两段，第二段打印总的 RESULT）：
    python run_sellday.py 策略文件 输出目录 1     10-16（周五）09:05～15:13
    python run_sellday.py 策略文件 输出目录 2     10-19（周一）09:05～10:00，接着第一段停止时存下的状态重启

第一段的持仓：
    正常     到期，竞价+补仓两条记录，14:55卖完
    混仓     到期，但券商里同一只票另有手动买的股数，分不清哪些是策略的：一股不卖，推送让人处理
    止盈     到期，10:31摸到涨停，涨停价-0.01的止盈单成交，14:55不再卖
    跌停     到期，午后封死跌停，两只，卖不出去，持仓留着
    部分成交 到期，14:55只成交一部分，看门狗把剩下的在收盘竞价卖完
    未到期   10-20才到期，盘中也摸到涨停，不能卖
    手动     本地没有记录，不能卖
第二段：两只跌停的都已过期，一只开盘不再跌停，要马上卖掉；另一只仍封死跌停，不能重复叠单。

真实券商挂着的卖单会占用可卖股数；模拟券商原来不占用，这里补上，超过可卖股数的卖单一出现就算失败。
"""
import datetime as dt
import json
import os
import pickle
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import run_vday  # noqa: E402

DAY1, DAY2 = '20261016', '20261019'
SPEED = 60.0
# 开盘和收盘几分钟里要撤单、等成交、再下单，每步真实要一两秒；一直60倍速的话撤一张单就过去一分钟，会错过后面的时间点
SLOW = [('091930', '093130', 15.0), ('144430', '144630', 10.0), ('145430', '150130', 6.0)]
NORMAL, MIXED, TAKEPROFIT, SEALED, SEALED2, PARTIAL, NOTDUE, MANUAL = (
    '600050.SH', '601988.SH', '000725.SZ', '600795.SH', '601288.SH', '000100.SZ', '600010.SH', '600016.SH')
# 代码 → [(时刻, 昨收的倍数 或 'U'涨停 / 'D'跌停)]，两点之间直线走
PATHS = {
    DAY1: {
        NORMAL: [('0915', 1.01), ('1455', 1.02), ('1500', 1.02)],
        MIXED: [('0915', 1.0), ('1500', 1.01)],
        TAKEPROFIT: [('0915', 1.03), ('1030', 1.06), ('1031', 'U'), ('1040', 'U'), ('1041', 1.06), ('1500', 1.04)],
        SEALED: [('0915', 0.96), ('1300', 0.95), ('1301', 'D'), ('1500', 'D')],
        SEALED2: [('0915', 0.94), ('1330', 0.95), ('1331', 'D'), ('1500', 'D')],
        PARTIAL: [('0915', 1.0), ('1500', 1.0)],
        NOTDUE: [('0915', 1.02), ('1030', 1.06), ('1031', 'U'), ('1040', 'U'), ('1041', 1.05), ('1500', 1.03)],
        MANUAL: [('0915', 1.0), ('1500', 1.0)],
    },
    DAY2: {
        SEALED: [('0915', 0.97), ('1500', 0.98)],
        SEALED2: [('0915', 'D'), ('1500', 'D')],
        NOTDUE: [('0915', 1.0), ('1500', 1.0)],
        NORMAL: [('0915', 1.0), ('1500', 1.0)],
        MIXED: [('0915', 1.0), ('1500', 1.0)],
        MANUAL: [('0915', 1.0), ('1500', 1.0)],
    },
}
# 本地持仓：代码、名称、策略、股数（多条=竞价一条、补仓一条）、成本、计划卖出日
LOCAL = [
    (NORMAL, u'中国联通', 'A', (2600, 400), 4.35, DAY1),
    (MIXED, u'中国银行', 'C', (2000,), 6.98, DAY1),
    (TAKEPROFIT, u'京东方Ａ', 'C', (2500,), 5.02, DAY1),
    (SEALED, u'国电电力', 'L', (4000,), 5.60, DAY1),
    (SEALED2, u'农业银行', 'M', (1500,), 7.60, DAY1),
    (PARTIAL, u'TCL科技', 'A', (5200,), 4.40, DAY1),
    (NOTDUE, u'包钢股份', 'C', (6000,), 2.05, '20261020'),
]
EXTRA_MANUAL = {MIXED: 700, MANUAL: 1000}    # 券商里有、本地没有记录的手动持仓
PARTIAL_FILL = 2000                          # 14:55～14:57 连续竞价里这只票一共只能成交这么多
AUCTION_FILL_AT = '145950'                   # 收盘竞价在15:00撮合；撮合窗口只到15:00:00，提前10秒放行
SHARES = dict((code, sum(parts)) for code, _n, _leg, parts, _c, _d in LOCAL)


def speed_at(hhmmss):
    for start, end, speed in SLOW:
        if start <= hhmmss < end:
            return speed
    return SPEED


def seconds(hhmmss):
    return int(hhmmss[:2]) * 3600 + int(hhmmss[2:4]) * 60 + int(hhmmss[4:6] or 0)


def limits(pre, pct=0.1):
    return round(pre * (1 + pct) + 1e-9, 2), round(pre * (1 - pct) + 1e-9, 2)


def price_at(points, pre, hhmmss, pct=0.1):
    upper, lower = limits(pre, pct)

    def value(v):
        return upper if v == 'U' else lower if v == 'D' else round(pre * v, 2)
    now = seconds(hhmmss)
    marks = [(seconds(t + '00'), value(v)) for t, v in points]
    if now <= marks[0][0]:
        return marks[0][1]
    for (t0, p0), (t1, p1) in zip(marks, marks[1:]):
        if now <= t1:
            return round(p0 + (p1 - p0) * (now - t0) / float(t1 - t0), 2)
    return marks[-1][1]


class SellDayMarket(run_vday.VMarket):
    """指定股票按 PATHS 走，五档齐全；封死跌停时没有买盘。其余股票照 run_vday 的行情。"""

    def pre_close(self, code, day):
        if day == DAY2:   # 前一天是演练自己的走势，昨收要用那天演练的收盘价
            return price_at(PATHS[DAY1][code], self.pre_close(code, DAY1), '150000')
        return float(self.bar(code, day)['preClose'])

    def quote(self, code):
        q = run_vday.VMarket.quote(self, code)
        now = self.vnow()
        day, t = now.strftime('%Y%m%d'), now.strftime('%H%M%S')
        points = PATHS.get(day, {}).get(code)
        if q is None or points is None:
            return q
        pre = self.pre_close(code, day)
        upper, lower = limits(pre)
        last = pre if t < '092500' else price_at(points, pre, t)
        seen = [price_at(points, pre, '%02d%02d00' % (m // 60, m % 60))
                for m in range(565, min(now.hour * 60 + now.minute, 900) + 1)] + [last]
        q.update(lastPrice=last, lastClose=pre, open=price_at(points, pre, '092500'), high=max(seen), low=min(seen),
                 upperLimit=upper, lowerLimit=lower)
        bids = [round(last - 0.01 * k, 2) for k in range(1, 6)]
        asks = [round(last + 0.01 * k, 2) for k in range(5)]
        q['bidPrice'] = [0.0] * 5 if last <= lower else [p if p >= lower else 0.0 for p in bids]
        q['askPrice'] = [0.0] * 5 if last >= upper else [p if p <= upper else 0.0 for p in asks]
        if last >= upper:   # 封涨停：买一就是涨停价
            q['bidPrice'] = [round(upper - 0.01 * k, 2) for k in range(5)]
        q['bidVol'] = [1000 if p else 0 for p in q['bidPrice']]
        q['askVol'] = [1000 if p else 0 for p in q['askPrice']]
        return q


def capped(base, clock):
    """在模拟券商上加“这张单现在最多还能成交多少股”（部分成交、封死、收盘竞价没撮合），买入日演练也用。"""
    class CappedPaper(base):
        def vnow(self):
            return dt.datetime.fromtimestamp(clock.now(), run_vday.BJ)

        def allowed(self, order, now):
            """这张单现在最多还能成交多少股；None=按原规则成交。"""
            return None

        def match(self, auction_open=False):
            with self.lock:
                now = self.vnow()
                held, part = [], []
                for o in self.orders:
                    if o['status'] not in (50, 55):
                        continue
                    cap = self.allowed(o, now)
                    if cap is None:
                        continue
                    if cap <= 0:
                        held.append((o, o['status']))
                        o['status'] = -1   # 这一轮不参加撮合
                    elif cap < o['volume'] - o['traded']:
                        part.append((o, o['volume']))
                        o['volume'] = o['traded'] + cap
                fills = base.match(self, auction_open)
                for o, status in held:
                    o['status'] = status
                for o, volume in part:
                    o['volume'] = volume
                    if o['status'] == 56:
                        o['status'] = o['row']['m_nOrderStatus'] = 55
                for d in fills:
                    print('DRILL fill %s-%s %s %s %s.%s %d @ %.3f %s' % (
                        d['m_strTradeDate'][4:6], d['m_strTradeDate'][6:], d['m_strTradeTime'],
                        'BUY' if d['m_nOpType'] == 23 else 'SELL', d['m_strInstrumentID'], d['m_strExchangeID'],
                        d['m_nVolume'], d['m_dPrice'], d['m_strRemark']), flush=True)
                return fills
    return CappedPaper


def sellday_paper(state):
    """返回给 run_vday.main(paper=...) 用的函数：在模拟券商上加隔夜持仓、可卖股数占用、跌停封死和部分成交。"""
    def make(real, clock):
        base = capped(real, clock)

        class SellDayPaper(base):
            def __init__(self, *a, **k):
                base.__init__(self, *a, **k)
                self.attempts, self.oversell = [], []
                for code, (volume, cost) in state['holdings'].items():
                    self.positions[code] = dict(volume=volume, today_buy=0, cost=cost)
                state['broker'] = self

            def outstanding(self, code):
                return sum(o['volume'] - o['traded'] for o in self.orders
                           if o['side'] == 'SELL' and o['code'] == code and o['status'] in (50, 55))

            def get_trade_detail_data(self, account, market, kind):
                with self.lock:
                    rows = base.get_trade_detail_data(self, account, market, kind)
                    if kind == 'position':
                        for row in rows:
                            code = '%s.%s' % (row.m_strInstrumentID, row.m_strExchangeID)
                            row.m_nCanUseVolume = max(row.m_nCanUseVolume - self.outstanding(code), 0)
                    return rows

            def passorder(self, op_type, order_type, account, code, price_type, price, volume, *rest, **k):
                with self.lock:
                    now = self.vnow()
                    side = 'BUY' if int(op_type) == 23 else 'SELL'
                    held = self.positions.get(code) or dict(volume=0, today_buy=0)
                    free = held['volume'] - held['today_buy'] - self.outstanding(code)
                    self.attempts.append((now.strftime('%Y%m%d'), now.strftime('%H%M%S'), side, code, int(volume),
                                          round(float(price), 3)))
                    print('DRILL order %s %s %s %d @ %.3f（可卖%d）' % (
                        now.strftime('%m-%d %H:%M:%S'), side, code, int(volume), float(price), free), flush=True)
                    if side == 'SELL' and int(volume) > free:
                        self.oversell.append((now.strftime('%m-%d %H:%M:%S'), code, int(volume), free))
                    return base.passorder(self, op_type, order_type, account, code, price_type, price, volume, *rest, **k)

            def allowed(self, order, now):
                """这张卖单现在最多还能成交多少股；None=按原规则成交。"""
                day, t = now.strftime('%Y%m%d'), now.strftime('%H%M%S')
                code = order['code']
                if order['side'] != 'SELL' or code not in PATHS.get(day, {}):
                    return None
                q = self.quote_fn(code) or {}
                if q.get('lastPrice') and q['lastPrice'] <= q['lowerLimit']:
                    return 0   # 封死跌停：没有买盘
                if '145700' <= t < AUCTION_FILL_AT:
                    return 0   # 收盘竞价还没撮合
                if code == PARTIAL and '145500' <= t < '145700':
                    done = sum(d['m_nVolume'] for d in self.deals
                               if d['m_strInstrumentID'] == code[:6] and d['m_strTradeDate'] == day)
                    return max(PARTIAL_FILL - done, 0)
                return None

        return SellDayPaper
    return make


def local_rows():
    rows = []
    for code, name, leg, parts, cost, exit_day in LOCAL:
        for i, shares in enumerate(parts):
            rows.append({
                'order_id': ('pov-20261015-%s' % code) if i else 'P0920-%s' % code, 'traded_at': '' if i else '092501',
                'ts_code': code, 'name': name, 'signal_date': '20261014', 'buy_date': '20261015',
                'buy_time': '2026-10-15 10:15:57' if i else '2026-10-15 09:27:38', 'planned_exit_date': exit_day,
                'planned_exit_time': '%s-%s-%s 14:55' % (exit_day[:4], exit_day[4:6], exit_day[6:]),
                'shares': shares, 'entry_shares': shares, 'buy_price': cost, 'strategy_leg': leg,
                'strategy_branch_id': '', 'condition_profile_ids': '', 'exit_rule': 'fixed_t2_close', 'status': 'open',
                'sell_date': None, 'sell_price': None, 'exit_fills_by_date': {}, 'notified_loss_thresholds': []})
    return rows


def no_pipeline(mod):
    """演练只看卖出：不补跑收盘流水线（流水线在整日演练里跑）。"""
    def skipped(end_date=None, **k):
        print('DRILL 收盘流水线不在这里跑：%s' % (k.get('reason') or end_date), flush=True)
        return False
    mod._start_post_market_pipeline = skipped


class Checks(object):
    def __init__(self):
        self.bad = 0

    def __call__(self, ok, text):
        self.bad += 0 if ok else 1
        print('%s %s' % ('OK  ' if ok else 'FAIL', text), flush=True)


def open_intents(ns, side):
    """统一意图账本里这个方向还没到终态的委托。"""
    terminal = ns['QnLoader'](ns['QnCodeBase'](ns['QN_MODULES'])).load('src.trade_intent_store').TERMINAL_STATUSES
    db = ns['QN_SQLITE_DATABASES'][ns['QN_ROOT'] + '/data/state/execution_events.sqlite3']
    return [(day, code, '%s %s %s %d/%d' % (day, code, status, filled, qty))
            for code, status, qty, filled, day in db.real.execute(
                "SELECT ts_code, status, target_qty, filled_qty, business_date FROM trade_intents WHERE side=?", (side,))
            if status not in terminal]


def unresolved(ns):
    """还没结束的卖出：统一意图账本里非终态的，加上平仓执行状态里没结案的。"""
    vfs, out = ns['QN_VFS'], open_intents(ns, 'SELL')
    path = ns['QN_ROOT'] + '/data/processed/exit_execution_state.json'
    if vfs.exists(path):
        for row in json.loads(vfs.read(path).decode('utf-8')).get('intents', []):
            if not row.get('terminal_known') and str(row.get('status', '')).upper() not in ('RESOLVED', 'REJECTED'):
                out.append((str(row.get('trade_date', '')), str(row.get('ts_code', '')),
                            '平仓执行状态 %s' % json.dumps(row, ensure_ascii=False)[:300]))
    return out


def sells(broker, day, code):
    rows = [d for d in broker.deals if d['m_strTradeDate'] == day and d['m_nOpType'] == 24
            and d['m_strInstrumentID'] == code[:6]]
    return rows, sum(d['m_nVolume'] for d in rows)


def orders_of(broker, day, code):
    return [a for a in broker.attempts if a[0] == day and a[2] == 'SELL' and a[3] == code]


def open_shares(rows, code):
    return sum(int(r['shares']) for r in rows if r['ts_code'] == code and r['status'] != 'closed')


def main():
    path, out, stage = sys.argv[1], sys.argv[2], sys.argv[3]
    if not os.path.isdir(out):
        os.makedirs(out)
    carry_file = os.path.join(out, 'carry.pickle')
    check = Checks()
    state = {}
    if stage == '1':
        holdings = dict((code, (SHARES.get(code, 0) + EXTRA_MANUAL.get(code, 0), cost))
                        for code, cost in [(row[0], row[4]) for row in LOCAL] + [(MANUAL, 3.45)])
        carry, kv, start, end = None, {}, DAY1 + '0905', DAY1 + '1513'
    else:
        with open(carry_file, 'rb') as f:
            carry = pickle.load(f)
        holdings, kv, start, end = carry['holdings'], carry['kv'], DAY2 + '0905', DAY2 + '1000'
    state['holdings'] = holdings

    def prepare(ns):
        ns['QN_MODULE_PATCHES']['src.daemon.pipeline'] = no_pipeline
        if stage == '1':
            import base64
            import zlib
            body = json.dumps(local_rows(), ensure_ascii=False, indent=2).encode('utf-8')
            ns['QN_DEPLOY']['seed']['data/processed/positions.json'] = base64.b64encode(zlib.compress(body, 9)).decode('ascii')

    def finish(ns, host):
        broker = state['broker']
        rows = json.loads(ns['QN_VFS'].read(ns['QN_ROOT'] + '/data/processed/positions.json').decode('utf-8'))
        state['rows'] = rows
        pushes = [line for line in ns['QN_LOG_LINES'] if 'notify: 已推送' in line]
        (first_day if stage == '1' else second_day)(check, broker, rows, pushes)
        check(not broker.oversell, '没有一张卖单超过可卖股数 %s' % (broker.oversell or ''))
        buys = [a for a in broker.attempts if a[2] == 'BUY']
        check(not buys, '没有买单 %s' % (buys or ''))
        # 封死跌停的单子收盘还没成交，券商又没给撤单回报，没有结案是对的（第二天重启时券商还有这只票，
        # 系统把昨天那笔隔离，不影响当天卖出）；除此以外都要有结果
        waiting = {(DAY1, SEALED), (DAY1, SEALED2)} | ({(DAY2, SEALED2)} if stage == '2' else set())
        stuck = [text for day, code, text in unresolved(ns) if (day, code) not in waiting]
        check(not stuck, '没有卡住的卖出意图 %s' % (stuck or ''))
        check(host.daemon_thread.is_alive() and host.daemon_restarts == 0, '守护进程一直在跑，没有重启过')

    run_vday.main([path, start, end, str(SPEED), out], kv=kv, market=SellDayMarket, prepare=prepare,
                  paper=sellday_paper(state), finish=finish, speed_at=speed_at, precise=True)
    broker = state['broker']
    with open(carry_file, 'wb') as f:
        pickle.dump({'kv': kv, 'bad': (carry or {}).get('bad', 0) + check.bad,
                     'holdings': dict((c, (p['volume'], p['cost'])) for c, p in broker.positions.items()
                                      if p['volume'] > 0)}, f)
    print('stage %s failed checks %d' % (stage, check.bad), flush=True)
    if stage == '2':
        total = carry['bad'] + check.bad
        print('RESULT PASS' if total == 0 else 'RESULT FAIL: %d checks' % total, flush=True)


def booked(check, broker, rows, day, code, text):
    """卖完的票，本地每条记录都要按券商的成交价记账。"""
    deals, qty = sells(broker, day, code)
    average = sum(d['m_nVolume'] * d['m_dPrice'] for d in deals) / float(qty or 1)
    local = [(r['status'], r.get('sell_date'), r.get('sell_price')) for r in rows if r['ts_code'] == code]
    check(local and all(status == 'closed' and str(date) == day and abs(float(price or 0) - average) < 0.006
                        for status, date, price in local),
          '%s：本地记的卖出价和券商成交均价%.3f一致 %s' % (text, average, [price for _s, _d, price in local]))


def first_day(check, broker, rows, pushes):
    day = DAY1
    deals, qty = sells(broker, day, NORMAL)
    check(qty == SHARES[NORMAL], '正常：卖出%d股，应为%d股' % (qty, SHARES[NORMAL]))
    check(deals and min(d['m_strTradeTime'] for d in deals) >= '145500', '正常：成交都在14:55以后 %s' % (
        [d['m_strTradeTime'] for d in deals]))
    check(broker.positions[NORMAL]['volume'] == 0, '正常：券商剩%d股' % broker.positions[NORMAL]['volume'])
    check(open_shares(rows, NORMAL) == 0, '正常：本地两条记录都已平仓')
    booked(check, broker, rows, day, NORMAL, '正常')

    deals, qty = sells(broker, day, TAKEPROFIT)
    check(qty == SHARES[TAKEPROFIT], '止盈：卖出%d股，应为%d股' % (qty, SHARES[TAKEPROFIT]))
    check(deals and all('103000' <= d['m_strTradeTime'] <= '104100' for d in deals), '止盈：摸到涨停时成交 %s' % (
        [d['m_strTradeTime'] for d in deals]))
    late = [a for a in orders_of(broker, day, TAKEPROFIT) if a[1] >= '104500']
    check(not late, '止盈：成交后不再挂卖单 %s' % (late or ''))
    check(open_shares(rows, TAKEPROFIT) == 0, '止盈：本地已平仓')
    booked(check, broker, rows, day, TAKEPROFIT, '止盈')

    for code in (SEALED, SEALED2):
        deals, qty = sells(broker, day, code)
        check(qty == 0, '跌停 %s：没有成交' % code)
        late = [a for a in orders_of(broker, day, code) if a[1] >= '145500']
        check(len(late) == 2, '跌停 %s：14:55和收盘竞价各挂一次卖单 %s' % (code, [a[1] for a in late]))
        check(open_shares(rows, code) == SHARES[code], '跌停 %s：本地持仓还是%d股' % (code, SHARES[code]))

    deals, qty = sells(broker, day, PARTIAL)
    early = sum(d['m_nVolume'] for d in deals if d['m_strTradeTime'] < '145700')
    check(early == PARTIAL_FILL, '部分成交：连续竞价只成交%d股' % early)
    check(qty == SHARES[PARTIAL], '部分成交：剩下的在收盘竞价卖完，共%d股，应为%d股' % (qty, SHARES[PARTIAL]))
    check(open_shares(rows, PARTIAL) == 0, '部分成交：本地已平仓')
    booked(check, broker, rows, day, PARTIAL, '部分成交')
    untouched(check, broker, rows, pushes, day)


def second_day(check, broker, rows, pushes):
    day = DAY2
    deals, qty = sells(broker, day, SEALED)
    check(qty == SHARES[SEALED], '隔夜跌停票打开：卖出%d股，应为%d股' % (qty, SHARES[SEALED]))
    check(deals and max(d['m_strTradeTime'] for d in deals) <= '093100', '隔夜跌停票打开：开盘就卖掉 %s' % (
        [d['m_strTradeTime'] for d in deals]))
    check(open_shares(rows, SEALED) == 0, '隔夜跌停票打开：本地已平仓')
    booked(check, broker, rows, day, SEALED, '隔夜跌停票打开')
    deals, qty = sells(broker, day, SEALED2)
    check(qty == 0 and open_shares(rows, SEALED2) == SHARES[SEALED2], '仍封跌停：没有成交，本地持仓还是%d股' % SHARES[SEALED2])
    check(orders_of(broker, day, SEALED2), '仍封跌停：开盘挂过卖单 %d 次' % len(orders_of(broker, day, SEALED2)))
    check(broker.outstanding(SEALED2) <= SHARES[SEALED2], '仍封跌停：没有叠单（挂着%d股）' % broker.outstanding(SEALED2))
    for code in (NORMAL, TAKEPROFIT, PARTIAL):
        check(not orders_of(broker, day, code), '前一天卖完的 %s：不再挂单' % code)
    untouched(check, broker, rows, pushes, day)


def untouched(check, broker, rows, pushes, day):
    for code, text in ((NOTDUE, '未到期'), (MANUAL, '手动持仓'), (MIXED, '混仓')):
        want = SHARES.get(code, 0) + EXTRA_MANUAL.get(code, 0)
        check(not orders_of(broker, day, code) and broker.positions[code]['volume'] == want,
              '%s %s：没有挂过卖单，券商里还是%d股' % (text, code, want))
        check(open_shares(rows, code) == SHARES.get(code, 0), '%s %s：本地持仓还是%d股' % (text, code, SHARES.get(code, 0)))
    check([p for p in pushes if '同代码仓位归属不清' in p], '混仓：推送过“同代码仓位归属不清”')
    wrong = [p for p in pushes if '系统外卖出' in p]
    check(not wrong, '没有把系统自己卖的当成手动卖出 %s' % (wrong or ''))


if __name__ == '__main__':
    main()
