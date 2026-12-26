"""Notification settings tests and WeCom webhook routes."""

from __future__ import annotations

from dataclasses import dataclass

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import Response

from ..dependencies import ControllerServices
from ..notifications import NOTIFICATION_EVENTS
from ..wechat import parse_xml_payload, wechat_decrypt_message, wechat_signature
from .commands import WeChatCommands
from .delivery import NotificationDelivery, send_test_notification, send_test_notification_channel
from .wechat_client import WeChatClient, create_wechat_work_menu, send_wechat_work_text, wechat_work_configured


@dataclass
class NotificationAPI:
    services: ControllerServices
    delivery: NotificationDelivery
    wechat_client: WeChatClient
    commands: WeChatCommands

    def api_notification_events(self) -> dict[str, object]:
        return {"events": list(NOTIFICATION_EVENTS)}

    def api_test_notification(self, channel: str) -> dict[str, object]:
        settings_data = self.services.system_settings().get()
        result = send_test_notification(channel, settings_data.get("notifications", {}))
        self.services.log("info" if result.get("status") == "ok" else "error", "notification", "测试通知通道", {"channel": channel, **result})
        return result

    async def api_test_notification_payload(self, request: Request) -> dict[str, object]:
        payload = await request.json()
        if not isinstance(payload, dict) or not isinstance(payload.get("channel"), dict):
            raise HTTPException(status_code=400, detail="通知通道格式不正确")
        result = send_test_notification_channel(payload["channel"])
        self.services.log(
            "info" if result.get("status") == "ok" else "error",
            "notification",
            "测试通知通道",
            {"channel": payload["channel"].get("type", ""), **result},
        )
        return result

    async def api_wechat_work_test_suite(self, request: Request) -> dict[str, object]:
        payload = await request.json()
        channel = payload.get("channel") if isinstance(payload, dict) else None
        if not isinstance(channel, dict):
            saved_channel = self.wechat_client.first_wechat_work_channel()
            if not saved_channel:
                raise HTTPException(status_code=400, detail="未找到已启用的企业微信通知通道")
            channel = saved_channel
        result = self.delivery.send_wechat_work_test_suite(channel)
        self.services.log(
            "info" if result.get("status") == "ok" else "error",
            "notification",
            "企业微信三类测试通知",
            {"channel": channel.get("id") or channel.get("type") or "", **result},
        )
        return result

    async def api_create_wechat_menu(self, request: Request) -> dict[str, object]:
        payload = await request.json()
        channel = payload.get("channel") if isinstance(payload, dict) else None
        if isinstance(channel, dict):
            config = channel.get("config") if isinstance(channel.get("config"), dict) else channel
        else:
            saved_channel = self.wechat_client.first_wechat_work_channel()
            if not saved_channel:
                raise HTTPException(status_code=400, detail="未找到已启用的企业微信通知通道")
            config = saved_channel.get("config") if isinstance(saved_channel.get("config"), dict) else {}
        if not wechat_work_configured(config):
            raise HTTPException(status_code=400, detail="未配置企业微信 CorpID、Secret 或应用 ID")
        return create_wechat_work_menu(config)

    def api_wechat_verify(
        self,
        msg_signature: str = "",
        timestamp: str = "",
        nonce: str = "",
        echostr: str = "",
    ) -> Response:
        channel = self.wechat_client.first_wechat_work_channel(callback=True)
        if not channel:
            raise HTTPException(status_code=400, detail="未配置已启用的企业微信回调通道")
        config = channel.get("config") if isinstance(channel.get("config"), dict) else {}
        token = str(config.get("token") or "")
        if wechat_signature(token, timestamp, nonce, echostr) != msg_signature:
            raise HTTPException(status_code=403, detail="企业微信回调签名校验失败")
        plain = wechat_decrypt_message(config, echostr)
        return Response(plain, media_type="text/plain")

    async def api_wechat_message(
        self,
        request: Request,
        msg_signature: str = "",
        timestamp: str = "",
        nonce: str = "",
    ) -> Response:
        channel = self.wechat_client.first_wechat_work_channel(callback=True)
        if not channel:
            raise HTTPException(status_code=400, detail="未配置已启用的企业微信回调通道")
        config = channel.get("config") if isinstance(channel.get("config"), dict) else {}
        body = (await request.body()).decode("utf-8", errors="ignore")
        try:
            encrypted = parse_xml_payload(body).get("Encrypt", "")
            if not encrypted:
                raise RuntimeError("企业微信回调缺少 Encrypt")
            if wechat_signature(str(config.get("token") or ""), timestamp, nonce, encrypted) != msg_signature:
                raise RuntimeError("企业微信回调签名校验失败")
            payload = parse_xml_payload(wechat_decrypt_message(config, encrypted))
            reply = self.commands.process_wechat_callback_message(config, payload)
            user_id = payload.get("FromUserName") or str(config.get("touser") or "")
            if str(reply or "").strip():
                send_wechat_work_text(config, user_id, reply)
            self.services.log("info", "wechat", "企业微信消息已处理", {"user_id": user_id, "msg_type": payload.get("MsgType", ""), "reply": reply[:160]})
        except Exception as exc:
            self.services.log("error", "wechat", "企业微信消息处理失败", {"error": str(exc)})
        return Response("success", media_type="text/plain")

    def register_routes(self, app: FastAPI) -> None:
        app.add_api_route("/api/notifications/events", self.api_notification_events, methods=["GET"])
        app.add_api_route("/api/notifications/test/{channel}", self.api_test_notification, methods=["POST"])
        app.add_api_route("/api/notifications/test", self.api_test_notification_payload, methods=["POST"])
        app.add_api_route("/api/notifications/wechat-work/test-suite", self.api_wechat_work_test_suite, methods=["POST"])
        app.add_api_route("/api/wechat/menu", self.api_create_wechat_menu, methods=["POST"])
        app.add_api_route("/api/v1/message", self.api_wechat_verify, methods=["GET"])
        app.add_api_route("/api/v1/message", self.api_wechat_message, methods=["POST"])
