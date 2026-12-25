# coding: utf-8
"""买入日演练（2026-12-24）：打包好的策略文件在虚拟时钟下走完一个开仓上午（10-15 09:05～10:36），专看 M、L 下单。

整日演练（run_vday.py）那几天 ACE 都有计划，新框架里 M 只在 ACE 空闲时开，所以 M 的竞价预挂、竞价后换票、开盘阶梯挂单和
每5分钟补仓，从没在完整回归里走过。这里开盘前装好空仓、M 的候选单和 L 的计划，ACE 当天没有计划；
虚拟时钟、文件守卫和主循环用 run_vday.py 的，成交量限制和核对工具用 run_sellday.py 的。

用法（两种情形各自独立，都打印 RESULT）：
    python run_buyday.py 策略文件 输出目录 1     只有 M
    python run_buyday.py 策略文件 输出目录 2     M 和 L 同一天、不同票

情形1  M 第一名开盘涨停：竞价单不成交，09:30撤掉、跳过，换第二名。第二名开盘后回落，开盘价+2%那一档超出价格笼子被券商拒，
       按开盘价那一档成交；之后每5分钟一片，一片只成交100股（到点撤单、下一片接着补），一片现价超过开盘价+2%（不追）。
情形2  L 竞价只成交一部分，开盘撤掉残单再补；M 第一名是 ST、第二名和 L 同票，都要跳过，买第三名（科创板，200股起、可零散）；
       L、M 各自不超过份额，合计不超过总仓位上限。

真实券商会拒绝超出价格笼子（卖一价的102%，主板、创业板也可以是卖一价+0.1元）的买单，模拟券商原来不拒，这里补上。
"""
import base64
import hashlib
import json
import os
import re
import sys
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import run_vday  # noqa: E402
from run_sellday import Checks, capped, limits, no_pipeline, open_intents, price_at, seconds  # noqa: E402

SIGNAL, DAY, EXIT = '20261014', '20261015', '20261016'
SPEED = 40.0
# 09:30:00 起一分钟内要撤竞价残单、查账户、定仓、按档挂单，两个策略同时做，每步真实要一两秒，慢着走
SLOW = [('091930', '092130', 6.0), ('092530', '092700', 10.0), ('092950', '093130', 2.0), ('102930', '103100', 10.0)]
SEALED, SECOND, LCODE, STAR, STCODE = '301059.SZ', '301017.SZ', '301083.SZ', '688186.SH', '688022.SH'
NAMES = {SEALED: u'金三江', SECOND: u'漱玉平民', LCODE: u'百胜智能', STAR: u'广大特材', STCODE: u'ST瀚川'}
# 走势：[(时刻, 昨收的倍数 或 'U'涨停)]，两点之间直线走；成交额：竞价成交额（元）、开盘后每分钟成交额（元）
SCENES = {
    '1': {
        'm': [SEALED, SECOND], 'l': None, 'target': {'M': 0.70},   # 单票封顶70%之前的旧版本是82.5%，见 m_alone_target
        'paths': {
            SEALED: ([('0925', 'U'), ('1500', 'U')], 2000000.0, 1000.0),
            SECOND: ([('0925', 1.03), ('0929', 1.03), ('0930', 1.01), ('0943', 1.02), ('0944', 1.08), ('0947', 1.08),
                      ('0948', 1.03), ('1500', 1.03)], 150000.0, 30000.0),
        },
        'caps': {(SECOND, '0940'): 100},
    },
    '2': {
        'm': [STCODE, LCODE, STAR], 'l': LCODE, 'target': {'M': 0.44775, 'L': 0.25},
        'paths': {
            LCODE: ([('0925', 1.02), ('0929', 1.02), ('0930', 1.025), ('1500', 1.03)], 100000.0, 20000.0),
            STAR: ([('0925', 1.03), ('0929', 1.03), ('0930', 1.035), ('1500', 1.03)], 100000.0, 20000.0),
        },
        'caps': {(LCODE, 'auction'): 400, (STAR, 'auction'): 700},
    },
}


