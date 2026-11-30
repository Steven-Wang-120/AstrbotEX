"""Authenticated OneBot network CRUD, called only after EX management authorization."""
from __future__ import annotations

from ..models import ChatError


def handle_http(handler):
    lifecycle = getattr(handler.server, 'chat_lifecycle', None)
    network = getattr(lifecycle, 'connector', None)
    if network is None:
        handler._send_json({'error': 'chat_listener_disabled', 'message': '聊天服务未启用'}, 503)
        return
    if handler.command == 'GET':
        handler._send_json(network.status())
        return
    try:
        length = int(handler.headers.get('Content-Length', '0'))
        if not 0 < length <= 65536:
            handler.close_connection = True
            handler._send_json({'error': 'invalid_request', 'message': '协议配置请求大小无效'}, 400)
            return
        value = network.change(handler._read_json())
        handler._send_json(value)
    except ChatError as exc:
        handler._send_json({'error': exc.code, 'message': exc.message}, exc.status)
    except (ValueError, TypeError, KeyError, UnicodeError):
        handler._send_json({'error': 'invalid_request', 'message': '协议配置无效'}, 400)
    except TimeoutError:
        handler._send_json({'error': 'operation_timeout', 'message': '操作超时，请刷新协议端状态'}, 503)
