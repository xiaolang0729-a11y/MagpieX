"""Assertions for the single-message production reply format."""

import re


def timed_body(message):
    assert message.count("⏱ 本次任务耗时") == 1
    body, separator, duration = message.partition("\n\n⏱ 本次任务耗时 ")
    assert separator and re.fullmatch(r"[0-9]+\.[0-9] 秒", duration)
    return body


def timed_reply(item):
    context, message = item
    return context, timed_body(message)


def timed_replies(sent):
    return [timed_reply(item) for item in sent]