def speed_at(hhmmss):
    for start, end, speed in SLOW:
        if start <= hhmmss < end:
            return speed
    return SPEED


def limit_pct(code):
    return 0.2 if code[:2] in ('30', '68') else 0.1


class BuyDayMarket(run_vday.VMarket):
    """指定股票按 SCENES 的走势和成交额走，五档齐全；09:25前没有开盘价，涨停封死时没有卖盘。其余股票照 run_vday 的行情。"""
    paths = {}

    def quote(self, code):
        q = run_vday.VMarket.quote(self, code)
        now = self.vnow()
        if q is None or code not in self.paths or now.strftime('%Y%m%d') != DAY:
            return q
        points, auction, per_minute = self.paths[code]
        t, pre, pct = now.strftime('%H%M%S'), q['lastClose'], limit_pct(code)
        upper, lower = limits(pre, pct)
        last = pre if t < '092500' else price_at(points, pre, t, pct)
        opened = 0.0 if t < '092500' else price_at(points, pre, '092500', pct)
        minutes = max(0.0, min(seconds(t), seconds('113000')) - seconds('093000')) / 60.0
        amount = 0.0 if t < '092500' else auction + per_minute * minutes
        q.update(lastPrice=last, open=opened, high=max(last, opened), low=min(last, opened) if opened else last,
                 upperLimit=upper, lowerLimit=lower, amount=amount, volume=amount / last / 100.0)
        asks = [round(last + 0.01 * k, 2) for k in range(5)]
        q['askPrice'] = [0.0] * 5 if last >= upper else [p if p <= upper else 0.0 for p in asks]
        q['bidPrice'] = [round((upper if last >= upper else last - 0.01) - 0.01 * k, 2) for k in range(5)]
        q['askVol'] = [1000 if p else 0 for p in q['askPrice']]
        q['bidVol'] = [1000 if p else 0 for p in q['bidPrice']]
        return q


def buyday_paper(state):
    """返回给 run_vday.main(paper=...) 用的函数：模拟券商加价格笼子、竞价和某一片只成交一部分，并记下每次报单、撤单。"""
    def make(real, clock):
        base = capped(real, clock)

        class BuyDayPaper(base):
            def __init__(self, *a, **k):
                base.__init__(self, *a, **k)
                self.asset = self.cash
                self.attempts, self.cancels = [], []
                state['broker'] = self

            def waiting(self, code):
                return sum(o['volume'] - o['traded'] for o in self.orders
                           if o['side'] == 'BUY' and o['code'] == code and o['status'] in (50, 55))

            def passorder(self, op_type, order_type, account, code, price_type, price, volume, *rest, **k):
                with self.lock:
                    t, stacked = self.vnow().strftime('%H%M%S'), self.waiting(code)
                    result = base.passorder(self, op_type, order_type, account, code, price_type, price, volume, *rest, **k)
                    order = self.orders[-1]
                    if order['side'] == 'BUY' and order['status'] == 50 and '093000' <= t < '145700':
                        ask = float(self.quote_fn(code)['askPrice'][0] or 0)
                        cage = max(ask * 1.02, 0 if code[:2] == '68' else ask + 0.1)
                        if ask and float(price) > cage + 1e-6:
                            self._release(order)
                            order['status'] = order['row']['m_nOrderStatus'] = 57
                    order['at'] = t
                    self.attempts.append(dict(t=t, side=order['side'], code=code, qty=int(volume), price=round(float(price), 3),
                                              stacked=stacked, rejected=order['status'] == 57, order=order))
                    print('DRILL order %s %s %s %d @ %.3f%s' % (t, order['side'], code, int(volume), float(price),
                                                                '（拒单）' if order['status'] == 57 else ''), flush=True)
                    return result

            def cancel(self, sysid, account, market, C=None):
                done = base.cancel(self, sysid, account, market, C)
                code = next((o['code'] for o in self.orders if o['row']['m_strOrderSysID'] == str(sysid)), '')
                self.cancels.append((self.vnow().strftime('%H%M%S'), code, done))
                print('DRILL cancel %s %s %s' % (self.cancels[-1]), flush=True)
                return done

            def allowed(self, order, now):
                """竞价单、某一片只能成交这么多股；None=按原规则成交。"""
                if order['side'] != 'BUY':
                    return None
                phase = 'auction' if order['at'] < '092500' else order['at'][:4]
                cap = state['scene']['caps'].get((order['code'], phase))
                return None if cap is None else max(cap - order['traded'], 0)
        return BuyDayPaper
    return make


