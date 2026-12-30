"""OPPO / OnePlus / realme (OPlus family) public OTA protocol helpers.

Two public flows are implemented:

1. ``update/v6`` query (CN only, verified 2026-12-28 with a real device/version):
   AES-256-CTR request body + RSA-OAEP(SHA-1) wrapped AES key in the
   ``protectedKey`` header, using the public key published in open-source OPlus
   clients. The request uses an anonymous per-request ``deviceId`` header and an
   all-zero GUID; no real device identifier, login, beta/gray channel or
   anti-restriction switch is involved. Invalid/unsupported versions return
   ``responseCode=2100`` and are surfaced as "no package found".
2. ``downloadCheck`` resolution: ``HEAD`` with ``userid: oplus-ota|`` returns a
   ``302`` whose ``Location`` is a short-lived signed CDN URL (observed TTL 600s).
   Direct ``gauss-*.allawnfs.com`` links are accepted as-is.
"""

from __future__ import annotations

import base64
import json
import os
import random
import re
import string
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urljoin, urlsplit

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from ...core.errors import InvalidQueryError, NotFoundError, ResolveError, UpstreamError
from ...core.adapter import ParsedLink
from ...infra.redact import redact_text

# Public protocol constant used by official OPlus OTA clients (not a personal user ID). Keep trailing pipe.
OPLUS_USERID = "oplus-ota|"
DEFAULT_DOWNLOADCHECK_TTL = 600  # observed TTL was 600 seconds
CDN_HOST_SUFFIXES = (".allawnfs.com", ".allawnofs.com")
LINK_HOST_SUFFIXES = (".allawntech.com", ".allawnos.com", ".allawnfs.com", ".allawnofs.com")
RESOLVED_HOST_SUFFIXES = (".allawnfs.com", ".allawnofs.com", ".allawntech.com", ".allawnos.com")
SUPPORTED_QUERY_REGIONS = ("cn", "cn_cmcc", "eu", "in", "sg", "gl")

# Public RSA key used by the official CN OTA client (published in open-source OPlus tools).
CN_OTA_PUBLIC_KEY = """-----BEGIN RSA PUBLIC KEY-----
MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEApXYGXQpNL7gmMzzvajHa
oZIHQQvBc2cOEhJc7/tsaO4sT0unoQnwQKfNQCuv7qC1Nu32eCLuewe9LSYhDXr9
KSBWjOcCFXVXteLO9WCaAh5hwnUoP/5/Wz0jJwBA+yqs3AaGLA9wJ0+B2lB1vLE4
FZNE7exUfwUc03fJxHG9nCLKjIZlrnAAHjRCd8mpnADwfkCEIPIGhnwq7pdkbamZ
coZfZud1+fPsELviB9u447C6bKnTU4AaMcR9Y2/uI6TJUTcgyCp+ilgU0JxemrSI
PFk3jbCbzamQ6Shkw/jDRzYoXpBRg/2QDkbq+j3ljInu0RHDfOeXf3VBfHSnQ66H
CwIDAQAB
-----END RSA PUBLIC KEY-----"""

EU_OTA_PUBLIC_KEY = """-----BEGIN RSA PUBLIC KEY-----
MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAh8/EThsK3f0WyyPgrtXb
/D0Xni6UZNppaQHUqHWo976cybl92VxmehE0ISObnxERaOtrlYmTPIxkVC9MMueD
vTwZ1l0KxevZVKU0sJRxNR9AFcw6D7k9fPzzpNJmhSlhpNbt3BEepdgibdRZbacF
3NWy3ejOYWHgxC+I/Vj1v7QU5gD+1OhgWeRDcwuV4nGY1ln2lvkRj8EiJYXfkSq/
wUI5AvPdNXdEqwou4FBcf6mD84G8pKDyNTQwwuk9lvFlcq4mRqgYaFg9DAgpDgqV
K4NTJWM7tQS1GZuRA6PhupfDqnQExyBFhzCefHkEhcFywNyxlPe953NWLFWwbGvF
KwIDAQAB
-----END RSA PUBLIC KEY-----"""

