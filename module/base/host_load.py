"""主机负载检测。

主机 CPU 跑满时模拟器抢不到时间片，游戏冷启动会长时间停在静态画面，
被误判为卡死后再次重启，形成循环。重启游戏前先等负载回落可以避开这种情况。
"""
from module.logger import logger

HOST_BUSY_CPU_PERCENT = 80
HOST_BUSY_CHECK_SECONDS = 5
HOST_BUSY_MAX_CHECKS = 36


def wait_host_not_busy(device):
    """等待主机 CPU 占用回落，最多约 3 分钟，超时后照常继续。

    Args:
        device: 提供 sleep() 的设备对象。

    Returns:
        bool: 负载已回落或无法检测时返回 True，超时返回 False。
    """
    try:
        import psutil
    except ImportError:
        # Android 端没有 psutil
        return True

    # 首次调用只建立基准，返回值没有意义
    psutil.cpu_percent(interval=None)
    for index in range(HOST_BUSY_MAX_CHECKS):
        device.sleep(HOST_BUSY_CHECK_SECONDS)
        usage = psutil.cpu_percent(interval=None)
        if usage < HOST_BUSY_CPU_PERCENT:
            if index:
                logger.info(f'[重启] 主机 CPU 已回落到 {usage:.0f}%，继续重启游戏')
            return True
        if index == 0:
            logger.warning(
                f'[重启] 主机 CPU 占用 {usage:.0f}%，'
                f'最多等待 {HOST_BUSY_MAX_CHECKS * HOST_BUSY_CHECK_SECONDS} 秒再重启游戏'
            )
    logger.warning('[重启] 主机持续繁忙，不再等待，继续重启游戏')
    return False