def version_of(ns, module, name):
    """直接从打包的源码里取版本号，规则升级时演练跟着走。"""
    return re.search(r'^%s = [\'"]([^\'"]+)' % name, ns['QN_MODULES'][module][2], re.M).group(1)


def m_signals(ns, market, codes):
    rows = [{'rank': i, 'ts_code': code, 'name': NAMES[code], 'amount_thousand': 100000.0,
             'signal_close': float(market.bar(code, DAY)['preClose']), 'ret5': 0.5 - 0.1 * i, 'fd_ratio': 0.01}
            for i, code in enumerate(codes, 1)]
    signal = {'signal_date': SIGNAL, 'planned_buy_date': DAY, 'planned_exit_date': EXIT, 'strategy_leg': 'M',
              'm_version': version_of(ns, 'src.strategy_m', 'M_VERSION_RET5'), 'status': 'SIGNAL_READY',
              'ts_code': rows[0]['ts_code'], 'name': rows[0]['name'], 'candidates': rows, 'hold_offset': 1}
    return {'strategy_leg': 'M', 'max_trade_days': 10, 'updated_at': '2026-10-14 15:40:00', 'signals': [signal]}


def m_alone_target(ns):
    """只有 M 时的目标仓位：直接读核心包里的单票封顶；没有这个常量的旧版本是82.5%（回归新旧版本都能跑）。"""
    found = re.search(r'^SINGLE_STOCK_CAP_PCT = ([0-9.]+)', ns['QN_MODULES']['src.portfolio_ace_m'][2], re.M)
    return float(found.group(1)) if found else 0.825


