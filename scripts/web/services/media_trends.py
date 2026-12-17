from secrets import token_hex
from typing import NamedTuple


_SLOW_WRITE_MS = 100
_ACTIONS = {
    'timeout': 'Check the storage connection and power supply for interruptions.',
    'crc': 'Check the card contacts, reader or data cable for connection problems.',
    'io': 'Back up readable files and check the drive and its connection.',
    'repairs': 'Back up recordings and check for interrupted shutdowns or failing storage.',
    'read_only': 'Check whether the mount should be writable. Back up readable files.',
    'latency': 'Check for competing writes and watch for delays under normal load.',
    'power': 'Check the power supply and cable for voltage drops.',
    'space': 'Check free space and verify backups before removing any files.',
}


class _Incident(NamedTuple):
    id: str
    last_signal: bool | None


class Trends:
    def __init__(self):
        self._incidents: dict[str, _Incident] = {}
        self._last_time = None
        self._counters = None
        self._latency = None

    def _mean_latency(self, now, counters):
        if self._counters is None or counters is None or now - self._last_time > 150:
            return None
        writes = counters[0] - self._counters[0]
        millis = counters[1] - self._counters[1]
        if writes < 10 or millis < 0:
            return None
        return millis / writes

    def _update(self, code, signal):
        incident = self._incidents.get(code)
        if incident is None:
            if signal:
                self._incidents[code] = _Incident(token_hex(16), True)
        elif signal is False and incident.last_signal is False:
            del self._incidents[code]
        else:
            self._incidents[code] = _Incident(incident.id, signal)

    def observe(self, now, counters, signals):
        if self._last_time is None or now > self._last_time:
            latency = self._mean_latency(now, counters)
            slow = None if latency is None else latency >= _SLOW_WRITE_MS
            was_slow = self._latency is not None and self._latency >= _SLOW_WRITE_MS
            if slow and not was_slow and 'latency' not in self._incidents:
                slow = None
            for code in _ACTIONS:
                self._update(code, slow if code == 'latency' else signals.get(code))
            self._last_time = now
            self._counters = counters
            self._latency = latency

        alerts = [
            dict(id=incident.id, code=code, action=_ACTIONS[code],
                 evidence_current=incident.last_signal is True)
            for code, incident in self._incidents.items()
        ]
        return dict(write_latency_ms=self._latency, alerts=alerts)
