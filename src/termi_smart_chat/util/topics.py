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


def group_topic(prefix: str, group_uuid: str) -> str:
    return f"{prefix}/g/{group_uuid}"


def user_uuid_of_presence(topic: str) -> str | None:
    parts = topic.split("/")
    if len(parts) >= 4 and parts[-1] == "presence" and parts[-3] == "u":
        return parts[-2]
    return None


def direct_session_uuid(uuid_a: str, uuid_b: str) -> str:
    return new_uuid5(TSC_NAMESPACE, "/".join(sorted([uuid_a, uuid_b])))


def bot_uuid(host_uuid: str, bot_name: str) -> str:
    return new_uuid5(TSC_NAMESPACE, f"{host_uuid}/{bot_name}")