def l_plan(ns, code):
    """和推送转发程序写进注册表 LPlan 的格式一样，由宿主读出、校验、落进内存文件。"""
    plan = {'signal_date': SIGNAL, 'planned_buy_date': DAY, 'strategy_leg': 'L', 'status': 'SIGNAL_READY', 'ts_code': code,
            'name': NAMES[code], 'l_version': version_of(ns, 'src.strategy_l', 'L_VERSION'), 'l_allowed': True, 'l_scale': 1.0}
    body = json.dumps(plan, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return '|'.join(('v1', SIGNAL, DAY, body, hashlib.sha256(body.encode('utf-8')).hexdigest()[:8]))


def main():
    path, out, stage = sys.argv[1], sys.argv[2], sys.argv[3]
    if not os.path.isdir(out):
        os.makedirs(out)
    scene, check = SCENES[stage], Checks()
    state = {'scene': scene}
    BuyDayMarket.paths = scene['paths']

    class Market(BuyDayMarket):
        def __init__(self, clock):
            BuyDayMarket.__init__(self, clock)
            state['market'] = self

    def prepare(ns):
        ns['QN_MODULE_PATCHES']['src.daemon.pipeline'] = no_pipeline
        # 收盘数据核对有自己的测试，整日演练也走全流程；这里没有跑收盘流水线，先关掉
        ns['QN_DEPLOY']['config_overrides']['close_data_check.enabled'] = False
        files = {'data/processed/positions.json': [],
                 'reports/strategy_m/m_signals_recent.json': m_signals(ns, state['market'], scene['m'])}
        for rel, body in files.items():
            data = json.dumps(body, ensure_ascii=False, indent=2).encode('utf-8')
            ns['QN_DEPLOY']['seed'][rel] = base64.b64encode(zlib.compress(data, 9)).decode('ascii')
        if scene['l']:
            text = l_plan(ns, scene['l'])
            ns['QN_L_PLAN_READER'][0] = lambda: text
        else:
            scene['target'] = {'M': m_alone_target(ns)}

    def finish(ns, host):
        broker = state['broker']
        rows = json.loads(ns['QN_VFS'].read(ns['QN_ROOT'] + '/data/processed/positions.json').decode('utf-8'))
        (only_m if stage == '1' else m_with_l)(check, broker, list(ns['QN_LOG_LINES']), state['market'])
        common(check, broker, rows, scene, state['market'])
        stuck = [text for _day, _code, text in open_intents(ns, 'BUY')]
        check(not stuck, '没有卡住的买入意图 %s' % (stuck or ''))
        check(host.daemon_thread.is_alive() and host.daemon_restarts == 0, '守护进程一直在跑，没有重启过')

    run_vday.main([path, DAY + '0905', DAY + '1036', str(SPEED), out], market=Market, prepare=prepare,
                  paper=buyday_paper(state), finish=finish, speed_at=speed_at, precise=True)
    print('RESULT PASS' if check.bad == 0 else 'RESULT FAIL: %d checks' % check.bad, flush=True)


def orders_of(broker, code, start='0', end='999999'):
    return [a for a in broker.attempts if a['code'] == code and start <= a['t'] < end]


def spent(broker, code):
    return sum(d['m_nVolume'] * d['m_dPrice'] for d in broker.deals if d['m_strInstrumentID'] == code[:6])


def pushed(check, log, text):
    check([line for line in log if 'notify: 已推送' in line and text in line], '推送了“%s”' % text)


def show(rows):
    return [(a['t'], a['qty'], a['price'], '拒' if a['rejected'] else a['order']['traded']) for a in rows]


def common(check, broker, rows, scene, market):
    """两种情形都要守住的规矩。"""
    check(not [a for a in broker.attempts if a['side'] == 'SELL'], '没有卖单')
    late = [a for a in broker.attempts if a['t'] >= '103000']
    check(not late, '10:30以后不再报买单 %s' % show(late))
    check(broker.waiting(SECOND) + broker.waiting(STAR) + broker.waiting(LCODE) == 0, '没有留在券商那边的买单')
    stacked = [a for a in broker.attempts if a['stacked']]
    check(not stacked, '同一只票从没有两张买单同时挂着 %s' % show(stacked))
    legs = dict((code, 'L' if code == scene['l'] else 'M') for code in broker.positions)
    total = 0.0
    for code, leg in sorted(legs.items()):
        open_price = price_at(scene['paths'][code][0], float(market.bar(code, DAY)['preClose']), '092500', limit_pct(code))
        upper = limits(float(market.bar(code, DAY)['preClose']), limit_pct(code))[0]
        chased = [a for a in orders_of(broker, code, '093000')
                  if a['price'] > round(open_price * 1.02 + 1e-9, 2) + 0.0051 or a['price'] >= upper]
        check(not chased, '%s：开盘后委托价都不超过开盘价+2%%，也没有按涨停价买 %s' % (code, show(chased)))
        cost, limit = spent(broker, code), broker.asset * scene['target'][leg]
        total += cost
        lot = 200 if code[:2] == '68' else 100
        check(limit - lot * open_price * 1.05 <= cost <= limit, '%s：%s 买了%.0f元，规则上限%.0f元，差不到最小一笔' % (
            code, leg, cost, limit))
        held, local = broker.positions[code]['volume'], [r for r in rows if r['ts_code'] == code]
        check(sum(int(r['shares']) for r in local) == held and local, '%s：本地持仓%s股和券商%d股一致' % (
            code, '+'.join(str(r['shares']) for r in local), held))
        check(set((r['strategy_leg'], str(r['buy_date']), str(r['planned_exit_date']), r['status']) for r in local)
              == {(leg, DAY, EXIT, 'open')}, '%s：策略、买入日、计划卖出日都对 %s' % (code, [
                  (r['strategy_leg'], r['buy_date'], r['planned_exit_date'], r['status']) for r in local]))
    check(total <= broker.asset * 0.995, '合计%.0f元，不超过总仓位上限' % total)


def only_m(check, broker, log, market):
    first = orders_of(broker, SEALED)
    check(len(first) == 1 and '091900' <= first[0]['t'] < '092500', '第一名：09:20只预挂一张竞价单 %s' % show(first))
    check(first and first[0]['price'] < limits(float(market.bar(SEALED, DAY)['preClose']), 0.2)[0],
          '第一名：竞价委托价低于涨停价')
    check(first and first[0]['order']['traded'] == 0 and first[0]['order']['status'] == 54, '第一名开盘涨停：没成交，开盘后撤单')
    check([c for c in broker.cancels if c[1] == SEALED and '093000' <= c[0] < '093100'], '第一名：09:30开盘就撤 %s' % broker.cancels)
    opening = orders_of(broker, SECOND, '093000', '093100')
    open_price = price_at(SCENES['1']['paths'][SECOND][0], float(market.bar(SECOND, DAY)['preClose']), '092500', 0.2)
    check([(a['price'], a['rejected']) for a in opening] == [(round(open_price * 1.02 + 1e-9, 2), True), (open_price, False)],
          '第二名：开盘价+2%%那一档被拒，马上按开盘价那一档受理 %s' % show(opening))
    part = orders_of(broker, SECOND, '094000', '094100')
    check(len(part) == 1 and part[0]['order']['traded'] == 100 and part[0]['order']['status'] == 53,
          '09:40那一片只成交100股，剩下的撤掉 %s' % show(part))
    check(not orders_of(broker, SECOND, '094400', '094800'), '09:45现价超过开盘价+2%，那一片不追')
    check([a for a in orders_of(broker, SECOND, '095000') if not a['rejected']], '09:50以后接着补 %s' % show(orders_of(broker, SECOND)))
    pushed(check, log, 'M开仓完成')
    check(sorted(broker.positions) == [SECOND], '只买了第二名 %s' % sorted(broker.positions))


def m_with_l(check, broker, log, market):
    l_auction, m_auction = orders_of(broker, LCODE, '0', '092500'), orders_of(broker, STAR, '0', '092500')
    check(len(l_auction) == 1 and len(m_auction) == 1 and l_auction[0]['t'] <= m_auction[0]['t'],
          '09:20先挂L、再挂M，各一张 %s %s' % (show(l_auction), show(m_auction)))
    for text, code, row in (('L', LCODE, l_auction), ('M', STAR, m_auction)):
        cap = SCENES['2']['caps'][(code, 'auction')]
        check(row and row[0]['order']['traded'] == cap and row[0]['order']['status'] == 53,
              '%s：竞价成交%d股，残单开盘后撤掉 %s' % (text, cap, show(row)))
        refill = [a for a in orders_of(broker, code, '093000') if not a['rejected']]
        check(len(refill) >= 2, '%s：开盘后分片补仓 %s' % (text, show(refill)))
    small = [a for a in orders_of(broker, STAR) if a['qty'] < 200]
    check(not small, '科创板每笔不少于200股 %s' % show(small))
    check(not orders_of(broker, STCODE), 'ST 股一张单都没报')
    check(sorted(broker.positions) == sorted([LCODE, STAR]), '只买了 L 首选和 M 第三名 %s' % sorted(broker.positions))
    check([line for line in log if 'M竞价开仓' in line and 'M与L同日计划' in line], 'M 按“M与L同日计划”的份额定仓')
    pushed(check, log, 'M开仓完成')
    pushed(check, log, 'L开仓完成')


if __name__ == '__main__':
    main()