IN_OTA_PUBLIC_KEY = """-----BEGIN RSA PUBLIC KEY-----
MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAwYtghkzeStC9YvAwOQmW
ylbp74Tj8hhi3f9IlK7A/CWrGbLgzz/BeKxNb45zBN8pgaaEOwAJ1qZQV5G4nPro
WCPOP1ro1PkemFJvw/vzOOT5uN0ADnHDzZkZXCU/knxqUSfLcwQlHXsYhNsAm7uO
KjY9YXF4zWzYN0eFPkML3Pj/zg7hl/ov9clB2VeyI1/blMHFfcNA/fvqDTENXcNB
IhgJvXiCpLcZqp+aLZPC5AwY/sCb3j5jTWer0Rk0ZjQBZE1AncwYvUx4mA65U59c
WpTyl4c47J29MsQ66hqWv6eBHlDNZSEsQpHePUqgsf7lmO5Wd7teB8ugQki2oz1Y
5QIDAQAB
-----END RSA PUBLIC KEY-----"""

SG_OTA_PUBLIC_KEY = """-----BEGIN RSA PUBLIC KEY-----
MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAkA980wxi+eTGcFDiw2I6
RrUeO4jL/Aj3Yw4dNuW7tYt+O1sRTHgrzxPD9SrOqzz7G0KgoSfdFHe3JVLPN+U1
waK+T0HfLusVJshDaMrMiQFDUiKajb+QKr+bXQhVofH74fjat+oRJ8vjXARSpFk4
/41x5j1Bt/2bHoqtdGPcUizZ4whMwzap+hzVlZgs7BNfepo24PWPRujsN3uopl+8
u4HFpQDlQl7GdqDYDj2zNOHdFQI2UpSf0aIeKCKOpSKF72KDEESpJVQsqO4nxMwE
i2jMujQeCHyTCjBZ+W35RzwT9+0pyZv8FB3c7FYY9FdF/+lvfax5mvFEBd9jO+dp
MQIDAQAB
-----END RSA PUBLIC KEY-----"""


@dataclass(frozen=True)
class OplusQueryProfile:
    key: str
    host: str
    endpoint: str
    language: str
    carrier_id: str
    public_key_version: str
    public_key_pem: str


QUERY_PROFILES: dict[str, OplusQueryProfile] = {
    "cn": OplusQueryProfile(
        key="cn",
        host="https://component-ota-cn.allawntech.com",
        endpoint="/update/v6",
        language="zh-CN",
        carrier_id="10010111",
        public_key_version="1615879139745",
        public_key_pem=CN_OTA_PUBLIC_KEY,
    ),
    "cn_cmcc": OplusQueryProfile(
        key="cn_cmcc",
        host="https://component-ota-cn.allawntech.com",
        endpoint="/update/v6",
        language="zh-CN",
        carrier_id="10011000",
        public_key_version="1615879139745",
        public_key_pem=CN_OTA_PUBLIC_KEY,
    ),
    "eu": OplusQueryProfile(
        key="eu",
        host="https://component-ota-eu.allawnos.com",
        endpoint="/update/v6",
        language="en-GB",
        carrier_id="01000100",
        public_key_version="1615897067573",
        public_key_pem=EU_OTA_PUBLIC_KEY,
    ),
    "in": OplusQueryProfile(
        key="in",
        host="https://component-ota-in.allawnos.com",
        endpoint="/update/v6",
        language="en-IN",
        carrier_id="00011011",
        public_key_version="1615896309308",
        public_key_pem=IN_OTA_PUBLIC_KEY,
    ),
    "sg": OplusQueryProfile(
        key="sg",
        host="https://component-ota-sg.allawnos.com",
        endpoint="/update/v6",
        language="en-SG",
        carrier_id="01011010",
        public_key_version="1615895993238",
        public_key_pem=SG_OTA_PUBLIC_KEY,
    ),
    # Global / EX01 firmware is served on the SG host with the global nvCarrier.
    # Verified 2026-12-28: CPH2653 -> CPH2653_15.0.0.821(EX01).
    "gl": OplusQueryProfile(
        key="gl",
        host="https://component-ota-sg.allawnos.com",
        endpoint="/update/v6",
        language="en-US",
        carrier_id="10100111",
        public_key_version="1615895993238",
        public_key_pem=SG_OTA_PUBLIC_KEY,
    ),
}

