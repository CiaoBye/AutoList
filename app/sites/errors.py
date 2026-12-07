"""站点访问失败原因。"""
from __future__ import annotations
SEARCH_CAPTCHA_MESSAGE = (
    "站点要求搜索人机验证（多半是搜索太频繁）：寻片任务会暂停该站点、每分钟重试，几分钟后通常自动恢复；"
    "也可以在浏览器打开该站种子列表页完成验证"
)
class SiteError(RuntimeError):
    default_message = ""
    def __init__(self, message: str | None = None) -> None:
        super().__init__(self.default_message if message is None else message)
class CookieExpired(SiteError):
    default_message = "Cookie 已失效，站点返回登录页面"
class TwoFactorRequired(SiteError):
    default_message = "站点要求二次验证（2FA），请在浏览器完成验证后重新同步 Cookie；有官方 API 的站点可改填 API Key"
class SiteMaintenance(SiteError):
    default_message = "站点跳转到维护或公告页面，暂时无法搜索"
class CloudflareChallenge(SiteError):
    default_message = "站点开启了 Cloudflare 人机验证，暂时无法自动搜索"
class SearchCaptcha(SiteError):
    default_message = SEARCH_CAPTCHA_MESSAGE
class ApiError(SiteError):
    pass
