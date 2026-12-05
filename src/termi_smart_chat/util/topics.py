import uuid

from termi_smart_chat.util.id_generator import new_uuid5

TSC_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_DNS, "termi-smart-chat")


def inbox_topic(prefix: str, user_uuid: str) -> str:
    return f"{prefix}/u/{user_uuid}/inbox"


def presence_topic(prefix: str, user_uuid: str) -> str:
    return f"{prefix}/u/{user_uuid}/presence"


def presence_topic_of_inbox(inbox: str) -> str:
    """对方的 presence Topic 与其 inbox 同前缀。"""
    head, sep, last = inbox.rpartition("/")
    if not sep or last != "inbox":
        raise ValueError(f"invalid inbox topic: {inbox}")
    return f"{head}/presence"


def contact_control_topic(prefix: str, recipient_uuid: str, sender_uuid: str) -> str:
    """逐发送方隔离的联系人控制 Topic，允许使用 retain 投递离线删除指令。"""
    return f"{prefix}/u/{recipient_uuid}/contact/{sender_uuid}"


def contact_control_topic_of_inbox(inbox: str, sender_uuid: str) -> str:
    """从对方的 inbox Topic 派生发往对方的联系人控制 Topic。"""
    head, sep, last = inbox.rpartition("/")
    if not sep or last != "inbox":
        raise ValueError(f"invalid inbox topic: {inbox}")
    return f"{head}/contact/{sender_uuid}"


def contact_control_subscription(prefix: str, user_uuid: str) -> str:
    """本机订阅所有联系人发来的控制消息通配符 Topic。"""
    return f"{prefix}/u/{user_uuid}/contact/+"


def sender_uuid_of_contact_control(topic: str, prefix: str, recipient_uuid: str) -> str | None:
    """校验 Topic 属于本机的联系人控制槽位，并返回发送方 UUID。"""
    head = f"{prefix}/u/{recipient_uuid}/contact/"
    if not topic.startswith(head):
        return None
    sender_uuid = topic[len(head):]
    if not sender_uuid or "/" in sender_uuid or any(ch in sender_uuid for ch in "+#"):
        return None
    return sender_uuid


def is_contact_control_topic(topic: str) -> bool:
    """判断 Topic 是否符合 `{prefix}/u/{recipient}/contact/{sender}` 联系人控制格式。"""
    if any(ch in topic for ch in "+#"):
        return False
    parts = topic.split("/")
    return len(parts) >= 5 and parts[-4] == "u" and parts[-2] == "contact" and bool(parts[-3]) and bool(parts[-1])


def is_retain_allowed(topic: str) -> bool:
    """仅允许 presence、群公告及联系人控制 Topic 使用 MQTT retain。"""
    if any(ch in topic for ch in "+#"):
        return False
    return topic.endswith(("/presence", "/announcement")) or is_contact_control_topic(topic)


def group_topic(prefix: str, group_uuid: str) -> str:
    return f"{prefix}/g/{group_uuid}"


def user_uuid_of_presence(topic: str) -> str | None:
    parts = topic.split("/")
    if len(parts) >= 4 and parts[-1] == "presence" and parts[-3] == "u":
        return parts[-2]
    return None


def topic_prefix_of_presence(topic: str) -> str | None:
    parts = topic.split("/")
    if len(parts) >= 4 and parts[-1] == "presence" and parts[-3] == "u" and parts[0]:
        return "/".join(parts[:-3])
    return None


def direct_session_uuid(uuid_a: str, uuid_b: str) -> str:
    return new_uuid5(TSC_NAMESPACE, "/".join(sorted([uuid_a, uuid_b])))


def bot_uuid(host_uuid: str, bot_name: str) -> str:
    return new_uuid5(TSC_NAMESPACE, f"{host_uuid}/{bot_name}")
