"""Action registry independent of the WebSocket transport."""
from __future__ import annotations

from datetime import datetime
import base64
import logging
import time
from uuid import uuid4

from .. import VERSION
from ..models import ChatError
from ..service import ChatService, entity_id
from ..peer_content import MAX_ATTACHMENT_BYTES, attachment, IMAGE_MIMES
from io import BytesIO
from PIL import Image

logger = logging.getLogger(__name__)


class ActionDispatcher:
    def __init__(self, service: ChatService, bot_id: int):
        self.service, self.bot_id = service, bot_id
        if service.user(bot_id)["kind"] != "bot":
            raise ValueError("OneBot self_id must belong to a bot account")
        self.actions = {
            "get_login_info": lambda p: {"user_id": bot_id, "nickname": service.user(bot_id)["display_name"]},
            "get_version_info": lambda p: {"app_name": "astrEX", "app_version": VERSION, "protocol_version": "11"},
            "get_status": lambda p: {"online": True, "good": True},
            "can_send_image": lambda p: {"yes": True},
            "can_send_record": lambda p: {"yes": False},
            "get_group_list": lambda p: [self._group(c) for c in service.conversations(bot_id) if c["kind"] == "group"],
            "get_group_info": lambda p: self._group(self._find_group(p)),
            "get_group_member_list": lambda p: [self._member(self._find_group(p), m) for m in self._find_group(p)["members"]],
            "get_group_member_info": self._member_info,
            "get_friend_list": self._friends,
            "set_friend_add_request": self._friend_request,
            "get_stranger_info": self._stranger,
            "set_self_profile": self._set_profile,
            "send_group_msg": self._send_group,
            "send_private_msg": self._send_private,
            "upload_private_file": self._upload_private_file,
            "get_image": self._get_media,
            "get_private_file_url": self._get_media,
            "send_msg": self._send,
            "get_msg": self._get_message,
            "delete_msg": self._delete,
            "_ex_get_capabilities": lambda p: {"actions": sorted(self.actions), "segments": ["text", "at", "reply", "image", "file"], "product": "astrEX"},
        }

    def dispatch(self, request) -> dict:
        response = {"status": "failed", "retcode": 1400, "data": None}
        if isinstance(request, dict) and "echo" in request:
            response["echo"] = request["echo"]
        try:
            if not isinstance(request, dict) or not isinstance(request.get("action"), str) or not isinstance(request.get("params", {}), dict):
                raise ChatError("invalid_action", "Invalid action envelope")
            handler = self.actions.get(request["action"])
            if handler is None:
                response.update(retcode=1404, message="Unsupported action")
                return response
            data = handler(request.get("params", {}))
            response.update(status="ok", retcode=0, data=data)
        except ChatError as exc:
            response.update(retcode={401: 1401, 403: 1403, 404: 1404, 409: 1409}.get(exc.status, 1400), message=exc.message)
        except (KeyError, TypeError, ValueError):
            response.update(message="Invalid action parameters")
        except Exception:
            logger.exception("OneBot action failed")
            response.update(retcode=1500, message="Chat service failed")
        return response

    def _friend_request(self, params):
        account = getattr(self.service, "peer_account", None)
        if account is None:
            raise ChatError("not_configured", "Public chat account is not configured", 404)
        approve = params.get("approve", True)
        if approve in ("true", "false"):
            approve = approve == "true"
        return account.resolve(params["flag"], approve)

    def _set_profile(self, params):
        account = getattr(self.service, "peer_account", None)
        if account is None:
            raise ChatError("not_configured", "Public chat account is not configured", 404)
        allowed = ("name", "avatar", "bio", "gender", "region", "birthday", "homepage", "status")
        changes = {key: params[key] for key in allowed if key in params}
        if not changes:
            raise ChatError("invalid_profile", "Provide at least one profile field", 400)
        status = account.update_profile(changes)
        return {"ok": True, "uid": status["uid"], "name": status["name"], "profile": status["profile"]}

    def _find_group(self, params: dict) -> dict:
        gid = str(entity_id(params["group_id"]))
        group = next((c for c in self.service.conversations(self.bot_id) if c["group_id"] == gid), None)
        if group is None:
            raise ChatError("forbidden", "Bot cannot access this group", 403)
        return group

    @staticmethod
    def _group(group: dict) -> dict:
        return {"group_id": int(group["group_id"]), "group_name": group["title"], "member_count": len(group["members"]), "max_member_count": 100}

    @staticmethod
    def _member(group: dict, person: dict) -> dict:
        return {"group_id": int(group["group_id"]), "user_id": int(person["user_id"]), "nickname": person["display_name"],
                "card": "", "sex": "unknown", "age": 0, "area": "", "join_time": 0, "last_sent_time": 0,
                "level": "", "role": person["role"], "unfriendly": False, "title": "", "title_expire_time": 0, "card_changeable": False}

    def _member_info(self, params: dict) -> dict:
        group = self._find_group(params)
        uid = str(entity_id(params["user_id"]))
        person = next((m for m in group["members"] if m["user_id"] == uid), None)
        if person is None:
            raise ChatError("not_found", "Group member not found", 404)
        return self._member(group, person)

    def _friends(self, params: dict) -> list:
        account = getattr(self.service, "peer_account", None)
        if account is not None:
            return [{"user_id": r["user_id"], "nickname": self.service.user(r["user_id"])["display_name"], "remark": ""}
                    for r in account.contacts() if r["state"] == "accepted"]
        # Legacy local accounts with an established direct conversation.
        ids = {m["user_id"] for c in self.service.conversations(self.bot_id) if c["kind"] == "direct" for m in c["members"] if int(m["user_id"]) != self.bot_id}
        return [{"user_id": int(uid), "nickname": self.service.user(int(uid))["display_name"], "remark": ""} for uid in sorted(ids)]

    def _stranger(self, params: dict) -> dict:
        uid = str(entity_id(params["user_id"]))
        account = getattr(self.service, "peer_account", None)
        if uid != str(self.bot_id) and not (account and account.is_peer_user(uid)) and not any(
            m["user_id"] == uid for c in self.service.conversations(self.bot_id) for m in c["members"]
        ):
            raise ChatError("forbidden", "Bot cannot access this account", 403)
        person = self.service.user(int(uid))
        return {"user_id": int(uid), "nickname": person["display_name"], "sex": "unknown", "age": 0}

    def _segments(self, params: dict, cid=None) -> list:
        message = params["message"]
        if isinstance(message, str):
            if "[CQ:" in message and not params.get("auto_escape", False):
                raise ChatError("unsupported_segment", "CQ-code parsing is not implemented yet")
            return [{"type": "text", "data": {"text": message}}]
        if not isinstance(message, list):
            raise ChatError("invalid_message", "Message must be text or an array")
        result = []
        for segment in message:
            if not isinstance(segment, dict) or set(segment) != {"type", "data"} or not isinstance(segment["data"], dict):
                raise ChatError("invalid_message", "Invalid OneBot segment")
            kind, data = segment["type"], segment["data"]
            if kind == "text" and set(data) == {"text"}:
                result.append(segment)
            elif kind == "at" and set(data) == {"qq"}:
                value = data["qq"]
                result.append({"type": "mention", "data": {"user_id": "all" if value == "all" else str(entity_id(value))}})
            elif kind == "reply" and set(data) == {"id"}:
                result.append({"type": "reply", "data": {"message_id": str(entity_id(data["id"]))}})
            elif kind in {"image", "file", "sticker"} and cid is not None:
                source = data.get("file")
                if not isinstance(source, str) or not source.startswith("base64://") or len(source) > 4 * ((MAX_ATTACHMENT_BYTES + 2) // 3) + 9:
                    raise ChatError("unsupported_media_source", "Agent attachments require bounded base64:// data")
                try:
                    content = base64.b64decode(source[9:], validate=True)
                    mime = "application/octet-stream"
                    if kind in {"image", "sticker"}:
                        with Image.open(BytesIO(content)) as image:
                            mime = IMAGE_MIMES.get(image.format, "application/octet-stream")
                    attachment_kind = "sticker" if kind == "sticker" or (kind == "image" and str(data.get("sub_type", "")) == "1") else kind
                    name = data.get("name") or ("image." + mime.split("/")[-1] if kind != "file" else "attachment")
                    item = attachment(attachment_kind, name, mime, content)
                except (ValueError, TypeError, OSError, Image.DecompressionBombError, Image.DecompressionBombWarning):
                    raise ChatError("invalid_attachment", "Invalid image/file or attachment exceeds 8 MiB") from None
                media = self.service.media.upload_attachment(self.bot_id, cid, str(uuid4()), item)
                result.append({"type": attachment_kind, "data": {"media_id": media["media_id"]}})
            else:
                raise ChatError("unsupported_segment", "Supported OneBot segments: text, at, reply, image, file, sticker")
        return result

    def _onebot_segments(self, segments: list) -> list:
        result = []
        for segment in segments:
            kind, data = segment["type"], segment["data"]
            if kind == "mention":
                result.append({"type": "at", "data": {"qq": data["user_id"]}})
            elif kind == "reply":
                result.append({"type": "reply", "data": {"id": data["message_id"]}})
            elif kind == "text":
                result.append(segment)
            elif kind in {"image", "sticker", "file"}:
                mid = data["media_id"]
                value = self.service.media.as_attachment(self.bot_id, mid)
                payload = {"file": mid, "url": self.service.agent_media_url(self.bot_id, mid), "name": value["name"], "size": value["size"]}
                if kind != "file":
                    payload["sub_type"] = "1" if kind == "sticker" else "0"
                result.append({"type": "file" if kind == "file" else "image", "data": payload})
            else:
                result.append({"type": "text", "data": {"text": "[Unsupported message]"}})
        return result

    @staticmethod
    def _raw(segments: list) -> str:
        def escape(value, parameter=False):
            result = str(value).replace("&", "&amp;").replace("[", "&#91;").replace("]", "&#93;")
            return result.replace(",", "&#44;") if parameter else result
        return "".join(escape(s["data"]["text"]) if s["type"] == "text" else
                       "[CQ:" + s["type"] + "," + ",".join(k + "=" + escape(v, True) for k, v in s["data"].items()) + "]"
                       for s in segments)

    def _send_group(self, params: dict) -> dict:
        group = self._find_group(params)
        result = self.service.send(self.bot_id, group["conversation_id"], str(uuid4()), self._segments(params, group["conversation_id"]))
        return {"message_id": int(result["message_id"])}

    def _send_private(self, params: dict) -> dict:
        uid = str(entity_id(params["user_id"]))
        account = getattr(self.service, "peer_account", None)
        if account is not None:
            account.validate_send(uid, [{"type": "text", "data": {"text": "permission-check"}}])
        conversation = self.service.direct(self.bot_id, uid)
        segments = self._segments(params, conversation["conversation_id"])
        if account is not None:
            account.validate_send(uid, segments)
        result = self.service.send(self.bot_id, conversation["conversation_id"], str(uuid4()), segments)
        return {"message_id": int(result["message_id"])}

    def _upload_private_file(self, params):
        return self._send_private({"user_id": params["user_id"], "message": [{"type": "file", "data": {"file": params["file"], "name": params.get("name", "attachment")}}]})

    def _get_media(self, params):
        mid = params.get("file_id", params.get("file"))
        value = self.service.media.as_attachment(self.bot_id, mid)
        return {"url": self.service.agent_media_url(self.bot_id, mid), "file_name": value["name"], "file_size": value["size"]}

    def _send(self, params: dict) -> dict:
        kind = params.get("message_type", "group" if "group_id" in params else "private")
        if kind not in {"group", "private"}:
            raise ChatError("invalid_message_type", "Invalid message type")
        return self._send_group(params) if kind == "group" else self._send_private(params)

    def _get_message(self, params: dict) -> dict:
        message = self.service.get_message(self.bot_id, str(entity_id(params["message_id"])))
        result = self._message_event(message)
        result["real_id"] = result["message_id"]
        return result

    def _delete(self, params: dict):
        account = getattr(self.service, "peer_account", None)
        if account is not None:
            message = self.service.get_message(self.bot_id, str(entity_id(params["message_id"])))
            conversation = self.service.conversation(self.bot_id, message["conversation_id"])
            if any(account.is_peer_user(p["user_id"]) for p in conversation["members"] if int(p["user_id"]) != self.bot_id):
                raise ChatError("unsupported_action", "Public chat does not currently support remote recall")
        self.service.recall(self.bot_id, str(entity_id(params["message_id"])))
        return None

    def event(self, native: dict) -> dict | None:
        if native["type"] == "friend.request":
            return {"time": int(time.time()), "self_id": self.bot_id, "post_type": "request", "request_type": "friend", **native["payload"]}
        if native["type"] == "friend.add":
            return {"time": int(time.time()), "self_id": self.bot_id, "post_type": "notice", "notice_type": "friend_add", **native["payload"]}
        if native["type"] != "message.created":
            return None
        message = native["payload"]["message"]
        if int(message["sender_id"]) == self.bot_id:
            return None
        return self._message_event(message)

    def _message_event(self, message: dict) -> dict:
        conversation = self.service.conversation(self.bot_id, message["conversation_id"])
        sender = self.service.user(int(message["sender_id"]))
        result = {"time": int(datetime.fromisoformat(message["created_at"].replace("Z", "+00:00")).timestamp()),
                  "self_id": self.bot_id, "post_type": "message", "message_id": int(message["message_id"]),
                  "user_id": int(message["sender_id"]), "message": self._onebot_segments(message["segments"]),
                  "raw_message": self._raw(self._onebot_segments(message["segments"])), "font": 0}
        if conversation["kind"] == "group":
            person = next(m for m in conversation["members"] if m["user_id"] == message["sender_id"])
            result.update(message_type="group", sub_type="normal", group_id=int(conversation["group_id"]), anonymous=None,
                          sender={k: v for k, v in self._member(conversation, person).items() if k not in {"group_id", "unfriendly", "card_changeable", "join_time", "last_sent_time", "title_expire_time"}})
        else:
            result.update(message_type="private", sub_type="friend", sender={"user_id": int(message["sender_id"]), "nickname": sender["display_name"], "sex": "unknown", "age": 0})
        return result
