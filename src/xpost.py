# -*- coding: utf-8 -*-
"""X（Twitter）发帖，双通道：

A. cookie 模式 —— 用浏览器登录态的 auth_token + ct0，走网页内部接口，不需要开发者账号。
   优先 v1.1 statuses/update.json（表单，稳定），失败回落 GraphQL CreateTweet
   （queryId 从线上 bundle 动态解析，避免硬编码过期）。

B. oauth1 模式 —— 官方 API：POST api.x.com/2/tweets + upload.twitter.com 媒体上传，
   需要 consumer key/secret + access token/secret（App 需 Read and Write 权限）。

媒体统一走 upload.twitter.com 的 media/upload.json：小图一次性 multipart，
超过 5MB 走 INIT/APPEND/FINALIZE 分块。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import time
from pathlib import Path
from urllib.parse import quote

import requests

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

GRAPHQL_FEATURES = {
    "rweb_video_screen_enabled": False,
    "payments_enabled": False,
    "profile_label_improvements_pcf_label_in_post_enabled": True,
    "rweb_tipjar_consumption_enabled": True,
    "verified_phone_label_enabled": False,
    "creator_subscriptions_tweet_preview_api_enabled": True,
    "responsive_web_graphql_timeline_navigation_enabled": True,
    "responsive_web_graphql_skip_user_profile_image_extensions_enabled": False,
    "premium_content_api_read_enabled": False,
    "communities_web_enable_tweet_community_results_fetch": True,
    "c9s_tweet_anatomy_moderator_badge_enabled": True,
    "responsive_web_grok_analyze_button_fetch_trends_enabled": False,
    "responsive_web_grok_analyze_post_followups_enabled": False,
    "responsive_web_jetfuel_frame": False,
    "responsive_web_grok_share_attachment_enabled": False,
    "articles_preview_enabled": True,
    "responsive_web_edit_tweet_api_enabled": True,
    "graphql_is_translatable_rweb_tweet_is_translatable_enabled": True,
    "view_counts_everywhere_api_enabled": True,
    "longform_notetweets_consumption_enabled": True,
    "responsive_web_twitter_article_tweet_consumption_enabled": True,
    "tweet_awards_web_tipping_enabled": False,
    "responsive_web_grok_show_grok_translated_post": False,
    "responsive_web_grok_analysis_button_from_backend": False,
    "creator_subscriptions_quote_tweet_preview_enabled": False,
    "freedom_of_speech_not_reach_fetch_enabled": True,
    "standardized_nudges_misinfo": True,
    "tweet_with_visibility_results_prefer_gql_limited_actions_policy_enabled": True,
    "longform_notetweets_rich_text_read_enabled": True,
    "longform_notetweets_inline_media_enabled": True,
    "responsive_web_grok_image_annotation_enabled": False,
    "responsive_web_grok_community_note_auto_translation_is_enabled": False,
    "responsive_web_enhance_cards_enabled": False,
}


class XError(RuntimeError):
    pass


class XRateLimit(XError):
    def __init__(self, msg: str, wait: int):
        super().__init__(msg)
        self.wait = wait


def _guess_mime(path: Path) -> str:
    mime, _ = mimetypes.guess_type(str(path))
    return mime or "image/jpeg"


class XPoster:
    def __init__(self, cfg: dict):
        x = cfg["x"]
        self.mode = (x.get("mode") or "cookie").lower()
        self.cm = x.get("cookie_mode") or {}
        self.om = x.get("oauth1_mode") or {}
        self.bearer = self.cm.get("bearer") or (
            "AAAAAAAAAAAAAAAAAAAAANRILgAAAAAAnNwIzUejRCOuH5E6I8xnZz4puTs%3D"
            "1Zv7ttfk8LF81IUq16cHjhLTvJu4FA33AGWWjCpTnA"
        )
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": UA, "Accept": "*/*"})
        self._query_id = ""

    # ================= 公共 =================
    def check(self) -> tuple[bool, str]:
        if self.mode == "oauth1":
            need = [("consumer_key", self.om.get("consumer_key")),
                    ("consumer_secret", self.om.get("consumer_secret")),
                    ("access_token", self.om.get("access_token")),
                    ("access_token_secret", self.om.get("access_token_secret"))]
            miss = [k for k, v in need if not v]
            return (False, f"oauth1 缺少 {', '.join(miss)}") if miss else (True, "ok")
        need = [("auth_token", self.cm.get("auth_token")), ("ct0", self.cm.get("ct0"))]
        miss = [k for k, v in need if not v]
        return (False, f"cookie 缺少 {', '.join(miss)}") if miss else (True, "ok")

    def post(self, text: str, images: list[Path] | None = None) -> dict:
        ok, msg = self.check()
        if not ok:
            return {"ok": False, "error": msg, "mode": self.mode}
        images = list(images or [])[:4]          # X 单条最多 4 图
        try:
            if self.mode == "oauth1":
                media_ids = [m for m in (self._upload_oauth1(p) for p in images) if m]
                return self._create_oauth1(text, media_ids)
            media_ids = [m for m in (self._upload_cookie(p) for p in images) if m]
            return self._create_cookie(text, media_ids)
        except XRateLimit as e:
            return {"ok": False, "error": str(e), "retry_after": e.wait, "mode": self.mode}
        except XError as e:
            return {"ok": False, "error": str(e), "mode": self.mode}
        except requests.RequestException as e:
            return {"ok": False, "error": f"网络错误: {e}", "mode": self.mode}

    # ============ cookie 通道 ============
    def _cookie_headers(self, json_body: bool = False) -> dict:
        h = {
            "authorization": f"Bearer {self.bearer}",
            "x-csrf-token": self.cm.get("ct0", ""),
            "cookie": f"auth_token={self.cm.get('auth_token', '')}; ct0={self.cm.get('ct0', '')}",
            "x-twitter-auth-type": "OAuth2Session",
            "x-twitter-active-user": "yes",
            "x-twitter-client-language": "en",
            "referer": "https://x.com/compose/post",
            "origin": "https://x.com",
        }
        if json_body:
            h["content-type"] = "application/json"
        return h

    def _raise_for(self, r: requests.Response, stage: str) -> dict:
        if r.status_code == 429:
            reset = r.headers.get("x-rate-limit-reset")
            wait = max(60, int(reset) - int(time.time()) + 5) if reset and reset.isdigit() else 900
            raise XRateLimit(f"{stage} 触发限流，需等待 {wait}s", wait)
        if r.status_code in (401, 403):
            raise XError(f"{stage} 鉴权失败 HTTP {r.status_code}: {r.text[:200]}")
        if r.status_code >= 400:
            raise XError(f"{stage} HTTP {r.status_code}: {r.text[:300]}")
        try:
            return r.json()
        except ValueError:
            raise XError(f"{stage} 返回非 JSON: {r.text[:200]}")

    def _upload_cookie(self, path: Path) -> str:
        """返回 media_id_str；失败返回空串（不阻断整条帖子）。"""
        size = path.stat().st_size
        mime = _guess_mime(path)
        try:
            if size <= 5 * 1024 * 1024:
                with open(path, "rb") as f:
                    r = self.s.post(
                        "https://upload.twitter.com/1.1/media/upload.json",
                        headers=self._cookie_headers(),
                        files={"media": (path.name, f, mime)},
                        data={"media_category": "tweet_image"},
                        timeout=120,
                    )
            else:
                r = self._upload_chunked(path, mime, size)
            data = self._raise_for(r, "媒体上传")
            return str(data.get("media_id_string") or data.get("media_id") or "")
        except XError as e:
            print(f"[x] 图片上传跳过 {path.name}: {e}")
            return ""

    def _upload_chunked(self, path: Path, mime: str, size: int) -> requests.Response:
        base = "https://upload.twitter.com/1.1/media/upload.json"
        h = self._cookie_headers()
        r = self.s.post(base, headers=h, params={
            "command": "INIT", "total_bytes": size, "media_type": mime,
            "media_category": "tweet_image"}, timeout=60)
        media_id = self._raise_for(r, "INIT").get("media_id_string")
        chunk = 1024 * 1024
        with open(path, "rb") as f:
            idx = 0
            while True:
                buf = f.read(chunk)
                if not buf:
                    break
                rr = self.s.post(base, headers={**h, "content-type": "application/octet-stream"},
                                 params={"command": "APPEND", "media_id": media_id,
                                         "segment_index": idx},
                                 data=buf, timeout=180)
                if rr.status_code >= 400:
                    return rr
                idx += 1
        r = self.s.post(base, headers=h, params={"command": "FINALIZE", "media_id": media_id},
                        timeout=120)
        data = self._raise_for(r, "FINALIZE")
        info = data.get("processing_info") or {}
        while info.get("state") in ("pending", "in_progress"):
            time.sleep(min(int(info.get("check_after_secs", 2)), 10))
            r = self.s.post(base, headers=h,
                            params={"command": "STATUS", "media_id": media_id}, timeout=60)
            info = (self._raise_for(r, "STATUS").get("processing_info") or {})
        if info.get("state") == "failed":
            raise XError(f"媒体处理失败: {info.get('error')}")
        return r

    def _create_cookie(self, text: str, media_ids: list[str]) -> dict:
        try:
            return self._create_v11(text, media_ids)
        except XError as e:
            first_err = str(e)
        try:
            return self._create_graphql(text, media_ids)
        except XError as e:
            return {"ok": False, "error": f"v1.1: {first_err} | graphql: {e}", "mode": "cookie"}

    def _create_v11(self, text: str, media_ids: list[str]) -> dict:
        data = {"status": text}
        if media_ids:
            data["media_ids"] = ",".join(media_ids)
        r = self.s.post("https://x.com/i/api/1.1/statuses/update.json",
                        headers=self._cookie_headers(), data=data, timeout=60)
        j = self._raise_for(r, "v1.1 发帖")
        tid = str(j.get("id_str") or j.get("id") or "")
        if not tid:
            raise XError(f"v1.1 未返回推文 ID: {str(j)[:200]}")
        return {"ok": True, "tweet_id": tid, "url": f"https://x.com/i/status/{tid}",
                "mode": "cookie-v1.1", "media": len(media_ids)}

    def _discover_query_id(self) -> str:
        if self._query_id:
            return self._query_id
        try:
            html = self.s.get("https://x.com/", timeout=30).text
        except requests.RequestException as e:
            raise XError(f"拉取 x.com 失败: {e}")
        urls = re.findall(r'https://abs\.twimg\.com/responsive-web/client-web[^"\']+?\.js', html)
        urls = list(dict.fromkeys(urls))
        urls.sort(key=lambda u: 0 if "main." in u else 1)
        for u in urls[:25]:
            try:
                js = self.s.get(u, timeout=30).text
            except requests.RequestException:
                continue
            m = re.search(r'queryId:"([A-Za-z0-9_\-]{10,})",operationName:"CreateTweet"', js)
            if not m:
                m = re.search(r'operationName:"CreateTweet"[^}]{0,400}?queryId:"([A-Za-z0-9_\-]{10,})"', js)
            if m:
                self._query_id = m.group(1)
                return self._query_id
        raise XError("未能从线上 bundle 解析 CreateTweet queryId（X 前端改版），可改用 v1.1 或 oauth1 模式")

    def _create_graphql(self, text: str, media_ids: list[str]) -> dict:
        qid = self._discover_query_id()
        variables = {
            "tweet_text": text,
            "dark_request": False,
            "media": {
                "media_entities": [{"media_id": m, "tagged_users": []} for m in media_ids],
                "possibly_sensitive": False,
            },
            "semantic_annotation_ids": [],
            "disallowed_reply_options": None,
        }
        body = {"variables": variables, "features": GRAPHQL_FEATURES, "queryId": qid}
        r = self.s.post(f"https://x.com/i/api/graphql/{qid}/CreateTweet",
                        headers=self._cookie_headers(json_body=True),
                        data=json.dumps(body), timeout=60)
        j = self._raise_for(r, "GraphQL 发帖")
        try:
            tid = j["data"]["create_tweet"]["tweet_results"]["result"]["rest_id"]
        except (KeyError, TypeError):
            raise XError(f"GraphQL 返回结构异常: {json.dumps(j)[:300]}")
        return {"ok": True, "tweet_id": tid, "url": f"https://x.com/i/status/{tid}",
                "mode": "cookie-graphql", "media": len(media_ids)}

    # ============ oauth1 通道 ============
    def _sign(self, method: str, url: str, params: dict | None = None) -> str:
        params = dict(params or {})
        oauth = {
            "oauth_consumer_key": self.om["consumer_key"],
            "oauth_nonce": secrets.token_hex(16),
            "oauth_signature_method": "HMAC-SHA1",
            "oauth_timestamp": str(int(time.time())),
            "oauth_token": self.om["access_token"],
            "oauth_version": "1.0",
        }
        enc = lambda s: quote(str(s), safe="~")
        allp = {**params, **oauth}
        param_str = "&".join(f"{enc(k)}={enc(v)}" for k, v in sorted(allp.items()))
        base = f"{method.upper()}&{enc(url)}&{enc(param_str)}"
        key = f"{enc(self.om['consumer_secret'])}&{enc(self.om['access_token_secret'])}"
        sig = base64.b64encode(
            hmac.new(key.encode(), base.encode(), hashlib.sha1).digest()).decode()
        oauth["oauth_signature"] = sig
        return "OAuth " + ", ".join(f'{enc(k)}="{enc(v)}"' for k, v in sorted(oauth.items()))

    def _upload_oauth1(self, path: Path) -> str:
        url = "https://upload.twitter.com/1.1/media/upload.json"
        mime = _guess_mime(path)
        try:
            with open(path, "rb") as f:
                r = self.s.post(
                    url,
                    headers={"Authorization": self._sign("POST", url),
                             "User-Agent": UA},
                    files={"media": (path.name, f, mime)},
                    data={"media_category": "tweet_image"},
                    timeout=120,
                )
            data = self._raise_for(r, "媒体上传(oauth1)")
            return str(data.get("media_id_string") or "")
        except XError as e:
            print(f"[x] 图片上传跳过 {path.name}: {e}")
            return ""

    def _create_oauth1(self, text: str, media_ids: list[str]) -> dict:
        url = "https://api.x.com/2/tweets"
        payload: dict = {"text": text}
        if media_ids:
            payload["media"] = {"media_ids": media_ids}
        r = self.s.post(url, headers={
            "Authorization": self._sign("POST", url),
            "Content-Type": "application/json",
            "User-Agent": UA,
        }, data=json.dumps(payload), timeout=60)
        j = self._raise_for(r, "发帖(oauth1)")
        tid = str((j.get("data") or {}).get("id") or "")
        if not tid:
            raise XError(f"未返回推文 ID: {json.dumps(j)[:200]}")
        return {"ok": True, "tweet_id": tid, "url": f"https://x.com/i/status/{tid}",
                "mode": "oauth1", "media": len(media_ids)}

    # ============ 辅助 ============
    def reply(self, tweet_id: str, text: str) -> dict:
        """长文时把补充内容挂在自己帖子下面。"""
        if self.mode == "oauth1":
            url = "https://api.x.com/2/tweets"
            r = self.s.post(url, headers={
                "Authorization": self._sign("POST", url),
                "Content-Type": "application/json",
            }, data=json.dumps({"text": text, "reply": {"in_reply_to_tweet_id": tweet_id}}), timeout=60)
            j = self._raise_for(r, "回复(oauth1)")
            return {"ok": True, "tweet_id": (j.get("data") or {}).get("id", "")}
        r = self.s.post("https://x.com/i/api/1.1/statuses/update.json",
                        headers=self._cookie_headers(),
                        data={"status": text, "in_reply_to_status_id": tweet_id,
                              "auto_populate_reply_metadata": "true"}, timeout=60)
        j = self._raise_for(r, "回复")
        return {"ok": True, "tweet_id": j.get("id_str", "")}


def make_poster(cfg: dict):
    """按 config.x.mode 选发帖通道。

    browser 模式走本地队列 + 油猴脚本（页面自带登录态，不需要 auth_token/ct0）。
    其余模式仍是 API 直发。放这里而不是各调用点自己判断，是为了让
    pipeline / run.py / 管理页拿到的是同一个决策。
    """
    mode = ((cfg.get("x") or {}).get("mode") or "cookie").lower()
    if mode == "browser":
        from .xbrowser import BrowserPoster
        return BrowserPoster(cfg)
    return XPoster(cfg)
