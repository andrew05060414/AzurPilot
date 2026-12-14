from unittest.mock import Mock

import psutil
import pytest

from module.base.host_load import HOST_BUSY_MAX_CHECKS, wait_host_not_busy


@pytest.mark.parametrize('readings, expected, sleeps', [
    ([0, 30], True, 1),
    ([0, 100, 95, 40], True, 3),
    ([0] + [100] * HOST_BUSY_MAX_CHECKS, False, HOST_BUSY_MAX_CHECKS),
])
def test_wait_host_not_busy(monkeypatch, readings, expected, sleeps):
    values = iter(readings)
    monkeypatch.setattr(psutil, 'cpu_percent', lambda interval=None: next(values))
    device = Mock()

    assert wait_host_not_busy(device) is expected
    assert device.sleep.call_count == sleeps
