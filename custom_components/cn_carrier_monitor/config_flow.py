"""Config flow for 中国运营商话费监控.

每个配置条目对应一个号码（多账号 = 多条目）。按运营商分步：
- 电信: 服务密码登录（登录即校验，token 持久化）
- 联通: 服务密码（App 协议）或小程序 openid 导入
- 移动: 短信验证码 / 服务密码 / Cookie 导入
- 广电: 浏览器会话导入（粘贴 qryUserRes 请求的 cURL 或 URL+Cookie）
"""

from __future__ import annotations

import logging

import aiohttp
import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import (
    BroadnetClient,
    CarrierAuthError,
    CarrierError,
    MobileClient,
    TelecomClient,
    UnicomClient,
    UnicomCookieClient,
    UnicomOpenIdClient,
    async_send_sms_code,
)
from .const import (
    AUTH_BROADNET_SESSION,
    AUTH_MOBILE_COOKIE,
    AUTH_MOBILE_NATIVE,
    AUTH_MOBILE_PASSWORD,
    AUTH_MOBILE_SMS,
    AUTH_TELECOM_PASSWORD,
    AUTH_TELECOM_SMS,
    AUTH_UNICOM_COOKIE,
    AUTH_UNICOM_OPENID,
    AUTH_UNICOM_PASSWORD,
    AUTH_UNICOM_SMS,
    CARRIER_BROADNET,
    CARRIER_LABELS,
    CARRIER_MOBILE,
    CARRIER_TELECOM,
    CARRIER_UNICOM,
    CONF_APP_ID,
    CONF_AUTH_MODE,
    CONF_CARRIER,
    CONF_CITY_CODE,
    CONF_COOKIES,
    CONF_DEVICE_ID,
    CONF_INTERVAL,
    CONF_OPENID,
    CONF_PASSWORD,
    CONF_PHONE,
    CONF_PROVINCE_CODE,
    CONF_TOKEN,
    CONF_USE_NATIVE,
    DATA_SMS_STATE,
    DEFAULT_INTERVAL,
    DOMAIN,
)
from .net import build_connector

_LOGGER = logging.getLogger(__name__)

PHONE_RE = r"^1[3-9]\d{9}$"

# HA 2025.8 起 OptionsFlowWithConfigEntry 被标记弃用，后续版本会移除；
# 条件基类让同一份代码在新旧 HA 上都能实例化。
_OptionsFlowBase = getattr(
    config_entries, "OptionsFlowWithConfigEntry", config_entries.OptionsFlow
)


def _phone_schema(default: str = "") -> dict:
    return {
        vol.Required(CONF_PHONE, default=default): vol.All(str, vol.Match(PHONE_RE)),
    }


def _interval_schema(default: int = DEFAULT_INTERVAL) -> dict:
    return {
        vol.Optional(CONF_INTERVAL, default=default): vol.All(
            vol.Coerce(int), vol.Range(min=5, max=1440)
        ),
    }


def _entry_title(carrier: str, phone: str) -> str:
    masked = f"{phone[:3]}****{phone[7:]}" if len(phone) == 11 else (phone or "未绑定")
    return f"{CARRIER_LABELS.get(carrier, carrier)} {masked}"


class ChinaCarrierMonitorConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle the config flow."""

    VERSION = 1

    def __init__(self) -> None:
        self._carrier: str | None = None
        self._phone: str = ""
        self._sms_sent = False
        self._shared_session = None
        self._reauth_entry: config_entries.ConfigEntry | None = None

    def _session(self):
        if self._shared_session is None:
            self._shared_session = async_get_clientsession(self.hass)
        return self._shared_session

    # ------------------------------------------------------------------ user

    async def async_step_user(self, user_input=None):
        # REST/UI 直接以 source=reauth 发起的流程不会经过 async_step_reauth，
        # 从 flow context 里补解析目标条目
        if (
            self._reauth_entry is None
            and self.context.get("source") == "reauth"
            and self.context.get("entry_id")
        ):
            self._reauth_entry = self.hass.config_entries.async_get_entry(
                self.context["entry_id"]
            )
        if self._reauth_entry is not None:
            entry = self._reauth_entry
            self._carrier = entry.data[CONF_CARRIER]
            self._phone = entry.data.get(CONF_PHONE, "")
            mode = entry.data.get(CONF_AUTH_MODE, "")
            # 电信短信模式 reauth：手机号已知 → 自动发码直达输码步
            if (
                self._carrier == CARRIER_TELECOM
                and entry.data.get(CONF_AUTH_MODE) == AUTH_TELECOM_SMS
                and entry.data.get(CONF_PHONE)
            ):
                self._sms_sent = False
                session = aiohttp.ClientSession(connector=build_connector(legacy_tls=True))
                sent = False
                try:
                    client = TelecomClient(session, dict(entry.data))
                    sent = await client.async_login_sms_send()
                except CarrierError as err:
                    _LOGGER.warning("电信 reauth 自动发码失败: %s", err)
                finally:
                    await session.close()
                if sent:
                    self._store_sms_state(
                        entry.data[CONF_PHONE], client.export_sms_state()
                    )
                    return await self.async_step_telecom_sms_code()
            route = {
                (CARRIER_TELECOM, AUTH_TELECOM_PASSWORD): "telecom",
                # 路由值必须指向真实存在的 step（此前写成 "telecom_sms"，
                # 该 step 不存在 → reauth getattr 直接 AttributeError 崩溃）
                (CARRIER_TELECOM, AUTH_TELECOM_SMS): "telecom_sms_phone",
                (CARRIER_UNICOM, AUTH_UNICOM_PASSWORD): "unicom",
                (CARRIER_UNICOM, AUTH_UNICOM_SMS): "unicom_sms",
                (CARRIER_UNICOM, AUTH_UNICOM_COOKIE): "unicom_cookie",
                (CARRIER_UNICOM, AUTH_UNICOM_OPENID): "unicom_openid",
                (CARRIER_MOBILE, AUTH_MOBILE_SMS): "mobile_sms",
                (CARRIER_MOBILE, AUTH_MOBILE_PASSWORD): "mobile_password",
                (CARRIER_MOBILE, AUTH_MOBILE_COOKIE): "mobile_cookie",
                (CARRIER_BROADNET, AUTH_BROADNET_SESSION): "broadnet",
            }
            return await getattr(
                self, f"async_step_{route.get((self._carrier, mode), 'user')}"
            )()

        if user_input is not None:
            self._carrier = user_input[CONF_CARRIER]
            first_step = {
                CARRIER_TELECOM: "telecom_mode",
                CARRIER_UNICOM: "unicom_mode",
                CARRIER_MOBILE: "mobile_mode",
                CARRIER_BROADNET: "broadnet",
            }[self._carrier]
            return await getattr(self, f"async_step_{first_step}")()

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {vol.Required(CONF_CARRIER, default=CARRIER_TELECOM): vol.In(CARRIER_LABELS)}
            ),
        )

    # ------------------------------------------------------------------ helpers

    async def _persist(self, data: dict, unique_phone: str | None = None):
        """Set the unique id and create the entry (or finish reauth)."""
        unique_id = f"{data[CONF_CARRIER]}_{unique_phone or data.get(CONF_PHONE, '')}"
        await self.async_set_unique_id(unique_id)
        if self._reauth_entry is not None:
            self._abort_if_unique_id_mismatch()
            # 合并旧条目数据：重新认证只换凭证，不该丢掉 webhook_secret /
            # interval / 广电 request_url 这类与登录无关的配置
            merged = {**self._reauth_entry.data, **data}
            # async_update_reload_and_abort 会真正重载条目；早期用
            # async_update_entry + async_abort，重认证完成后条目仍停留在
            # 失败状态，必须重启 HA 才恢复
            return self.async_update_reload_and_abort(
                self._reauth_entry, data=merged, reason="reauth_successful"
            )
        self._abort_if_unique_id_configured()
        return self.async_create_entry(
            title=_entry_title(data[CONF_CARRIER], data.get(CONF_PHONE, "")), data=data
        )

    def _store_sms_state(self, phone: str, state: dict) -> None:
        """保存发码会话状态（uid/key/isct、device_id），供输码步/转发器复用。"""
        if not phone or not state:
            return
        self.hass.data.setdefault(DATA_SMS_STATE, {})[phone] = state

    def _load_sms_state(self, phone: str) -> dict:
        return self.hass.data.get(DATA_SMS_STATE, {}).get(phone) or {}

    # ------------------------------------------------------------------ telecom

    async def async_step_telecom(self, user_input=None):
        errors = {}
        placeholders = {}
        if user_input is not None:
            phone = user_input[CONF_PHONE]
            password = user_input[CONF_PASSWORD]
            session = aiohttp.ClientSession(connector=build_connector(legacy_tls=True))
            try:
                client = TelecomClient(session, {"phone": phone, **user_input})
                creds = await client.async_login(phone, password)
                data = {
                    CONF_CARRIER: CARRIER_TELECOM,
                    CONF_AUTH_MODE: AUTH_TELECOM_PASSWORD,
                    CONF_PHONE: phone,
                    CONF_PASSWORD: password,
                    CONF_DEVICE_ID: user_input.get(CONF_DEVICE_ID, ""),
                    CONF_TOKEN: creds["token"],
                    CONF_PROVINCE_CODE: creds["province_code"],
                    CONF_CITY_CODE: creds["city_code"],
                    CONF_INTERVAL: int(user_input.get(CONF_INTERVAL, DEFAULT_INTERVAL)),
                }
            except CarrierAuthError as err:
                errors["base"] = str(err) if err.args else "telecom_invalid_credentials"
                placeholders["reason"] = err.detail or ""
            except CarrierError as err:
                errors["base"] = "cannot_connect"
                placeholders["reason"] = getattr(err, "detail", "") or str(err)[:120]
                _LOGGER.warning("电信登录失败: %s", err)
            finally:
                await session.close()
            if not errors:
                return await self._persist(data)
        return self.async_show_form(
            step_id="telecom",
            data_schema=vol.Schema(
                {
                    **_phone_schema(self._phone if errors else ""),
                    vol.Required(CONF_PASSWORD): str,
                    vol.Optional(CONF_DEVICE_ID, default=""): str,
                    **_interval_schema(),
                }
            ),
            errors=errors,
            description_placeholders=placeholders,
        )


    async def async_step_telecom_mode(self, user_input=None):
        """电信登录方式选择：短信 / 服务密码。"""
        if user_input is not None:
            return await (
                self.async_step_telecom_sms_phone()
                if user_input["mode"] == AUTH_TELECOM_SMS
                else self.async_step_telecom()
            )
        return self.async_show_form(
            step_id="telecom_mode",
            data_schema=vol.Schema(
                {
                    vol.Required("mode", default=AUTH_TELECOM_SMS): vol.In(
                        {
                            AUTH_TELECOM_SMS: "短信验证码登录（推荐，自动过滑块）",
                            AUTH_TELECOM_PASSWORD: "服务密码登录",
                        }
                    )
                }
            ),
        )

    async def async_step_telecom_sms_phone(self, user_input=None):
        """电信短信登录第一步：填手机号并发码（自动过滑块）。"""
        errors = {}
        if user_input is not None:
            self._phone = user_input[CONF_PHONE]
            session = aiohttp.ClientSession(connector=build_connector(legacy_tls=True))
            sent = False
            try:
                client = TelecomClient(session, {"phone": self._phone})
                sent = await client.async_login_sms_send()
            except CarrierAuthError as err:
                errors["base"] = str(err) if err.args else "telecom_sms_send_failed"
            except CarrierError as err:
                errors["base"] = "telecom_sms_send_failed"
                _LOGGER.warning("电信短信下发失败: %s | %s", err, getattr(err, "detail", ""))
            finally:
                await session.close()
            if sent:
                self._store_sms_state(self._phone, client.export_sms_state())
                return await self.async_step_telecom_sms_code()
        return self.async_show_form(
            step_id="telecom_sms_phone",
            data_schema=vol.Schema(_phone_schema(self._phone)),
            errors=errors,
            description_placeholders={"url": "e.189.cn"},
        )

    async def async_step_telecom_sms_code(self, user_input=None):
        """电信短信登录第二步：输入验证码。"""
        errors = {}
        if user_input is not None:
            code = user_input["code"].strip()
            session = aiohttp.ClientSession(connector=build_connector(legacy_tls=True))
            data = {}
            try:
                client = TelecomClient(session, {"phone": self._phone})
                saved_state = self._load_sms_state(self._phone)
                if saved_state:
                    client.import_sms_state(saved_state)
                creds = await client.async_login_sms_submit(code)
                data = {
                    CONF_CARRIER: CARRIER_TELECOM,
                    CONF_AUTH_MODE: AUTH_TELECOM_SMS,
                    CONF_PHONE: self._phone,
                    CONF_PASSWORD: "",
                    CONF_TOKEN: creds["token"],
                    CONF_PROVINCE_CODE: creds["province_code"],
                    CONF_CITY_CODE: creds["city_code"],
                    CONF_INTERVAL: int(user_input.get(CONF_INTERVAL, DEFAULT_INTERVAL)),
                }
            except CarrierAuthError as err:
                errors["base"] = str(err) if err.args else "telecom_sms_login_failed"
                if getattr(err, "detail", ""):
                    _LOGGER.warning("电信短信登录失败: %s", err.detail)
            except CarrierError as err:
                errors["base"] = "cannot_connect"
                _LOGGER.warning("电信短信登录异常: %s", err)
            finally:
                await session.close()
            if not errors:
                return await self._persist(data)
        return self.async_show_form(
            step_id="telecom_sms_code",
            data_schema=vol.Schema(
                {
                    vol.Required("code"): vol.All(str, vol.Match(r"^\d{4,8}$")),
                    **_interval_schema(),
                }
            ),
            errors=errors,
        )

    # ------------------------------------------------------------------ unicom

    async def async_step_unicom_mode(self, user_input=None):
        if user_input is not None:
            return await {
                AUTH_UNICOM_SMS: self.async_step_unicom_sms,
                AUTH_UNICOM_PASSWORD: self.async_step_unicom,
                AUTH_UNICOM_COOKIE: self.async_step_unicom_cookie,
                AUTH_UNICOM_OPENID: self.async_step_unicom_openid,
            }[user_input["mode"]]()
        return self.async_show_form(
            step_id="unicom_mode",
            data_schema=vol.Schema(
                {
                    vol.Required("mode", default=AUTH_UNICOM_SMS): vol.In(
                        {
                            AUTH_UNICOM_SMS: "短信验证码登录（推荐）",
                            AUTH_UNICOM_PASSWORD: "服务密码登录",
                            AUTH_UNICOM_COOKIE: "粘贴 Cookie（H5 登录一次后导出）",
                            AUTH_UNICOM_OPENID: "小程序 openid 导入",
                        }
                    )
                }
            ),
        )

    async def async_step_unicom(self, user_input=None):
        errors = {}
        placeholders = {}
        data = {}
        if user_input is not None:
            phone = user_input[CONF_PHONE]
            password = user_input[CONF_PASSWORD]
            session = aiohttp.ClientSession(connector=build_connector(legacy_tls=True))
            try:
                client = UnicomClient(session, {"phone": phone, **user_input})
                creds = await client.async_login(phone, password)
                data = {
                    CONF_CARRIER: CARRIER_UNICOM,
                    CONF_AUTH_MODE: AUTH_UNICOM_PASSWORD,
                    CONF_PHONE: phone,
                    CONF_PASSWORD: password,
                    CONF_APP_ID: creds["app_id"],
                    CONF_TOKEN: creds["token"],
                    CONF_INTERVAL: int(user_input.get(CONF_INTERVAL, DEFAULT_INTERVAL)),
                }
            except CarrierAuthError as err:
                errors["base"] = str(err) if err.args else "unicom_invalid_credentials"
                placeholders["reason"] = err.detail or ""
            except CarrierError as err:
                errors["base"] = "unicom_login_failed" if getattr(err, "detail", "") else "cannot_connect"
                placeholders["reason"] = getattr(err, "detail", "") or str(err)[:120]
                _LOGGER.warning("联通登录失败: %s", err)
            finally:
                await session.close()
            if not errors:
                return await self._persist(data)
        return self.async_show_form(
            step_id="unicom",
            data_schema=vol.Schema(
                {
                    **_phone_schema(self._phone if errors else ""),
                    vol.Required(CONF_PASSWORD): str,
                    **_interval_schema(),
                }
            ),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_unicom_openid(self, user_input=None):
        errors = {}
        data = {}
        unique_phone = None
        if user_input is not None:
            openid = user_input[CONF_OPENID].strip()
            session = aiohttp.ClientSession(connector=build_connector(legacy_tls=True))
            try:
                client = UnicomOpenIdClient(session, {"openid": openid})
                snapshot = await client.async_fetch()
                unique_phone = str(snapshot.get("phone") or "") or None
                data = {
                    CONF_CARRIER: CARRIER_UNICOM,
                    CONF_AUTH_MODE: AUTH_UNICOM_OPENID,
                    CONF_PHONE: user_input.get(CONF_PHONE) or unique_phone or "",
                    CONF_OPENID: openid,
                    CONF_INTERVAL: int(user_input.get(CONF_INTERVAL, DEFAULT_INTERVAL)),
                }
            except CarrierAuthError:
                errors["base"] = "unicom_openid_invalid"
            except CarrierError as err:
                errors["base"] = "cannot_connect"
                _LOGGER.warning("联通 openid 校验失败: %s", err)
            finally:
                await session.close()
            if not errors:
                return await self._persist(
                    data, unique_phone=unique_phone or data.get(CONF_PHONE) or None
                )
        return self.async_show_form(
            step_id="unicom_openid",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_OPENID): str,
                    vol.Optional(CONF_PHONE, default=self._phone): str,
                    **_interval_schema(),
                }
            ),
            errors=errors,
        )


    async def async_step_unicom_sms(self, user_input=None):
        """联通短信登录：手机号 + （可选）H5 滑块 resultToken。"""
        errors = {}
        placeholders = {}
        hint = ""
        if user_input is not None:
            self._phone = user_input[CONF_PHONE]
            result_token = user_input.get("result_token", "").strip()
            session = aiohttp.ClientSession(connector=build_connector(legacy_tls=True))
            try:
                client = UnicomClient(session, {"phone": self._phone})
                if result_token:
                    await client.async_sms_send_with_token(result_token)
                    hint = "短信验证码已下发，请查收后继续"
                else:
                    hint = await client.async_sms_trigger()
                # 发码用的 deviceId/appId 必须带到输码步：radomLogin 会校验
                # 设备一致性，换设备号提交会被判为风控而"验证码错误"
                self._store_sms_state(self._phone, client.export_sms_state())
            except CarrierError as err:
                errors["base"] = "unicom_sms_send_failed"
                placeholders["reason"] = getattr(err, "detail", "") or str(err)[:120]
                _LOGGER.warning("联通短信下发失败: %s", err)
            finally:
                await session.close()
            if not errors:
                # 提示语走实例属性（step 方法只接受 user_input 一个位置参数）
                self._sms_hint = hint
                return await self.async_step_unicom_sms_code()
        placeholders.setdefault("reason", "")
        placeholders.setdefault("url", "m.client.10010.com/login-web")
        return self.async_show_form(
            step_id="unicom_sms",
            data_schema=vol.Schema(
                {
                    **_phone_schema(self._phone),
                    vol.Optional("result_token", default=""): str,
                }
            ),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_unicom_sms_code(self, user_input=None):
        """联通短信登录第二步：输入验证码。

        HA flow manager 以**单个位置参数**调用 step（`step(user_input)`）。
        此前签名带 `hint` 形参：用户提交验证码时 dict 落在 hint 上、
        user_input 恒为 None → 表单永远重渲染死循环。提示语改走实例属性。
        """
        errors = {}
        if user_input is not None:
            code = user_input["code"].strip()
            session = aiohttp.ClientSession(connector=build_connector(legacy_tls=True))
            data = {}
            try:
                client = UnicomClient(session, {"phone": self._phone})
                saved = self._load_sms_state(self._phone)
                if saved:
                    client.import_sms_state(saved)
                creds = await client.async_sms_login(code)
                data = {
                    CONF_CARRIER: CARRIER_UNICOM,
                    CONF_AUTH_MODE: AUTH_UNICOM_SMS,
                    CONF_PHONE: self._phone,
                    CONF_PASSWORD: "",
                    CONF_APP_ID: creds["app_id"],
                    CONF_TOKEN: creds["token"],
                    CONF_INTERVAL: int(user_input.get(CONF_INTERVAL, DEFAULT_INTERVAL)),
                }
            except CarrierAuthError as err:
                errors["base"] = str(err) if err.args else "unicom_sms_login_failed"
            except CarrierError as err:
                errors["base"] = "cannot_connect"
                _LOGGER.warning("联通短信登录异常: %s", err)
            finally:
                await session.close()
            if not errors:
                return await self._persist(data)
        return self.async_show_form(
            step_id="unicom_sms_code",
            data_schema=vol.Schema(
                {
                    vol.Required("code"): vol.All(str, vol.Match(r"^\d{4,8}$")),
                    **_interval_schema(),
                }
            ),
            errors=errors,
            description_placeholders={
                "hint": getattr(self, "_sms_hint", ""),
                "url": "m.client.10010.com/login-web",
            },
        )

    async def async_step_unicom_cookie(self, user_input=None):
        """联通 Cookie 导入：H5/App 登录一次后从请求头复制 Cookie。"""
        errors = {}
        if user_input is not None:
            phone = user_input[CONF_PHONE]
            cookie = user_input[CONF_COOKIES].strip()
            session = aiohttp.ClientSession(connector=build_connector(legacy_tls=True),
                                            cookie_jar=aiohttp.DummyCookieJar())
            try:
                client = UnicomCookieClient(
                    session, {"phone": phone, "cookies": cookie})
                snapshot = await client.async_fetch()
                data = {
                    CONF_CARRIER: CARRIER_UNICOM,
                    CONF_AUTH_MODE: AUTH_UNICOM_COOKIE,
                    CONF_PHONE: phone or str(snapshot.get("phone") or ""),
                    CONF_COOKIES: client.export_credentials()["cookies"],
                    CONF_INTERVAL: int(user_input.get(CONF_INTERVAL, DEFAULT_INTERVAL)),
                }
            except CarrierAuthError:
                errors["base"] = "unicom_session_expired"
            except CarrierError as err:
                errors["base"] = "cannot_connect"
                _LOGGER.warning("联通 Cookie 校验失败: %s", err)
            finally:
                await session.close()
            if not errors:
                return await self._persist(data)
        return self.async_show_form(
            step_id="unicom_cookie",
            data_schema=vol.Schema(
                {
                    **_phone_schema(self._phone),
                    vol.Required(CONF_COOKIES): str,
                    **_interval_schema(),
                }
            ),
            errors=errors,
        )

    # ------------------------------------------------------------------ mobile

    async def async_step_mobile_mode(self, user_input=None):
        if user_input is not None:
            return await {
                AUTH_MOBILE_SMS: self.async_step_mobile_sms,
                AUTH_MOBILE_PASSWORD: self.async_step_mobile_password,
                AUTH_MOBILE_COOKIE: self.async_step_mobile_cookie,
                AUTH_MOBILE_NATIVE: self.async_step_mobile_native,
            }[user_input["mode"]]()
        return self.async_show_form(
            step_id="mobile_mode",
            data_schema=vol.Schema(
                {
                    vol.Required("mode", default=AUTH_MOBILE_SMS): vol.In(
                        {
                            AUTH_MOBILE_SMS: "短信验证码登录（推荐）",
                            AUTH_MOBILE_PASSWORD: "服务密码登录",
                            AUTH_MOBILE_COOKIE: "粘贴浏览器 Cookie",
                            AUTH_MOBILE_NATIVE: "App 抓包导入（长效，推荐防掉线）",
                        }
                    )
                }
            ),
        )

    async def async_step_mobile_sms(self, user_input=None):
        errors = {}
        if user_input is not None:
            self._phone = user_input[CONF_PHONE]
            if not self._sms_sent:
                # 服务端代发常被移动风控拒绝（官方要求发码发生在用户侧网络），
                # 失败不阻断：进入输码步，引导用户在官方渠道触发验证码
                try:
                    await async_send_sms_code(self._session(), self._phone)
                except CarrierError as err:
                    _LOGGER.info("移动服务端代发未成功（改为用户侧取码）: %s", err)
                # 只尝试一次：表单重渲染不应重复触发发码（风控限频）
                self._sms_sent = True
            return await self.async_step_mobile_sms_code()
        return self.async_show_form(
            step_id="mobile_sms",
            data_schema=vol.Schema(_phone_schema(self._phone)),
            errors=errors,
        )

    async def async_step_mobile_sms_code(self, user_input=None):
        errors = {}
        data = {}
        detected_phone = None
        if user_input is not None:
            code = user_input["code"].strip()
            session = aiohttp.ClientSession(connector=build_connector(legacy_tls=True))
            try:
                client = MobileClient(
                    session, {CONF_PHONE: self._phone, CONF_AUTH_MODE: AUTH_MOBILE_SMS}
                )
                await client.async_submit_code(self._phone, code)
                snapshot = await client.async_fetch()
                detected_phone = str(snapshot.get("phone") or "") or None
                cookies = client.export_session_cookies()
                data = {
                    CONF_CARRIER: CARRIER_MOBILE,
                    CONF_AUTH_MODE: AUTH_MOBILE_SMS,
                    CONF_PHONE: self._phone,
                    CONF_DEVICE_ID: client.export_credentials().get("device_id", ""),
                    CONF_COOKIES: cookies,
                    CONF_INTERVAL: int(user_input.get(CONF_INTERVAL, DEFAULT_INTERVAL)),
                }
            except CarrierAuthError as err:
                errors["base"] = str(err) if err.args else "mobile_code_invalid"
            except CarrierError as err:
                errors["base"] = "cannot_connect"
                _LOGGER.warning("移动登录/校验失败: %s", err)
            finally:
                await session.close()
            if not errors:
                return await self._persist(data, unique_phone=detected_phone)
        return self.async_show_form(
            step_id="mobile_sms_code",
            data_schema=vol.Schema(
                {
                    vol.Required("code"): vol.All(str, vol.Match(r"^\d{4,8}$")),
                    **_interval_schema(),
                }
            ),
            errors=errors,
            description_placeholders={"url": "中国移动 App 或 wx.10086.cn"},
        )

    async def async_step_mobile_password(self, user_input=None):
        errors = {}
        data = {}
        if user_input is not None:
            phone = user_input[CONF_PHONE]
            password = user_input[CONF_PASSWORD]
            session = aiohttp.ClientSession(connector=build_connector(legacy_tls=True))
            try:
                client = MobileClient(
                    session, {"phone": phone, CONF_AUTH_MODE: AUTH_MOBILE_PASSWORD}
                )
                await client.async_login_password(phone, password)
                await client.async_fetch()
                data = {
                    CONF_CARRIER: CARRIER_MOBILE,
                    CONF_AUTH_MODE: AUTH_MOBILE_PASSWORD,
                    CONF_PHONE: phone,
                    CONF_PASSWORD: password,
                    CONF_DEVICE_ID: client.export_credentials().get("device_id", ""),
                    CONF_INTERVAL: int(user_input.get(CONF_INTERVAL, DEFAULT_INTERVAL)),
                }
            except CarrierAuthError as err:
                errors["base"] = str(err) if err.args else "mobile_password_error"
            except CarrierError as err:
                errors["base"] = "cannot_connect"
                _LOGGER.warning("移动密码登录失败: %s", err)
            finally:
                await session.close()
            if not errors:
                return await self._persist(data)
        return self.async_show_form(
            step_id="mobile_password",
            data_schema=vol.Schema(
                {
                    **_phone_schema(self._phone),
                    vol.Required(CONF_PASSWORD): str,
                    **_interval_schema(),
                }
            ),
            errors=errors,
        )

    async def async_step_mobile_cookie(self, user_input=None):
        errors = {}
        data = {}
        detected_phone = None
        if user_input is not None:
            phone = user_input[CONF_PHONE]
            cookie = user_input[CONF_COOKIES].strip()
            session = aiohttp.ClientSession(connector=build_connector(legacy_tls=True))
            try:
                client = MobileClient(
                    session,
                    {"phone": phone, CONF_AUTH_MODE: AUTH_MOBILE_COOKIE, CONF_COOKIES: cookie},
                )
                snapshot = await client.async_fetch()
                detected_phone = str(snapshot.get("phone") or "") or None
                data = {
                    CONF_CARRIER: CARRIER_MOBILE,
                    CONF_AUTH_MODE: AUTH_MOBILE_COOKIE,
                    CONF_PHONE: phone,
                    CONF_COOKIES: cookie,
                    CONF_INTERVAL: int(user_input.get(CONF_INTERVAL, DEFAULT_INTERVAL)),
                }
            except CarrierAuthError:
                errors["base"] = "mobile_session_expired"
            except CarrierError as err:
                errors["base"] = "cannot_connect"
                _LOGGER.warning("移动 Cookie 校验失败: %s", err)
            finally:
                await session.close()
            if not errors:
                return await self._persist(data, unique_phone=detected_phone)
        return self.async_show_form(
            step_id="mobile_cookie",
            data_schema=vol.Schema(
                {
                    **_phone_schema(self._phone),
                    vol.Required(CONF_COOKIES): str,
                    **_interval_schema(),
                }
            ),
            errors=errors,
        )

    async def async_step_mobile_native(self, user_input=None):
        """移动 12.5 App 抓包导入：粘贴 getFamilyCube/realFeeQuery 的 cURL 或 Cookie。

        原生通道（clientaccess.10086.cn）凭据不与出口 IP 绑定、保活数周，
        彻底绕开 wx 网厅 d.sid 30 分钟 TTL + IP 绑定风控。落库打
        ``use_native: true``，async_fetch 优先走 _native_fetch。
        """
        errors: dict = {}
        data: dict = {}
        if user_input is not None:
            phone = user_input[CONF_PHONE]
            source = user_input.get("request_source", "").strip()
            cookie = user_input.get(CONF_COOKIES, "").strip()
            # cURL 优先（getFamilyCube 的 Copy as cURL），从 -H "Cookie: ..." 或
            # -b "..." 提取；纯 Cookie 串也可（含 JSESSIONID 的头值）
            if source and not cookie:
                from .api.crypto import parse_curl

                try:
                    parsed = parse_curl(source)
                    cookie = parsed.get("cookie") or ""
                except Exception as err:  # noqa: BLE001 - 解析失败按表单错误呈现
                    _LOGGER.debug("移动原生导入 cURL 解析失败: %s", err)
            if not cookie:
                errors["base"] = "mobile_native_missing_cookie"
            elif "JSESSIONID" not in cookie:
                # 原生签名依赖 JSESSIONID 参与 x-sign，缺失必失败
                errors["base"] = "mobile_native_need_app_session"
            else:
                session = aiohttp.ClientSession(connector=build_connector(legacy_tls=True))
                try:
                    client = MobileClient(
                        session,
                        {
                            "phone": phone,
                            CONF_AUTH_MODE: AUTH_MOBILE_COOKIE,
                            CONF_COOKIES: cookie,
                            "use_native": True,
                        },
                    )
                    # 原生探针：直接调 realFeeQuery 验证凭据（不落库）
                    await client._native_request(
                        "biz-orange/BN/realFeeQuery/getRealFee", {"cellNum": phone}
                    )
                    data = {
                        CONF_CARRIER: CARRIER_MOBILE,
                        CONF_AUTH_MODE: AUTH_MOBILE_COOKIE,
                        CONF_PHONE: phone,
                        CONF_COOKIES: cookie,
                        CONF_USE_NATIVE: True,
                        CONF_INTERVAL: int(
                            user_input.get(CONF_INTERVAL, DEFAULT_INTERVAL)
                        ),
                    }
                except CarrierAuthError:
                    errors["base"] = "mobile_session_expired"
                except CarrierError as err:
                    errors["base"] = "cannot_connect"
                    _LOGGER.warning("移动原生凭据校验失败: %s", err)
                finally:
                    await session.close()
            if not errors and data:
                return await self._persist(data)
        return self.async_show_form(
            step_id="mobile_native",
            data_schema=vol.Schema(
                {
                    **_phone_schema(self._phone),
                    vol.Optional("request_source", default=""): str,
                    vol.Optional(CONF_COOKIES, default=""): str,
                    **_interval_schema(),
                }
            ),
            errors=errors,
            description_placeholders={"url": "getFamilyCube / getRealFee"},
        )

    # ------------------------------------------------------------------ broadnet

    async def async_step_broadnet(self, user_input=None):
        errors = {}
        data = {}
        if user_input is not None:
            source = user_input.get("request_source", "").strip()
            cookie = user_input.get(CONF_COOKIES, "").strip()
            session = aiohttp.ClientSession(connector=build_connector(legacy_tls=True))
            normalized = None
            # 整个流程（含 parse_import）必须在 finally 里关会话——此前
            # parse_import 抛错时 normalized is None 直接跳过内层 finally，
            # 每粘贴一次无效 cURL 泄漏一个 ClientSession
            try:
                try:
                    normalized = BroadnetClient.parse_import(source, cookie)
                except CarrierError as err:
                    errors["base"] = "broadnet_import_invalid"
                    _LOGGER.warning("广电会话导入解析失败: %s", err)
                if normalized is not None:
                    try:
                        phone = user_input.get(CONF_PHONE) or ""
                        client = BroadnetClient(session, {"phone": phone, **normalized})
                        await client.async_fetch()
                        data = {
                            CONF_CARRIER: CARRIER_BROADNET,
                            CONF_AUTH_MODE: AUTH_BROADNET_SESSION,
                            CONF_PHONE: phone,
                            **normalized,
                            CONF_INTERVAL: int(user_input.get(CONF_INTERVAL, DEFAULT_INTERVAL)),
                        }
                    except CarrierAuthError:
                        errors["base"] = "broadnet_session_expired"
                    except CarrierError as err:
                        errors["base"] = "broadnet_query_failed"
                        _LOGGER.warning("广电查询失败: %s", err)
            finally:
                await session.close()
            if not errors and data:
                return await self._persist(data)
        return self.async_show_form(
            step_id="broadnet",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_PHONE, default=self._phone): str,
                    vol.Required("request_source"): str,
                    vol.Optional(CONF_COOKIES, default=""): str,
                    **_interval_schema(),
                }
            ),
            errors=errors,
            description_placeholders={"url": "www.10099.com.cn"},
        )

    # ------------------------------------------------------------------ reauth

    async def async_step_reauth(self, entry_data):
        """Entry point raised via ConfigEntryAuthFailed."""
        self._reauth_entry = self.hass.config_entries.async_get_entry(
            self.context["entry_id"]
        )
        return await self.async_step_user(None)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return ChinaCarrierMonitorOptionsFlow(config_entry)


class ChinaCarrierMonitorOptionsFlow(_OptionsFlowBase):
    """Options: refresh interval + webhook secret."""

    def __init__(self, entry=None) -> None:
        # 兼容两种基类：旧版 OptionsFlowWithConfigEntry 接收 entry；
        # 新版 OptionsFlow 的 config_entry 由 flow manager 注入
        if _OptionsFlowBase is config_entries.OptionsFlow:
            super().__init__()
            self._entry = entry
        else:
            super().__init__(entry)

    @property
    def _target_entry(self) -> config_entries.ConfigEntry | None:
        try:
            entry = self.config_entry
        except Exception:  # noqa: BLE001 - 旧/新基类取法不同，取不到就回退
            entry = None
        return entry or getattr(self, "_entry", None)

    async def async_step_init(self, user_input=None):
        entry = self._target_entry
        if user_input is not None:
            # proxy_url 空串归一为不设置（直连）
            if not (user_input.get("proxy_url") or "").strip():
                user_input.pop("proxy_url", None)
            return self.async_create_entry(title="", data=user_input)
        current = entry.options.get(
            CONF_INTERVAL,
            entry.data.get(CONF_INTERVAL, DEFAULT_INTERVAL),
        )
        current_secret = entry.options.get("webhook_secret", "")
        current_proxy = entry.options.get("proxy_url", "")
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema({
                **_interval_schema(current),
                vol.Optional("webhook_secret", description={"suggested_value": current_secret}): str,
                vol.Optional(
                    "proxy_url",
                    description={"suggested_value": current_proxy},
                ): str,
            }),
        )
