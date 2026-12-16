from datetime import datetime

from module.statistics.daily_summary_health import summarize_log_lines

LINES = """\
2026-12-15 06:59:59.000 | ERROR | [错误] 窗口外的报错
2026-12-15 07:00:01.100 | INFO | [AzurPilot] 调度器: 开始任务 `Restart`
2026-12-15 07:05:00.200 | ERROR | [错误] 游戏状态无法推进
2026-12-15 07:05:08.300 | ERROR | [LLM] LLM 分析调用失败: Connection error.
2026-12-15 07:05:09.000 | CRITICAL | [UI] 吐槽文案
2026-12-15 07:51:48.975 | INFO | [设备-控制] 点击 ( 792,  518) @ POPUP_CONFIRM_IGNORE_LOW_EMOTION
2026-12-15 07:52:00.000 | INFO | [AzurPilot] 等待直到 2026-12-15 10:00:00 执行任务 `Commission`
2026-12-15 10:00:01.000 | INFO | [AzurPilot] 调度器: 开始任务 `Commission`
2026-12-15 10:30:00.000 | ERROR | [错误] 游戏状态无法推进
2026-12-15 12:45:00.000 | INFO | 手动停止收尾
  traceback 续行不带时间戳
""".splitlines()


def test_counts_anomalies_inside_window_and_skips_scheduled_waits():
    health = summarize_log_lines(LINES, datetime(2026, 12, 15, 7), datetime(2026, 12, 16, 7))

    assert health['error_count'] == 2
    assert health['top_errors'] == [{'message': '[错误] 游戏状态无法推进', 'count': 2, 'last_at': '10:30'}]
    assert health['game_restart_times'] == ['07:00']
    assert health['low_emotion_sorties'] == 1
    assert health['low_emotion_first'] == health['low_emotion_last'] == '07:51'
    assert health['manual_stop_times'] == ['12:45']
    # 07:52→10:00 是调度器主动等待，不算停摆；10:30→12:45 没有等待记录，算停摆。
    assert health['silent_gaps'] == [{'from': '10:30', 'to': '12:45', 'minutes': 135}]
