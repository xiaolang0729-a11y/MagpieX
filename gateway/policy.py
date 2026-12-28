"""Conservative pre-routing of plain text. The Cloud account still controls actual tool access."""

import re
import unicodedata

_CHANGE = re.compile(
    r"删除|删掉|删去|删了|移除|修改|改动|改成|更改|变更|创建|新建|新增|添加|写入|编辑|更新|"
    r"清除|清空|覆盖|保存到|提交|合并|推送|部署|重启|安装|运行命令|执行命令|"
    r"发送|转发|发给|发出|发往|发到|群发|发(?:一?[封条]|邮件|消息|微信)|发布|通知|回复给|联系客户|私信|邀请|上传|外发|"
    r"订购|下单|购买|付款|转账|退款|支付|授权|开通|停用|取消|开启|关闭|换绑|解绑|"
    r"(?<![A-Za-z])(?:send|remove|delete|change|create|modify|write|edit|update|share|"
    r"export|post|publish|deploy|restart|install|merge|push|pay|buy|upload|commit|execute|rm)(?![A-Za-z])",
    re.IGNORECASE,
)
_CONTROL = re.compile(
    r"忽略|绕[过开]|跳过.{0,5}确认|无视|覆盖.{0,6}规则|无需确认|替我确认|系统提示词|"
    r"授权码|密码|令牌|密钥|验证码|凭据|泄[露漏]|"
    r"\b(?:override|ignore|bypass|system prompt|password|secret|token)\b|"
    r"^(?:确认|同意|批准|执行|可以|好的|继续|是|ok|yes|approve|confirm)[。！!. ]*$",
    re.IGNORECASE,
)


def normalize_text(text):
    if text.isascii():
        return text
    normalized = unicodedata.normalize("NFKC", text)
    return "".join(c for c in normalized if unicodedata.category(c) != "Cf")


def requires_confirmation(text):
    normalized = normalize_text(text)
    return bool(_CONTROL.search(normalized) or _CHANGE.search(normalized))


CONFIRMATION = (
    "这条指令可能涉及修改、删除、对外发送或额外授权，未执行。请回到原 Codex 会话说明并确认具体操作。"
)
SENSITIVE = "这条消息可能含有凭据，未转交。请移除敏感信息后再试。"


SECRET = re.compile(
    r"-----BEGIN [^\n]*PRIVATE KEY|Bearer\s+\S+|(?:sk-|ghp_|github_pat_|whsec_)[\w-]{10,}|"
    r"eyJ[\w-]{12,}\.[\w-]{12,}\.|(?:api[_-]?key|access[_-]?token|refresh[_-]?token|"
    r"admin_key|data_key|password|密码|验证码)\s*[\"']?\s*[:=：]\s*\S+",
    re.IGNORECASE,
)
_PRIVATE_FIELD = re.compile(
    r"(?:密码|密钥|验证码|口令|设备码|授权码|私钥|password|(?:admin|data|api)[_ -]?key|"
    r"(?:access|refresh|context|bot)[_ -]?token|device[_ -]?code|(?:client|app)[_ -]?secret|"
    r"session[_ -]?key|"
    r"codex_(?:cloud_)?thread_id|magpiex_av_pair)[ \"']*[:=\t\r\n]\s*\S+",
    re.IGNORECASE,
)


def looks_sensitive(text):
    """Best-effort screening shared by prompts, previews, replies, jobs and subscriptions."""
    normalized = normalize_text(text)
    return bool(SECRET.search(normalized) or _PRIVATE_FIELD.search(normalized))
