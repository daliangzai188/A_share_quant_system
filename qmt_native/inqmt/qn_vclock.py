# coding: utf-8
# Offline test only: accelerated virtual clock for the embedded modules (never shipped).
# Installs scoped replacements of time / datetime / threading.Event / queue.Queue waits so
# a whole trading day of the unchanged daemon runs in minutes against the mock QMT.
import datetime as _vdt
import queue as _vq
import threading as _vth
import time as _vt


class QnVirtualClock(object):
    def __init__(self, start_epoch, speed, precise=False):
        self.precise = precise  # 等待怎么换算，见 slices
        self.base_real = _vt.time()
        self.base_virtual = float(start_epoch)
        self.speed = float(speed)

    def now(self):
        return self.base_virtual + (_vt.time() - self.base_real) * self.speed

    def set_speed(self, speed):
        if float(speed) != self.speed:
            self.base_virtual = self.now()
            self.base_real = _vt.time()
            self.speed = float(speed)

    def jump_to(self, epoch):
        self.base_virtual = float(epoch)
        self.base_real = _vt.time()

    def real_seconds(self, virtual_seconds):
        return max(0.0, float(virtual_seconds) / self.speed)

    def slices(self, virtual_seconds):
        """等到虚拟时间过去 virtual_seconds 秒：每次给出要真实等多久。

        缺省（整日演练）按调用那一刻的倍速一次换算好：别的线程正在查券商（1倍速）时睡300秒，就真的睡5分钟，倍速恢复后
        这个线程要睡过去几个虚拟小时。整日演练的行情缺一只票，M 这一步一直失败、夜里每5分钟重跑一遍流水线，靠这样
        跳过去，整段才只跑12遍、约1小时。改成精确等待后，2026-12-23实测55分钟只走到第一夜00:47，已经重跑89遍。
        precise（卖出日演练）最多0.05秒就按当前倍速重算：不这样，止盈监控会睡过头，漏掉成交回写和14:45撤单。
        """
        if not self.precise:
            yield self.real_seconds(virtual_seconds)
            return
        target = self.now() + max(0.0, float(virtual_seconds))
        while True:
            left = target - self.now()
            if left <= 0:
                return
            yield min(self.real_seconds(left), 0.05)


def install_virtual_clock(loader_cls, clock):
    real_dt = _vdt.datetime
    real_date = _vdt.date

    class _DtMeta(type):
        def __instancecheck__(cls, obj):
            return isinstance(obj, real_dt)

        def __subclasscheck__(cls, sub):
            return issubclass(sub, real_dt)

    class VDatetime(real_dt, metaclass=_DtMeta):
        @classmethod
        def now(cls, tz=None):
            return real_dt.fromtimestamp(clock.now(), tz)

        @classmethod
        def today(cls):
            return real_dt.fromtimestamp(clock.now())

        @classmethod
        def utcnow(cls):
            return real_dt.utcfromtimestamp(clock.now())

    class _DateMeta(type):
        def __instancecheck__(cls, obj):
            return isinstance(obj, real_date)

        def __subclasscheck__(cls, sub):
            return issubclass(sub, real_date)

    class VDate(real_date, metaclass=_DateMeta):
        @classmethod
        def today(cls):
            return real_dt.fromtimestamp(clock.now()).date()

    vdatetime = loader_cls_module('datetime', _vdt, {'datetime': VDatetime, 'date': VDate})

    def _sleep(s):
        for real in clock.slices(s):
            _vt.sleep(real)

    def _strftime(fmt, t=None):
        return _vt.strftime(fmt, t if t is not None else _vt.localtime(clock.now()))

    vtime = loader_cls_module('time', _vt, {
        'time': clock.now, 'sleep': _sleep, 'monotonic': clock.now, 'perf_counter': clock.now,
        'time_ns': lambda: int(clock.now() * 1e9), 'monotonic_ns': lambda: int(clock.now() * 1e9),
        'strftime': _strftime, 'localtime': lambda t=None: _vt.localtime(clock.now() if t is None else t),
        'gmtime': lambda t=None: _vt.gmtime(clock.now() if t is None else t)})

    class VEvent(_vth.Event):
        def wait(self, timeout=None):
            if timeout is None:
                return _vth.Event.wait(self)
            for real in clock.slices(timeout):
                if _vth.Event.wait(self, real):
                    return True
            return self.is_set()

    class VCondition(_vth.Condition):
        def wait(self, timeout=None):
            if timeout is None:
                return _vth.Condition.wait(self)
            for real in clock.slices(timeout):   # 两次等待之间锁在自己手里，别人发不了通知，不会漏
                if _vth.Condition.wait(self, real):
                    return True
            return False

    vthreading = loader_cls_module('threading', _vth, {'Event': VEvent, 'Condition': VCondition})

    class VQueue(_vq.Queue):
        def get(self, block=True, timeout=None):
            if not block or timeout is None:
                return _vq.Queue.get(self, block)
            for real in clock.slices(timeout):
                try:
                    return _vq.Queue.get(self, True, real)
                except _vq.Empty:
                    pass
            return _vq.Queue.get(self, False)

    vqueue = loader_cls_module('queue', _vq, {'Queue': VQueue})
    original_init = loader_cls.__init__

    def patched_init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        self.shims.update({'time': vtime, 'datetime': vdatetime, 'threading': vthreading, 'queue': vqueue})
    loader_cls.__init__ = patched_init
    return vtime, vdatetime


def loader_cls_module(name, real, overrides):
    import types
    m = types.ModuleType(name)
    m.__dict__.update(dict((k, v) for k, v in real.__dict__.items() if not k.startswith('__')))
    m.__dict__.update(overrides)
    return m
