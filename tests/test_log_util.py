"""log_util：Lark SDK 的日志落盘前抹掉长连接凭证。"""

import logging

import pytest

import log_util

URL = (
    "wss://msg-frontier.example/ws/v2?fpid=493&aid=552564&device_id=7724381857316948927"
    "&access_key=df97b04f486d129989e1b6b67b2c2c91&service_id=33554678&ticket=1e9fbec6-dc71-43cc-9d8c-0123456789ab"
)


@pytest.fixture
def sdk_log():
    """SDK 那个 logger，带一个收记录的 handler；用完把过滤器和 handler 都摘掉。"""
    logger = logging.getLogger("Lark")
    lines: list[str] = []

    class Collect(logging.Handler):
        def emit(self, record):
            lines.append(record.getMessage())

    handler = Collect()
    before, level = list(logger.filters), logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    yield logger, lines
    logger.removeHandler(handler)
    logger.setLevel(level)
    for f in list(logger.filters):
        if f not in before:
            logger.removeFilter(f)


def test_connection_secrets_are_masked_and_the_rest_is_kept(sdk_log):
    logger, lines = sdk_log
    log_util.install_lark_log_redaction()
    logger.info(f"connected to {URL} [conn_id=7724381857316948927]")
    logger.info(f"disconnected to {URL}")
    assert len(lines) == 2
    for line in lines:
        assert "df97b04f486d129989e1b6b67b2c2c91" not in line
        assert "1e9fbec6" not in line
        assert "access_key=***&service_id=33554678&ticket=***" in line
        assert "device_id=7724381857316948927" in line
    assert lines[0].endswith("[conn_id=7724381857316948927]")


def test_without_the_filter_the_secret_would_be_logged(sdk_log):
    """对照：不装过滤器时凭证原样进日志，确认上一条测到了点上。"""
    logger, lines = sdk_log
    logger.info(f"connected to {URL}")
    assert "df97b04f486d129989e1b6b67b2c2c91" in lines[0]


def test_other_lines_and_percent_args_pass_through(sdk_log):
    logger, lines = sdk_log
    log_util.install_lark_log_redaction()
    logger.info("trying to reconnect for the %s time", "1st")
    logger.error("receive message loop exit, err: no close frame received or sent [conn_id=1]")
    logger.warning("ticket=%s rejected", "abc123")
    assert lines == [
        "trying to reconnect for the 1st time",
        "receive message loop exit, err: no close frame received or sent [conn_id=1]",
        "ticket=*** rejected",
    ]


def test_installing_twice_adds_one_filter(sdk_log):
    logger, _ = sdk_log
    log_util.install_lark_log_redaction()
    log_util.install_lark_log_redaction()
    assert sum(isinstance(f, log_util._RedactWsSecrets) for f in logger.filters) == 1


def test_a_record_that_cannot_be_formatted_is_left_to_logging(sdk_log):
    """参数个数对不上时 getMessage 会抛；过滤器不能把这条日志吞掉。"""
    logger, _ = sdk_log
    log_util.install_lark_log_redaction()
    record = logger.makeRecord("Lark", logging.INFO, __file__, 1, "%s %s", ("only-one",), None)
    assert log_util._RedactWsSecrets().filter(record) is True
    assert record.args == ("only-one",)


def test_redact_helper():
    assert log_util.redact_ws_secrets("a?access_key=K&x=1&ticket=T] tail") == "a?access_key=***&x=1&ticket=***] tail"
    assert log_util.redact_ws_secrets("no secrets here") == "no secrets here"
    assert log_util.redact_ws_secrets("my_ticket=5 xaccess_key=1") == "my_ticket=5 xaccess_key=1"
