from __future__ import annotations

import datetime as dt
import json
import os
import sys
from pathlib import Path

from aliyunsdkcore.acs_exception.exceptions import ServerException
from aliyunsdkcore.client import AcsClient
from aliyunsdkcdn.request.v20180510 import DescribeCdnCertificateDetailRequest
from aliyunsdkcdn.request.v20180510 import SetCdnDomainSSLCertificateRequest

# 证书根目录，默认 ~/certs；可在 CI 中用 CERT_DIR=/workspace/certs 覆盖
CERT_DIR = Path(os.getenv("CERT_DIR", "~/certs")).expanduser()
REGION = os.getenv("ALIYUN_REGION", "cn-hangzhou")


def get_env_var(key: str) -> str:
    value = os.getenv(key, "").strip()
    if not value:
        raise EnvironmentError(f"Environment variable {key} is not set or empty")
    return value


def split_csv(raw: str) -> list[str]:
    # 环境变量里常出现空项或前后空格，统一清洗
    return [item.strip() for item in raw.split(",") if item.strip()]


def match_root_domain(cdn_domain: str, domains: list[str]) -> str:
    """根据 CDN 加速域名匹配对应的根域名（DOMAINS 中的项）。"""
    matches = [d for d in domains if cdn_domain == d or cdn_domain.endswith("." + d)]
    if not matches:
        raise ValueError(f"CDN 域名 {cdn_domain} 无法匹配 DOMAINS 中的任何根域名: {domains}")
    return max(matches, key=len)


def read_non_empty(path: Path) -> str:
    if not path.is_file():
        raise FileNotFoundError(f"File not found: {path}")
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        raise ValueError(f"File is empty: {path}")
    return text


def get_cert_id_by_name(client: AcsClient, cert_name: str):
    request = DescribeCdnCertificateDetailRequest.DescribeCdnCertificateDetailRequest()
    request.set_CertName(cert_name)
    response = client.do_action_with_exception(request)
    data = json.loads(response)
    cert_id = data.get("CertId")
    if not cert_id:
        raise RuntimeError(f"无法查询证书 ID，CertName={cert_name}")
    return cert_id


def upload_and_bind(client: AcsClient, cdn_domain: str, cert_name: str, cert: str, key: str) -> None:
    request = SetCdnDomainSSLCertificateRequest.SetCdnDomainSSLCertificateRequest()
    request.set_DomainName(cdn_domain)
    request.set_CertName(cert_name)
    request.set_CertType("upload")
    request.set_SSLProtocol("on")
    request.set_SSLPub(cert)
    request.set_SSLPri(key)
    request.set_CertRegion(REGION)
    response = client.do_action_with_exception(request)
    print(f"[OK] {cdn_domain}: {response.decode('utf-8')}")


def bind_existing_cert(client: AcsClient, cdn_domain: str, cert_name: str, cert_id) -> None:
    request = SetCdnDomainSSLCertificateRequest.SetCdnDomainSSLCertificateRequest()
    request.set_DomainName(cdn_domain)
    request.set_CertName(cert_name)
    request.set_CertId(cert_id)
    request.set_CertType("cas")
    request.set_SSLProtocol("on")
    request.set_CertRegion(REGION)
    response = client.do_action_with_exception(request)
    print(f"[OK] {cdn_domain}: {response.decode('utf-8')}")


def is_cert_already_uploaded_error(error: Exception) -> bool:
    if not isinstance(error, ServerException):
        return False
    return error.get_error_code() in (
        "CertNameAlreadyExists",
        "CertificateContent.Duplicated",
        "Certificate.Duplicated",
    )


def deploy_certificate(
    client: AcsClient,
    cdn_domain: str,
    root_domain: str,
    cert_name: str,
    uploaded_certs: dict,
) -> None:
    if root_domain in uploaded_certs:
        cert_id = uploaded_certs[root_domain]
        bind_existing_cert(client, cdn_domain, cert_name, cert_id)
        print(f"已绑定: CDN={cdn_domain}, 证书名={cert_name}, 根域名={root_domain}, CertId={cert_id}")
        return

    cert = read_non_empty(CERT_DIR / root_domain / "fullchain.pem")
    key = read_non_empty(CERT_DIR / root_domain / "privkey.pem")

    try:
        upload_and_bind(client, cdn_domain, cert_name, cert, key)
    except ServerException as error:
        if not is_cert_already_uploaded_error(error):
            raise
        cert_id = get_cert_id_by_name(client, cert_name)
        bind_existing_cert(client, cdn_domain, cert_name, cert_id)
        uploaded_certs[root_domain] = cert_id
        print(f"已绑定(证书已存在): CDN={cdn_domain}, 证书名={cert_name}, 根域名={root_domain}, CertId={cert_id}")
        return

    cert_id = get_cert_id_by_name(client, cert_name)
    uploaded_certs[root_domain] = cert_id
    print(f"已上传: CDN={cdn_domain}, 证书名={cert_name}, 根域名={root_domain}, CertId={cert_id}")


def main() -> int:
    access_key_id = get_env_var("ALIYUN_CDN_ACCESS_KEY_ID")
    access_key_secret = get_env_var("ALIYUN_CDN_ACCESS_KEY_SECRET")
    domains = split_csv(get_env_var("DOMAINS"))
    cdn_domains = split_csv(get_env_var("ALIYUN_CDN_DOMAINS"))
    cert_date = dt.datetime.now().strftime("%Y%m%d")

    client = AcsClient(access_key_id, access_key_secret, REGION)
    uploaded_certs: dict = {}

    # 单个域名失败不阻断其他域名，最后汇总退出码，CI 能正确感知失败
    failures: list[str] = []
    for cdn_domain in cdn_domains:
        try:
            root_domain = match_root_domain(cdn_domain, domains)
            deploy_certificate(client, cdn_domain, root_domain, root_domain + cert_date, uploaded_certs)
        except Exception as exc:  # noqa: BLE001
            print(f"[FAIL] {cdn_domain}: {type(exc).__name__}: {exc}", file=sys.stderr)
            failures.append(cdn_domain)

    if failures:
        print(f"Failed domains: {', '.join(failures)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