REGION_ALIASES: dict[str, str] = {
    "cn": "cn",
    "cn_cmcc": "cn_cmcc",
    "cmcc": "cn_cmcc",
    "eu": "eu",
    "europe": "eu",
    "in": "in",
    "india": "in",
    "sg": "sg",
    "singapore": "sg",
    "gl": "gl",
    "global": "gl",
    "glo": "gl",
}

DISPLAY_REGION: dict[str, str] = {"gl": "global", "cn_cmcc": "cn_cmcc"}


def resolve_region_profile(region: str) -> OplusQueryProfile:
    key = REGION_ALIASES.get((region or "").strip().lower())
    profile = QUERY_PROFILES.get(key or "")
    if profile is None:
        raise InvalidQueryError(
            f"欧加在线查询不支持地区 {region!r}",
            hint="可用地区：cn、cn_cmcc、in（印度）、gl/global（国际 EX01）、eu（配置已内置但实测部分机型返回 2004）、sg。",
            details={"region": region},
        )
    return profile


def _host_matches(host: str, suffixes: tuple[str, ...]) -> bool:
    host = (host or "").lower()
    return any(host.endswith(suffix) for suffix in suffixes)


def is_oplus_link(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if parts.scheme not in ("http", "https"):
        return False
    return _host_matches(parts.hostname or "", LINK_HOST_SUFFIXES)


def parse_link(text: str) -> ParsedLink | None:
    candidate = text.strip()
    if not candidate.lower().startswith(("http://", "https://")):
        return None
    if not is_oplus_link(candidate):
        return None
    parts = urlsplit(candidate)
    host = (parts.hostname or "").lower()
    path_lower = parts.path.lower()
    if _host_matches(host, (".allawntech.com", ".allawnos.com")) and "downloadcheck" in path_lower:
        return ParsedLink(adapter_id="oplus", kind="oplus_download_check", url=candidate, dynamic=True)
    if _host_matches(host, CDN_HOST_SUFFIXES):
        return ParsedLink(adapter_id="oplus", kind="oplus_cdn", url=candidate, dynamic=False)
    return None


def parse_expiry(url: str) -> datetime | None:
    """Parse signed CDN expiry from ``Expires`` (decimal epoch, authoritative).

    ``t`` is an 8-char hex signing timestamp (observed ~20 min before ``Expires``),
    so it is only used as a conservative fallback when ``Expires`` is absent.
    """
    try:
        query = parse_qs(urlsplit(url).query)
    except ValueError:
        return None
    raw_expires = (query.get("Expires") or [None])[0]
    if raw_expires and raw_expires.isdigit():
        value = int(raw_expires)
        if 1_000_000_000 <= value <= 4_000_000_000:
            return datetime.fromtimestamp(value, tz=timezone.utc)
    raw_t = (query.get("t") or [None])[0]
    if raw_t and re.fullmatch(r"[0-9a-fA-F]{8}", raw_t):
        value = int(raw_t, 16)
        if 1_000_000_000 <= value <= 4_000_000_000:
            return datetime.fromtimestamp(value, tz=timezone.utc)
    return None


def filename_from_url(url: str) -> str | None:
    try:
        path = urlsplit(url).path
    except ValueError:
        return None
    name = path.rsplit("/", 1)[-1]
    return name or None


def _resolve_direct(url: str, now: datetime) -> "ResolvedLink":
    from ...core.models import ResolvedLink

    expires = parse_expiry(url)
    ttl = int((expires - now).total_seconds()) if expires else None
    return ResolvedLink(
        url=url,
        source_link=url,
        resolved_at=now,
        expires_at=expires,
        ttl_seconds=ttl,
        required_headers={},
        filename=filename_from_url(url),
        status_code=200,
    )


def resolve_link(http, parsed: ParsedLink, now: datetime):
    """Resolve a parsed OPlus link into a CDN direct link."""
    from ...core.models import ResolvedLink

    if parsed.kind == "oplus_cdn":
        return _resolve_direct(parsed.url, now)
    if parsed.kind != "oplus_download_check":
        raise ResolveError("不支持的欧加链接类型")

    try:
        response = http.request(
            "HEAD",
            parsed.url,
            headers={"userid": OPLUS_USERID},
            bucket="resolve",
            follow_redirects=False,
            max_retries=2,
        )
    except UpstreamError as exc:
        raise ResolveError(
            f"downloadCheck 请求失败：HTTP {exc.status}",
            hint="链接可能已失效或被限制；请重新从官方渠道获取 downloadCheck 链接。",
            details=exc.details,
        ) from exc

    location = response.headers.get("location")
    if response.status_code in (301, 302, 303, 307, 308) and location:
        target = urljoin(parsed.url, location)
        target_host = (urlsplit(target).hostname or "").lower()
        if not _host_matches(target_host, RESOLVED_HOST_SUFFIXES):
            raise ResolveError(
                "downloadCheck 返回了非官方 CDN 地址，已拒绝",
                details={"host": target_host},
            )
        expires = parse_expiry(target) or (now + timedelta(seconds=DEFAULT_DOWNLOADCHECK_TTL))
        ttl = max(0, int((expires - now).total_seconds()))
        return ResolvedLink(
            url=target,
            source_link=parsed.url,
            resolved_at=now,
            expires_at=expires,
            ttl_seconds=ttl,
            required_headers={"userid": OPLUS_USERID},
            filename=filename_from_url(target),
            status_code=302,
        )

    snippet = ""
    try:
        snippet = redact_text(response.text[:200])
    except Exception:  # pragma: no cover
        pass
    raise ResolveError(
        f"downloadCheck 未返回 302 跳转（HTTP {response.status_code}）",
        hint="确认链接完整未截断；downloadCheck 需要请求头 userid: oplus-ota|。",
        details={"status": response.status_code, "snippet": snippet},
    )


# --------------------------------------------------------------------- query
def _rsa_wrap_key(aes_key: bytes, public_key_pem: str) -> str:
    public_key = serialization.load_pem_public_key(public_key_pem.encode("ascii"))
    wrapped = public_key.encrypt(
        base64.b64encode(aes_key),
        padding.OAEP(mgf=padding.MGF1(algorithm=hashes.SHA1()), algorithm=hashes.SHA1(), label=None),
    )
    return base64.b64encode(wrapped).decode("ascii")


def _aes_ctr(data: bytes, key: bytes, iv: bytes) -> bytes:
    # CTR mode is symmetric: the same keystream operation is used for encrypt/decrypt.
    worker = Cipher(algorithms.AES(key), modes.CTR(iv)).encryptor()
    return worker.update(data) + worker.finalize()


def _random_device_id() -> str:
    return "".join(random.choices(string.ascii_uppercase + string.digits, k=64))


def _query_once(
    http,
    profile: OplusQueryProfile,
    *,
    model: str,
    ota_version: str,
    nv_carrier: str,
) -> tuple[int, dict | None, str]:
    """Perform one encrypted /update/v6 request; return (response_code, body, err_msg)."""
    aes_key = os.urandom(32)
    iv = os.urandom(16)
    request_body = {
        "mode": "0",
        "time": int(time.time() * 1000),
        "isRooted": "0",
        "isLocked": True,
        "type": "0",
        "deviceId": "0" * 64,
        "opex": {"check": True},
        "isSuportPki": False,
    }
    cipher_text = _aes_ctr(json.dumps(request_body, separators=(",", ":")).encode("utf-8"), aes_key, iv)
    protected_key = _rsa_wrap_key(aes_key, profile.public_key_pem)
    headers = {
        "language": profile.language,
        "newLanguage": profile.language,
        "androidVersion": "unknown",
        "colorOSVersion": "unknown",
        "romVersion": "unknown",
        "infVersion": "1",
        "otaVersion": ota_version,
        "model": model,
        "mode": "0",
        "nvCarrier": nv_carrier,
        "pipelineKey": "ALLNET",
        "operator": "ALLNET",
        "companyId": "",
        "version": "2",
        "deviceId": _random_device_id(),
        "Content-Type": "application/json; charset=utf-8",
        "protectedKey": json.dumps(
            {
                "SCENE_1": {
                    "protectedKey": protected_key,
                    "version": str(time.time_ns() + 10**9 * 60 * 60 * 24),
                    "negotiationVersion": profile.public_key_version,
                }
            }
        ),
    }
    payload = {
        "params": json.dumps(
            {
                "cipher": base64.b64encode(cipher_text).decode("ascii"),
                "iv": base64.b64encode(iv).decode("ascii"),
            }
        )
    }
    response = http.request("POST", profile.host + profile.endpoint, headers=headers, json=payload, bucket="api")

    try:
        outer = response.json()
    except Exception as exc:
        raise UpstreamError(
            "欧加 OTA 接口返回了非 JSON 内容",
            status=response.status_code,
            snippet=redact_text(response.text[:160]),
        ) from exc

    response_code = outer.get("responseCode")
    err_msg = str(outer.get("errMsg") or "")
    if response_code == 200 and outer.get("body"):
        try:
            inner = json.loads(outer["body"])
            response_iv = base64.b64decode(inner["iv"])
            response_cipher = base64.b64decode(inner["cipher"])
            cipher = Cipher(algorithms.AES(aes_key), modes.CTR(response_iv))
            worker = cipher.decryptor()
            plain = worker.update(response_cipher) + worker.finalize()
            return 200, json.loads(plain.decode("utf-8")), err_msg
        except Exception as exc:
            raise UpstreamError(
                "欧加 OTA 响应解密或解析失败",
                hint="接口可能已变更；请检查工具版本或改用官方链接解析。",
            ) from exc
    return int(response_code) if isinstance(response_code, int) else -1, None, err_msg


def _model_candidates(profile: OplusQueryProfile, model: str) -> list[str]:
    candidates = [model]
    # Indian OnePlus builds often register their model string with an "IN" suffix
    # (verified: CPH2649 -> CPH2649IN returns packages on the IN endpoint).
    if profile.key == "in" and re.fullmatch(r"CPH\d+", model.strip(), re.IGNORECASE):
        candidates.append(f"{model.strip().upper()}IN")
    return candidates


def query_ota_with_meta(
    http,
    *,
    model: str,
    ota_version: str,
    region: str = "cn",
    nv_carrier: str | None = None,
) -> tuple[dict, dict]:
    profile = resolve_region_profile(region)
    carrier = (nv_carrier or profile.carrier_id).strip()
    candidates = _model_candidates(profile, model)
    last_code = 2100
    last_err = ""

    for index, model_used in enumerate(candidates):
        code, data, err_msg = _query_once(
            http,
            profile,
            model=model_used,
            ota_version=ota_version,
            nv_carrier=carrier,
        )
        if code == 200 and data is not None:
            return data, {
                "query_profile": profile.key,
                "query_host": profile.host,
                "query_model": model_used,
                "nv_carrier": carrier,
            }
        last_code = code
        last_err = err_msg
        if index < len(candidates) - 1 and code in (2004, 2100):
            continue
        break

    if last_code == 2004:
        message = "未查询到可用更新（欧加接口 responseCode=2004，通常表示当前版本已是最新或型号/地区参数不匹配）"
        hint = "若当前版本串确实是最新，则没有更新的全量包；否则核对型号后缀与地区（如印度机型可能需要 CPHxxxxIN）。"
    elif last_code == 2100:
        message = "未查询到可用全量包（欧加接口 responseCode=2100）"
        hint = (
            "请确认机型代号与当前 OTA 版本串真实有效（例如 RMX3706_11.A.36_0360_202305152136）；"
            "部分新机型/ColorOS 16+ 版本存在查询限制，可改用官方 downloadCheck 链接解析。"
        )
    else:
        raise UpstreamError(
            f"欧加 OTA 接口返回 responseCode={last_code}",
            raw_code=last_code,
            hint=(
                "请确认 -v/--version 传入的是设备内部 OTA 版本串（形如 PJX110_11.A.38_0380_202409241710，"
                "对应设备属性 ro.build.version.ota），而非 14.x/15.x(CN01) 等显示版本号——显示版本号格式可能被接口拒绝并返回 500。"
                "若版本串无误，稍后重试；也可改用官方 downloadCheck 链接解析。"
            ),
        )
    raise NotFoundError(
        message,
        hint=hint,
        details={"response_code": last_code, "err_msg": redact_text(last_err[-120:]), "region": profile.key},
    )


def query_ota(http, *, model: str, ota_version: str, region: str = "cn") -> dict:
    """Backward-compatible wrapper returning only the decrypted response JSON."""
    data, _ = query_ota_with_meta(http, model=model, ota_version=ota_version, region=region)
    return data
